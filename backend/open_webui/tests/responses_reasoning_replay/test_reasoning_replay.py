"""Acceptance tests for Responses-API encrypted reasoning replay.

The Responses API returns a reasoning item carrying a provider ``id`` and an
``encrypted_content`` state before the model calls a tool. Open WebUI persists
those items on the assistant message; when the tool result is sent back for the
next model call (the in-request tool loop) and when a later user turn rebuilds
history from the saved chat, the same reasoning items must be replayed on the
Responses ``input`` in their original order and next to the function call they
led to.

These tests pin that behaviour with a fixed local provider recording two tool
rounds (three provider responses total) and assert both the exact request
``input`` the provider receives and the items persisted to the chat. They also
cover the safety boundaries from the task:

* only the Responses API conversion replays reasoning items (Chat Completions
  connections drop the internal ``reasoning_items`` field);
* malformed reasoning items (missing/empty ``id`` or ``encrypted_content``,
  wrong type, non-dict entries, duplicates) never reach the wire;
* switching the model strips the previous model's bound encrypted reasoning;
* an orphaned/deleted tool branch (unpaired tool call) takes its reasoning
  items out of the rebuilt request.

The end-to-end scenario runs the real middleware tool loop and the real OpenAI
router against a local aiohttp provider — no external services.
"""

from __future__ import annotations

import atexit
import json
import os
import shutil
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

# Point open_webui at a throwaway database before any open_webui import reads env.
_TMP_DIR = Path(tempfile.mkdtemp(prefix='owui-reasoning-replay-'))
os.environ['DATA_DIR'] = str(_TMP_DIR / 'data')
os.environ['DATABASE_URL'] = f'sqlite+aiosqlite:///{_TMP_DIR / "reasoning_replay.db"}'
os.environ['WEBUI_SECRET_KEY'] = 'reasoning-replay-acceptance-secret'
os.environ['ENABLE_DB_MIGRATIONS'] = 'False'
os.environ['ENABLE_FUNCTIONS'] = 'False'
os.environ['BYPASS_MODEL_ACCESS_CONTROL'] = 'True'
os.environ['WEBUI_AUTH'] = 'False'

import open_webui.routers.openai as openai_router  # noqa: E402
import open_webui.utils.middleware as middleware  # noqa: E402
from aiohttp import web  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from open_webui.internal.db import Base, async_engine  # noqa: E402
from open_webui.models.chats import Chat, Chats  # noqa: E402
from open_webui.routers.openai import convert_to_responses_payload  # noqa: E402
from open_webui.utils.json_codec import JSONCodec  # noqa: E402
from open_webui.utils.middleware import (  # noqa: E402
    normalize_messages_for_model,
    process_messages_with_output,
    sanitize_tool_pairs,
    strip_reasoning_details,
    strip_tool_images,
)
from starlette.requests import Request  # noqa: E402


def _cleanup_tmp() -> None:
    shutil.rmtree(_TMP_DIR, ignore_errors=True)


atexit.register(_cleanup_tmp)


def _item_key(item: dict) -> str | None:
    """Stable identity used in ordering assertions: tool items key by call_id."""
    if item.get('type') in ('function_call', 'function_call_output'):
        return item.get('call_id') or item.get('id')
    return item.get('id')


MODEL_ID = 'gpt-5-replay-test'
USER_ID = 'user-replay-1'
CHAT_ID = 'b1b1b1b1-1111-4111-8111-b1b1b1b1b1b1'
ASSISTANT_MSG_ID = 'msg-assistant-replay-1'

MODEL_DICT = {
    'id': MODEL_ID,
    'name': 'GPT-5 Replay Test',
    'object': 'model',
    'owned_by': 'openai',
    'provider': 'openai',
    'urlIdx': 0,
    'info': {'id': MODEL_ID, 'meta': {'capabilities': {'vision': True}}},
}

WEATHER_TOOL = {
    'name': 'get_weather',
    'type': 'function',
    'spec': {
        'name': 'get_weather',
        'parameters': {
            'type': 'object',
            'properties': {'city': {'type': 'string'}},
            'required': ['city'],
        },
    },
    'callable': None,
    'display_labels': False,
    'approval_review': False,
}

WEATHER_TOOL_SCHEMA = [
    {
        'type': 'function',
        'function': {
            'name': 'get_weather',
            'description': 'Get current weather for a city.',
            'parameters': {
                'type': 'object',
                'properties': {'city': {'type': 'string'}},
                'required': ['city'],
            },
        },
    }
]

USER = SimpleNamespace(id=USER_ID, role='admin', name='Replay User', email='replay@example.com')
USER.model_dump = lambda: {}  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# Fixed provider recordings: two tool rounds, each reasoning -> function call.
# ---------------------------------------------------------------------------


def reasoning_item(item_id: str, encrypted: str, summary: str) -> dict:
    return {
        'type': 'reasoning',
        'id': item_id,
        'status': 'completed',
        'summary': [{'type': 'summary_text', 'text': summary}],
        'encrypted_content': encrypted,
    }


def function_call_item(item_id: str, call_id: str, city: str) -> dict:
    return {
        'type': 'function_call',
        'id': item_id,
        'call_id': call_id,
        'name': 'get_weather',
        'arguments': json.dumps({'city': city}),
        'status': 'completed',
    }


def message_item(item_id: str, text: str) -> dict:
    return {
        'type': 'message',
        'id': item_id,
        'status': 'completed',
        'role': 'assistant',
        'content': [{'type': 'output_text', 'text': text}],
    }


ROUND_1_REASONING = reasoning_item('rs-paris-1', 'ENC_REASONING_PARIS_1', 'Check Paris weather first.')
ROUND_1_CALL = function_call_item('fc-paris-1', 'call-paris-1', 'Paris')
ROUND_2_REASONING = reasoning_item('rs-lyon-2', 'ENC_REASONING_LYON_2', 'Now check Lyon.')
ROUND_2_CALL = function_call_item('fc-lyon-2', 'call-lyon-2', 'Lyon')
ROUND_3_REASONING = reasoning_item('rs-final-3', 'ENC_REASONING_FINAL_3', 'Synthesize both results.')
ROUND_3_MESSAGE = message_item('msg-final-3', 'Paris is sunny at 22C; Lyon is rainy at 14C.')

ROUND_RECORDINGS = [
    # Provider request #1: user question -> reasoning + first tool call.
    [
        {
            'type': 'response.output_item.added',
            'output_index': 0,
            'item': {'type': 'reasoning', 'id': ROUND_1_REASONING['id'], 'status': 'in_progress'},
        },
        {'type': 'response.output_item.done', 'output_index': 0, 'item': ROUND_1_REASONING},
        {
            'type': 'response.output_item.added',
            'output_index': 1,
            'item': {
                'type': 'function_call',
                'id': ROUND_1_CALL['id'],
                'call_id': ROUND_1_CALL['call_id'],
                'name': 'get_weather',
                'arguments': '',
            },
        },
        {'type': 'response.function_call_arguments.delta', 'output_index': 1, 'delta': ROUND_1_CALL['arguments']},
        {'type': 'response.output_item.done', 'output_index': 1, 'item': ROUND_1_CALL},
        {
            'type': 'response.completed',
            'response': {
                'id': 'resp-round-1',
                'status': 'completed',
                'output': [ROUND_1_REASONING, ROUND_1_CALL],
                'usage': {'input_tokens': 11, 'output_tokens': 23},
            },
        },
    ],
    # Provider request #2: tool result 1 -> reasoning + second tool call.
    [
        {
            'type': 'response.output_item.added',
            'output_index': 0,
            'item': {'type': 'reasoning', 'id': ROUND_2_REASONING['id'], 'status': 'in_progress'},
        },
        {'type': 'response.output_item.done', 'output_index': 0, 'item': ROUND_2_REASONING},
        {
            'type': 'response.output_item.added',
            'output_index': 1,
            'item': {
                'type': 'function_call',
                'id': ROUND_2_CALL['id'],
                'call_id': ROUND_2_CALL['call_id'],
                'name': 'get_weather',
                'arguments': '',
            },
        },
        {'type': 'response.function_call_arguments.delta', 'output_index': 1, 'delta': ROUND_2_CALL['arguments']},
        {'type': 'response.output_item.done', 'output_index': 1, 'item': ROUND_2_CALL},
        {
            'type': 'response.completed',
            'response': {
                'id': 'resp-round-2',
                'status': 'completed',
                'output': [ROUND_2_REASONING, ROUND_2_CALL],
                'usage': {'input_tokens': 40, 'output_tokens': 18},
            },
        },
    ],
    # Provider request #3: tool result 2 -> final answer (reasoning + message).
    [
        {
            'type': 'response.output_item.added',
            'output_index': 0,
            'item': {'type': 'reasoning', 'id': ROUND_3_REASONING['id'], 'status': 'in_progress'},
        },
        {'type': 'response.output_item.done', 'output_index': 0, 'item': ROUND_3_REASONING},
        {
            'type': 'response.output_item.added',
            'output_index': 1,
            'item': {
                'type': 'message',
                'id': ROUND_3_MESSAGE['id'],
                'role': 'assistant',
                'status': 'in_progress',
                'content': [],
            },
        },
        {'type': 'response.content_part.added', 'output_index': 1, 'part': {'type': 'output_text', 'text': ''}},
        {
            'type': 'response.output_text.delta',
            'output_index': 1,
            'content_index': 0,
            'delta': ROUND_3_MESSAGE['content'][0]['text'],
        },
        {'type': 'response.output_item.done', 'output_index': 1, 'item': ROUND_3_MESSAGE},
        {
            'type': 'response.completed',
            'response': {
                'id': 'resp-round-3',
                'status': 'completed',
                'output': [ROUND_3_REASONING, ROUND_3_MESSAGE],
                'usage': {'input_tokens': 60, 'output_tokens': 30},
            },
        },
    ],
]


def _sse(events: list[dict]) -> bytes:
    return ''.join(f'data: {json.dumps(event)}\n\n' for event in events).encode()


class RecordedProvider:
    """Fixed local Responses provider that records every request body."""

    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.runner: web.AppRunner | None = None
        self.base_url: str = ''

    async def start(self) -> None:
        app = web.Application()
        app.router.add_post('/responses', self._handle)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, '127.0.0.1', 0)
        await site.start()
        port = list(site._server.sockets)[0].getsockname()[1]
        self.base_url = f'http://127.0.0.1:{port}'

    async def stop(self) -> None:
        if self.runner is not None:
            await self.runner.cleanup()

    async def _handle(self, request: web.Request) -> web.Response:
        body = await request.json()
        self.requests.append(body)
        recording = ROUND_RECORDINGS[min(len(self.requests) - 1, len(ROUND_RECORDINGS) - 1)]
        return web.Response(body=_sse(recording), content_type='text/event-stream')


def _make_request(app: FastAPI) -> Request:
    scope = {
        'type': 'http',
        'method': 'POST',
        'path': '/api/chat/completions',
        'headers': [(b'content-type', b'application/json'), (b'authorization', b'Bearer test-key')],
        'query_string': b'',
        'app': app,
        'server': ('testserver', 80),
        'client': ('127.0.0.1', 5000),
        'state': {},
    }
    request = Request(scope)
    request.state.bypass_filter = True
    return request


async def _noop(*_args, **_kwargs):
    return None


async def _fake_tool_execution(form_data, metadata, event_caller, tool_call, history=None):
    args = JSONCodec.loads(tool_call.get('arguments') or '{}')
    city = args.get('city', '?')
    result = {
        'Paris': 'Paris: sunny, 22C, light wind.',
        'Lyon': 'Lyon: rainy, 14C, breeze.',
    }.get(city, f'{city}: unknown weather.')
    return args, result, WEATHER_TOOL, 'function'


async def _run_two_round_loop(monkeypatch: pytest.MonkeyPatch, provider: RecordedProvider) -> None:
    """Run the real chat tool loop against the recorded provider."""
    async with async_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.execute(
            Chat.__table__.insert().values(
                id=CHAT_ID,
                user_id=USER_ID,
                title='Reasoning Replay Acceptance',
                chat={'history': {'messages': {}}, 'currentId': None},
                meta={},
                folder_id=None,
                variables={},
                current_message_id=None,
                created_at=int(time.time()),
                updated_at=int(time.time()),
            )
        )

    app = FastAPI()
    app.state.MODELS = {MODEL_ID: MODEL_DICT}
    app.state.OPENAI_MODELS = {MODEL_ID: MODEL_DICT}
    app.state.redis = None
    request = _make_request(app)

    async def fake_connection(_idx):
        return provider.base_url, 'test-key', {'api_type': 'responses', 'provider': 'openai'}

    async def fake_tether(*_args, **_kwargs):
        return None

    async def fake_config_get(_key, *_args, **_kwargs):
        return True

    monkeypatch.setattr(openai_router, 'get_openai_connection', fake_connection)
    monkeypatch.setattr(openai_router, 'get_tether_model', fake_tether)
    monkeypatch.setattr(openai_router.Config, 'get', fake_config_get)
    monkeypatch.setattr(middleware, 'get_system_oauth_token', _noop)
    monkeypatch.setattr(middleware, 'execute_tool_call', _fake_tool_execution)
    monkeypatch.setattr(middleware, 'publish_chat_finished_event', _noop)
    monkeypatch.setattr(middleware, 'outlet_filter_handler', _noop)
    monkeypatch.setattr(middleware, 'background_tasks_handler', _noop)

    metadata = {
        'chat_id': CHAT_ID,
        'message_id': ASSISTANT_MSG_ID,
        'user_id': USER_ID,
        'model_id': MODEL_ID,
        'assistant_message_id': None,
        'session_id': None,
        'params': {'tool_approval_mode': 'auto', 'function_calling': 'native', 'reasoning_tags': False},
        'tools': {'get_weather': WEATHER_TOOL},
        'features': {},
        'files': [],
        'filter_ids': [],
    }
    form_data = {
        'model': MODEL_ID,
        'stream': True,
        'messages': [
            {'role': 'user', 'content': 'What is the weather in Paris and Lyon? Call the weather tool for each city.'}
        ],
        'tools': WEATHER_TOOL_SCHEMA,
        'metadata': metadata,
    }

    events: list[dict] = []

    async def fake_emitter(event):
        events.append(event)

    ctx = {
        'request': request,
        'form_data': form_data,
        'user': USER,
        'model': MODEL_DICT,
        'metadata': metadata,
        'events': [],
        'event_emitter': fake_emitter,
        'event_caller': None,
        'assistant_message': None,
    }

    response = await middleware.generate_chat_completion(request, form_data, USER)
    assert response.status_code == 200
    await middleware.streaming_chat_response_handler(response, ctx)


def _input_items_by_type(body: dict) -> list[dict]:
    return body.get('input', [])


# ---------------------------------------------------------------------------
# Unit-level protocol gate
# ---------------------------------------------------------------------------


def test_selector_accepts_only_wellformed_encrypted_reasoning():
    valid = reasoning_item('r-1', 'enc-1', 'thinking')
    reused_id_later_round = reasoning_item('r-1', 'enc-2-later-round', 'a server reusing ids')
    accepted: list[dict] = []
    seen: set[tuple[str, str]] = set()
    openai_router._append_replayable_reasoning(
        accepted,
        [
            valid,
            {'type': 'reasoning', 'encrypted_content': 'enc-no-id'},  # missing id
            {'type': 'reasoning', 'id': 'r-no-enc'},  # missing encrypted
            {'type': 'reasoning', 'id': 'r-empty-enc', 'encrypted_content': ''},
            {'type': 'reasoning', 'id': '   ', 'encrypted_content': 'e'},
            {'type': 'reasoning'},  # empty item
            {'type': 'message', 'id': 'm1'},  # wrong type
            'not-a-dict',
            None,
            valid,  # exact same item re-entered -> suppressed
            reused_id_later_round,  # same id, different encrypted state -> kept
        ],
        seen,
    )
    assert [(item['id'], item['encrypted_content']) for item in accepted] == [
        ('r-1', 'enc-1'),
        ('r-1', 'enc-2-later-round'),
    ]
    # UI/output-only metadata is stripped; the protocol fields remain.
    assert accepted[0].keys() == {'type', 'id', 'summary', 'encrypted_content'}


def test_converter_preserves_order_and_tool_association():
    # Shape produced by convert_output_to_messages for a two-round chain: each
    # reasoning + call group becomes its own assistant message followed by the
    # matching tool result. The converter must keep that interleaved order.
    messages = [
        {'role': 'system', 'content': 'You are helpful.'},
        {'role': 'user', 'content': 'Weather for Paris and Lyon.'},
        {
            'role': 'assistant',
            'content': None,
            'reasoning_items': [ROUND_1_REASONING],
            'tool_calls': [
                {
                    'id': ROUND_1_CALL['call_id'],
                    'type': 'function',
                    'function': {'name': 'get_weather', 'arguments': ROUND_1_CALL['arguments']},
                },
            ],
        },
        {'role': 'tool', 'tool_call_id': ROUND_1_CALL['call_id'], 'content': 'Paris sunny'},
        {
            'role': 'assistant',
            'content': None,
            'reasoning_items': [ROUND_2_REASONING],
            'tool_calls': [
                {
                    'id': ROUND_2_CALL['call_id'],
                    'type': 'function',
                    'function': {'name': 'get_weather', 'arguments': ROUND_2_CALL['arguments']},
                },
            ],
        },
        {'role': 'tool', 'tool_call_id': ROUND_2_CALL['call_id'], 'content': 'Lyon rainy'},
    ]
    payload = convert_to_responses_payload({'model': MODEL_ID, 'messages': messages, 'stream': True})
    types = [(item['type'], _item_key(item)) for item in payload['input']]

    # System becomes developer; user first; each reasoning leads its own call/result.
    assert types[0] == ('message', None) and payload['input'][0]['role'] == 'developer'
    assert types[1] == ('message', None) and payload['input'][1]['role'] == 'user'
    assert types[2] == ('reasoning', 'rs-paris-1')
    assert types[3] == ('function_call', 'call-paris-1')
    assert types[4] == ('function_call_output', 'call-paris-1')
    assert types[5] == ('reasoning', 'rs-lyon-2')
    assert types[6] == ('function_call', 'call-lyon-2')
    assert types[7] == ('function_call_output', 'call-lyon-2')

    for item in payload['input']:
        if item['type'] == 'reasoning':
            assert item['encrypted_content']
            assert 'status' not in item  # Azure rejects status on input reasoning


def test_converter_groups_all_reasoning_before_calls_in_one_message():
    # Direct callers may attach several reasoning items and tool calls to one
    # assistant message; the converter emits the reasoning block first while
    # preserving each list's order.
    messages = [
        {
            'role': 'assistant',
            'reasoning_items': [ROUND_1_REASONING, ROUND_2_REASONING],
            'tool_calls': [
                {
                    'id': ROUND_1_CALL['call_id'],
                    'type': 'function',
                    'function': {'name': 'get_weather', 'arguments': '{}'},
                },
                {
                    'id': ROUND_2_CALL['call_id'],
                    'type': 'function',
                    'function': {'name': 'get_weather', 'arguments': '{}'},
                },
            ],
        },
    ]
    payload = convert_to_responses_payload({'model': MODEL_ID, 'messages': messages})
    assert [(item['type'], _item_key(item)) for item in payload['input']] == [
        ('reasoning', 'rs-paris-1'),
        ('reasoning', 'rs-lyon-2'),
        ('function_call', 'call-paris-1'),
        ('function_call', 'call-lyon-2'),
    ]


def test_converter_stored_output_branch_filters_invalid_reasoning():
    polluted_output = [
        ROUND_1_REASONING,
        {'type': 'reasoning', 'encrypted_content': 'enc-no-id'},
        {'type': 'reasoning', 'id': 'r-no-enc'},
        ROUND_1_CALL,
        {
            'type': 'function_call_output',
            'call_id': ROUND_1_CALL['call_id'],
            'output': [{'type': 'input_text', 'text': 'sunny'}],
            'status': 'completed',
        },
    ]
    payload = convert_to_responses_payload(
        {
            'model': MODEL_ID,
            'messages': [{'role': 'assistant', 'output': polluted_output}],
        }
    )
    reasoning = [item for item in payload['input'] if item['type'] == 'reasoning']
    assert [item['id'] for item in reasoning] == ['rs-paris-1']
    assert [item['type'] for item in payload['input']] == ['reasoning', 'function_call', 'function_call_output']


# ---------------------------------------------------------------------------
# API-type gating at the router boundary
# ---------------------------------------------------------------------------


class _FakeUpstreamResponse:
    def __init__(self, payload: dict) -> None:
        self.status = 200
        self.headers = {'Content-Type': 'application/json'}
        self.closed = False
        self._payload = payload

    async def json(self, loads=None):
        return self._payload

    async def text(self) -> str:
        return json.dumps(self._payload)

    def close(self) -> None:
        self.closed = True


class _FakeSession:
    def __init__(self, captured: dict, response: _FakeUpstreamResponse) -> None:
        self.captured = captured
        self.response = response
        self.closed = False

    async def request(self, method, url, data=None, headers=None, cookies=None, ssl=None, timeout=None):
        self.captured['url'] = url
        self.captured['body'] = data
        return self.response

    def close(self) -> None:
        self.closed = True


@pytest.mark.asyncio
async def test_only_responses_api_sends_reasoning_items(monkeypatch: pytest.MonkeyPatch):
    app = FastAPI()
    app.state.OPENAI_MODELS = {MODEL_ID: {'id': MODEL_ID, 'urlIdx': 0}}
    request = _make_request(app)

    messages = [
        {'role': 'user', 'content': 'q'},
        {
            'role': 'assistant',
            'content': None,
            'reasoning_items': [ROUND_1_REASONING],
            'tool_calls': [
                {'id': 'call-1', 'type': 'function', 'function': {'name': 'get_weather', 'arguments': '{}'}}
            ],
        },
        {'role': 'tool', 'tool_call_id': 'call-1', 'content': 'ok'},
    ]

    async def fake_config_get(_key, *_args, **_kwargs):
        return True

    async def fake_model_by_id(*_args, **_kwargs):
        return None

    async def fake_tether(*_args, **_kwargs):
        return None

    monkeypatch.setattr(openai_router.Config, 'get', fake_config_get)
    monkeypatch.setattr(openai_router.Models, 'get_model_by_id', fake_model_by_id)
    monkeypatch.setattr(openai_router, 'get_tether_model', fake_tether)

    # --- Chat Completions connection: internal reasoning_items must be stripped.
    chat_captured: dict = {}
    chat_session = _FakeSession(
        chat_captured,
        _FakeUpstreamResponse(
            {
                'id': 'chat-1',
                'choices': [{'index': 0, 'message': {'role': 'assistant', 'content': 'ok'}, 'finish_reason': 'stop'}],
            }
        ),
    )

    async def chat_session_getter():
        return chat_session

    async def chat_connection(_idx):
        return 'http://provider.example/v1', 'key', {'api_type': 'chat', 'provider': 'openai'}

    monkeypatch.setattr(openai_router, 'get_openai_connection', chat_connection)
    monkeypatch.setattr(openai_router, 'get_session', chat_session_getter)
    await openai_router.generate_chat_completion(
        request, {'model': MODEL_ID, 'stream': False, 'messages': [dict(m) for m in messages]}, USER
    )
    assert chat_captured['url'].endswith('/chat/completions')
    chat_body = JSONCodec.loads(chat_captured['body'])
    assert 'input' not in chat_body
    assert all('reasoning_items' not in m for m in chat_body['messages'])
    assert chat_body['messages'][1]['tool_calls'][0]['id'] == 'call-1'

    # --- Responses connection: the same history becomes Responses input with reasoning.
    responses_captured: dict = {}
    responses_session = _FakeSession(responses_captured, _FakeUpstreamResponse({'id': 'resp-ok', 'output': []}))

    async def responses_session_getter():
        return responses_session

    async def responses_connection(_idx):
        return 'http://provider.example/v1', 'key', {'api_type': 'responses', 'provider': 'openai'}

    monkeypatch.setattr(openai_router, 'get_openai_connection', responses_connection)
    monkeypatch.setattr(openai_router, 'get_session', responses_session_getter)
    await openai_router.generate_chat_completion(
        request, {'model': MODEL_ID, 'stream': False, 'messages': [dict(m) for m in messages]}, USER
    )
    assert responses_captured['url'].endswith('/responses')
    responses_body = JSONCodec.loads(responses_captured['body'])
    reasoning = [item for item in responses_body['input'] if item['type'] == 'reasoning']
    assert [item['id'] for item in reasoning] == ['rs-paris-1']
    assert reasoning[0]['encrypted_content'] == 'ENC_REASONING_PARIS_1'


# ---------------------------------------------------------------------------
# Full recorded two-tool-round loop + persistence + next-turn rebuild
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_recorded_two_tool_rounds_input_and_persistence(monkeypatch: pytest.MonkeyPatch):
    provider = RecordedProvider()
    await provider.start()
    try:
        await _run_two_round_loop(monkeypatch, provider)

        assert len(provider.requests) == 3, 'expected the initial call plus two tool continuations'

        # Request #1: only the user question.
        first_input = _input_items_by_type(provider.requests[0])
        assert [item['type'] for item in first_input] == ['message']
        assert first_input[0]['role'] == 'user'

        # Request #2: round-1 reasoning is replayed ahead of its call and result.
        second_input = _input_items_by_type(provider.requests[1])
        assert [(i['type'], i.get('id') or i.get('call_id')) for i in second_input] == [
            ('message', None),
            ('reasoning', 'rs-paris-1'),
            ('function_call', 'call-paris-1'),
            ('function_call_output', 'call-paris-1'),
        ]
        assert second_input[1]['encrypted_content'] == 'ENC_REASONING_PARIS_1'

        # Request #3: both rounds, in original order with tool association intact.
        third_input = _input_items_by_type(provider.requests[2])
        assert [(i['type'], i.get('id') or i.get('call_id')) for i in third_input] == [
            ('message', None),
            ('reasoning', 'rs-paris-1'),
            ('function_call', 'call-paris-1'),
            ('function_call_output', 'call-paris-1'),
            ('reasoning', 'rs-lyon-2'),
            ('function_call', 'call-lyon-2'),
            ('function_call_output', 'call-lyon-2'),
        ]
        assert [i['encrypted_content'] for i in third_input if i['type'] == 'reasoning'] == [
            'ENC_REASONING_PARIS_1',
            'ENC_REASONING_LYON_2',
        ]
        # The reasoning immediately precedes the function call it led to.
        for reasoning_id, call_id in [('rs-paris-1', 'call-paris-1'), ('rs-lyon-2', 'call-lyon-2')]:
            r_idx = next(i for i, item in enumerate(third_input) if item.get('id') == reasoning_id)
            assert third_input[r_idx + 1]['type'] == 'function_call'
            assert third_input[r_idx + 1]['call_id'] == call_id
            assert third_input[r_idx + 2]['type'] == 'function_call_output'
            assert third_input[r_idx + 2]['call_id'] == call_id

        # History persistence: every reasoning item and tool pair is saved in order.
        saved = await Chats.get_message_by_id_and_message_id(CHAT_ID, ASSISTANT_MSG_ID)
        assert saved is not None
        persisted_output = saved.get('output') or []
        persisted_summary = [(item.get('type'), _item_key(item)) for item in persisted_output]
        assert persisted_summary == [
            ('reasoning', 'rs-paris-1'),
            ('function_call', 'call-paris-1'),
            ('function_call_output', 'call-paris-1'),
            ('reasoning', 'rs-lyon-2'),
            ('function_call', 'call-lyon-2'),
            ('function_call_output', 'call-lyon-2'),
            ('reasoning', 'rs-final-3'),
            ('message', 'msg-final-3'),
        ]
        persisted_reasoning = [i for i in persisted_output if i['type'] == 'reasoning']
        assert {i['id']: i.get('encrypted_content') for i in persisted_reasoning} == {
            'rs-paris-1': 'ENC_REASONING_PARIS_1',
            'rs-lyon-2': 'ENC_REASONING_LYON_2',
            'rs-final-3': 'ENC_REASONING_FINAL_3',
        }

        # Next turn: rebuild the request from the persisted chain exactly like
        # process_chat_payload -> process_messages_with_output does.
        chain = [
            saved,
            {'id': 'user-msg-2', 'role': 'user', 'content': 'Thanks! What about Marseille?'},
        ]
        for message in chain:
            if message.get('role') == 'assistant' and isinstance(message.get('output'), list):
                message['output'] = strip_tool_images(message['output'], MODEL_DICT)
        rebuilt = process_messages_with_output(chain, reasoning_format=None)
        rebuilt = sanitize_tool_pairs(rebuilt)
        rebuilt = normalize_messages_for_model({'messages': rebuilt})
        next_payload = convert_to_responses_payload({'model': MODEL_ID, 'messages': rebuilt['messages']})
        next_input = next_payload['input']
        next_reasoning = [item['id'] for item in next_input if item['type'] == 'reasoning']
        assert next_reasoning == ['rs-paris-1', 'rs-lyon-2', 'rs-final-3']
        # The new user question is the final item of the rebuilt input.
        assert next_input[-1]['type'] == 'message'
        assert next_input[-1]['role'] == 'user'
        assert 'Marseille' in json.dumps(next_input[-1]['content'])
        # Tool association survives the history reconstruction.
        associations = [
            (item.get('id') if item['type'] == 'reasoning' else item.get('call_id'), item['type'])
            for item in next_input
        ]
        assert ('rs-paris-1', 'reasoning') in associations
        assert ('call-paris-1', 'function_call') in associations
        assert ('call-paris-1', 'function_call_output') in associations
    finally:
        await provider.stop()


# ---------------------------------------------------------------------------
# Model switch / deleted branch / polluted history at the rebuild pipeline
# ---------------------------------------------------------------------------


def test_model_switch_strips_previous_model_encrypted_reasoning():
    old_assistant = {
        'id': 'asst-old',
        'role': 'assistant',
        'model': 'gpt-4o-chat-completions',
        'content': 'old answer',
        'output': [
            ROUND_1_REASONING,
            ROUND_1_CALL,
            {
                'type': 'function_call_output',
                'call_id': ROUND_1_CALL['call_id'],
                'output': [{'type': 'input_text', 'text': 'sunny'}],
                'status': 'completed',
            },
        ],
        'done': True,
    }
    chain = [
        {'id': 'user-1', 'role': 'user', 'content': 'first question'},
        old_assistant,
        {'id': 'user-2', 'role': 'user', 'content': 'second question on the new Responses model'},
    ]
    # Mirror process_chat_payload's model-bound cleanup.
    for message in chain:
        if message.get('role') == 'assistant' and isinstance(message.get('output'), list):
            if message.get('model') != MODEL_DICT['id']:
                message['output'] = strip_reasoning_details(message['output'])
            message['output'] = strip_tool_images(message['output'], MODEL_DICT)

    rebuilt = sanitize_tool_pairs(process_messages_with_output(chain, reasoning_format=None))
    payload = convert_to_responses_payload({'model': MODEL_ID, 'messages': rebuilt})
    reasoning = [item for item in payload['input'] if item['type'] == 'reasoning']
    assert reasoning == []
    # The tool pair itself is still useful history.
    assert any(item['type'] == 'function_call' and item['call_id'] == 'call-paris-1' for item in payload['input'])


def test_deleted_or_orphan_tool_branch_drops_its_reasoning():
    # An assistant turn whose tool result was deleted (or never persisted) is
    # an unpaired tool group; sanitize_tool_pairs removes the call together
    # with its replay-only reasoning items.
    orphan_assistant = {
        'role': 'assistant',
        'content': None,
        'reasoning_items': [ROUND_1_REASONING],
        'tool_calls': [
            {'id': 'call-missing-result', 'type': 'function', 'function': {'name': 'get_weather', 'arguments': '{}'}}
        ],
    }
    messages = sanitize_tool_pairs(
        process_messages_with_output([{'role': 'user', 'content': 'q'}, orphan_assistant], reasoning_format=None)
    )
    payload = convert_to_responses_payload({'model': MODEL_ID, 'messages': messages})
    assert [item for item in payload['input'] if item['type'] == 'reasoning'] == []
    assert [item for item in payload['input'] if item['type'] == 'function_call'] == []


def test_polluted_persisted_chain_filters_invalid_reasoning_on_next_turn():
    polluted = [
        ROUND_1_REASONING,
        {'type': 'reasoning', 'id': 'r-bad-1'},  # no encrypted state
        {'type': 'reasoning', 'encrypted_content': 'enc-no-id'},  # no id
        {'type': 'reasoning', 'id': 'r-bad-2', 'encrypted_content': ''},
        {'type': 'reasoning'},
        ROUND_1_CALL,
        {
            'type': 'function_call_output',
            'call_id': ROUND_1_CALL['call_id'],
            'output': [{'type': 'input_text', 'text': 'sunny'}],
            'status': 'completed',
        },
    ]
    chain = [
        {'role': 'user', 'content': 'q'},
        {
            'id': 'asst-polluted',
            'role': 'assistant',
            'model': MODEL_ID,
            'content': 'a',
            'output': polluted,
            'done': True,
        },
        {'role': 'user', 'content': 'next'},
    ]
    rebuilt = sanitize_tool_pairs(process_messages_with_output(chain, reasoning_format=None))
    payload = convert_to_responses_payload({'model': MODEL_ID, 'messages': rebuilt})
    reasoning_ids = [item['id'] for item in payload['input'] if item['type'] == 'reasoning']
    assert reasoning_ids == ['rs-paris-1']
