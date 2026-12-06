"""Behavioral tests for incremental source persistence.

These exercise the same replay the acceptance benchmark uses: fixed 40
segments of ~50 KB tool source events, plus duplicate delivery, injected
failure + retry, reconnect recovery and multi-user isolation.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any
from unittest import mock

# Self-contained bootstrap: make ``backend/`` importable and use an isolated,
# migration-free SQLite database before any ``open_webui`` module reads env.
BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))
_TEST_DB_DIR = Path(tempfile.gettempdir()) / 'uid8-openwebui-sources-tests'
_TEST_DB_DIR.mkdir(parents=True, exist_ok=True)
os.environ.setdefault('WEBUI_SECRET_KEY', 'pytest-secret-key')
os.environ.setdefault('ENABLE_DB_MIGRATIONS', 'false')
os.environ.setdefault('DATABASE_ENABLE_SQLITE_WAL', 'false')
os.environ['DATABASE_URL'] = f'sqlite:///{_TEST_DB_DIR}/sources_pytest.db'

from open_webui.internal.db import AsyncSessionLocal, async_engine  # noqa: E402
from open_webui.models.chat_messages import ChatMessage, ChatMessageTable  # noqa: E402
from open_webui.models.chats import Chat, Chats  # noqa: E402
from sqlalchemy import event  # noqa: E402

SEGMENTS = 40
SEGMENT_SIZE = 50 * 1024


def segment(index: int, size: int = SEGMENT_SIZE) -> dict[str, Any]:
    header = f'knowledge segment {index:03d} '
    return {
        'source': {
            'id': f'kb-file-{index:03d}',
            'name': f'knowledge_segment_{index:03d}.txt',
            'type': 'file',
        },
        'document': [header + 's' * max(0, size - len(header))],
        'metadata': [
            {
                'file_id': f'kb-file-{index:03d}',
                'name': f'knowledge_segment_{index:03d}.txt',
                'source': f'knowledge_segment_{index:03d}.txt',
            }
        ],
        'citation_ids': [index + 1],
    }


class WriteCounter:
    def __init__(self) -> None:
        self.bytes_written = 0
        self._listener = self._count

    def _value_bytes(self, value: Any) -> int:
        if isinstance(value, str):
            return len(value.encode())
        if isinstance(value, (bytes, bytearray)):
            return len(value)
        try:
            return len(json.dumps(value, ensure_ascii=False, default=str).encode())
        except (TypeError, ValueError):
            return len(str(value).encode())

    def _count(self, conn, cursor, statement, parameters, context, executemany) -> None:
        if (
            not statement.lstrip()
            .lower()
            .startswith(('insert', 'update', 'delete', 'replace', 'create', 'drop', 'alter'))
        ):
            return
        self.bytes_written += len(statement.encode())
        if isinstance(parameters, dict):
            self.bytes_written += sum(self._value_bytes(v) for v in parameters.values())
        elif isinstance(parameters, (list, tuple)):
            for param in parameters:
                if isinstance(param, dict):
                    self.bytes_written += sum(self._value_bytes(v) for v in param.values())
                elif isinstance(param, (list, tuple)):
                    self.bytes_written += sum(self._value_bytes(v) for v in param)
                else:
                    self.bytes_written += self._value_bytes(param)

    def attach(self) -> WriteCounter:
        event.listen(async_engine.sync_engine, 'before_cursor_execute', self._listener)
        return self

    def detach(self) -> None:
        event.remove(async_engine.sync_engine, 'before_cursor_execute', self._listener)


async def create_tables() -> None:
    async with async_engine.begin() as conn:
        await conn.run_sync(lambda c: Chat.__table__.create(c, checkfirst=True))
        await conn.run_sync(lambda c: ChatMessage.__table__.create(c, checkfirst=True))


async def make_chat(chat_id: str, message_id: str, user_id: str = 'test-user') -> None:
    async with AsyncSessionLocal() as session:
        session.add(
            Chat(
                id=chat_id,
                user_id=user_id,
                title='test chat',
                chat={},
                created_at=1,
                updated_at=1,
            )
        )
        session.add(
            ChatMessage(
                id=f'{chat_id}-{message_id}',
                chat_id=chat_id,
                user_id=user_id,
                role='assistant',
                content='',
                done=False,
                created_at=1,
                updated_at=1,
            )
        )
        await session.commit()


def assert_citations(sources: list[dict], count: int) -> None:
    assert len(sources) == count
    assert [s['source']['id'] for s in sources] == [f'kb-file-{i:03d}' for i in range(count)]
    assert [s['citation_ids'][0] for s in sources] == list(range(1, count + 1))
    # The large segment body survives intact.
    assert len(sources[-1]['document'][0]) == SEGMENT_SIZE


def run(coro) -> Any:
    async def wrapper():
        try:
            return await coro
        finally:
            await async_engine.dispose()

    return asyncio.run(wrapper())


def test_40_segments_linear_writes_and_citations() -> None:
    async def scenario() -> None:
        await create_tables()
        cid = f'lin-{uuid.uuid4().hex[:10]}'
        mid = 'msg'
        await make_chat(cid, mid)

        counter = WriteCounter().attach()
        try:
            for i in range(SEGMENTS):
                await Chats.append_message_sources_by_id_and_message_id(cid, mid, segment(i))
            counter_bytes_40 = counter.bytes_written
        finally:
            counter.detach()

        message = await Chats.get_message_by_id_and_message_id(cid, mid)
        assert_citations(message['sources'], SEGMENTS)

        # Scaling check at N=10 on a fresh chat.
        cid10 = f'lin10-{uuid.uuid4().hex[:10]}'
        await make_chat(cid10, mid)
        counter10 = WriteCounter().attach()
        try:
            for i in range(10):
                await Chats.append_message_sources_by_id_and_message_id(cid10, mid, segment(i))
            counter_bytes_10 = counter10.bytes_written
        finally:
            counter10.detach()

        message10 = await Chats.get_message_by_id_and_message_id(cid10, mid)
        assert_citations(message10['sources'], 10)

        total = SEGMENTS * SEGMENT_SIZE
        assert counter_bytes_40 <= int(total * 1.5), counter_bytes_40
        slope = counter_bytes_40 / max(1, counter_bytes_10)
        assert 3.6 <= slope <= 4.4, f'linear slope expected ~4, got {slope:.2f}'

    run(scenario())


def test_duplicate_events_and_failed_retry_converge() -> None:
    async def scenario() -> None:
        await create_tables()
        cid = f'dup-{uuid.uuid4().hex[:10]}'
        mid = 'msg'
        await make_chat(cid, mid)

        # The fixed stream delivered once, then replayed twice (redelivery/retry).
        for _ in range(3):
            for i in range(SEGMENTS):
                await Chats.append_message_sources_by_id_and_message_id(cid, mid, segment(i))

        message = await Chats.get_message_by_id_and_message_id(cid, mid)
        assert_citations(message['sources'], SEGMENTS)

        # A new segment whose persistence fails once must not leave a partial
        # or duplicated row; retrying the same event converges to exactly one.
        original = ChatMessageTable.append_message_sources
        state = {'fail': True}

        async def flaky_append(self, message_id, chat_id, sources, db=None):
            if state['fail']:
                state['fail'] = False
                raise RuntimeError('injected database failure')
            return await original(self, message_id, chat_id, sources, db=db)

        with mock.patch.object(ChatMessageTable, 'append_message_sources', flaky_append):
            failed = await Chats.append_message_sources_by_id_and_message_id(cid, mid, segment(40))
        assert failed is None  # relay stays resilient, like the old upsert path

        retried = await Chats.append_message_sources_by_id_and_message_id(cid, mid, segment(40))
        assert retried is not None
        # Replaying the retried event again is a no-op for the stored list.
        await Chats.append_message_sources_by_id_and_message_id(cid, mid, segment(40))

        message = await Chats.get_message_by_id_and_message_id(cid, mid)
        assert len(message['sources']) == SEGMENTS + 1
        assert message['sources'][-1]['source']['id'] == 'kb-file-040'

    run(scenario())


def test_real_emitter_replay_preserves_citations_and_broadcasts() -> None:
    async def scenario() -> None:
        from open_webui.socket import main as socket_main

        await create_tables()
        cid = f'emit-{uuid.uuid4().hex[:10]}'
        mid = 'msg'
        await make_chat(cid, mid)

        emitter = await socket_main.get_event_emitter({'user_id': 'test-user', 'chat_id': cid, 'message_id': mid})
        emit_mock = mock.AsyncMock()
        with mock.patch.object(socket_main.sio, 'emit', new=emit_mock):
            for i in range(SEGMENTS):
                await emitter({'type': 'source', 'data': segment(i)})

            # Code-execution sources keep their dedicated channel and must not
            # be appended to the citation sources list (old branch condition).
            await emitter(
                {
                    'type': 'source',
                    'data': {'type': 'code_execution', 'id': 'exec-1', 'code': 'print(1)'},
                }
            )

        message = await Chats.get_message_by_id_and_message_id(cid, mid)
        assert_citations(message['sources'], SEGMENTS)

        # The event is still broadcast to the user room exactly as before
        # (the relay emits once to the user room and, for saved chats, once
        # more to the shared-chat room). Count the primary user-room frames.
        user_room_frames = [
            call.args[1]
            for call in emit_mock.call_args_list
            if len(call.args) > 1
            and isinstance(call.args[1], dict)
            and not call.args[1].get('shared')
            and call.args[1].get('data', {}).get('type') == 'source'
        ]
        # 40 citation sources plus the one code_execution envelope.
        assert len(user_room_frames) == SEGMENTS + 1
        first_frame_data = user_room_frames[0]['data']['data']
        assert first_frame_data['source']['id'] == 'kb-file-000'
        assert first_frame_data['citation_ids'] == [1]

    run(scenario())


def test_reconnect_recovery_reads_appended_sources() -> None:
    async def scenario() -> None:
        from open_webui.socket import main as socket_main

        await create_tables()
        cid = f'rec-{uuid.uuid4().hex[:10]}'
        mid = 'msg'
        await make_chat(cid, mid)

        # First half persisted before a disconnect.
        for i in range(20):
            await Chats.append_message_sources_by_id_and_message_id(cid, mid, segment(i))

        # Reconnect: the page reloads the chat from the message rows, and a
        # fresh emitter (new worker/session) appends the remaining half.
        metadata_sources = await Chats.get_message_metadata(cid, mid, 'sources')
        assert len(metadata_sources) == 20

        emitter = await socket_main.get_event_emitter({'user_id': 'test-user', 'chat_id': cid, 'message_id': mid})
        with mock.patch.object(socket_main.sio, 'emit', new=mock.AsyncMock()):
            for i in range(20, SEGMENTS):
                await emitter({'type': 'source', 'data': segment(i)})

        reloaded = await Chats.get_message_by_id_and_message_id(cid, mid)
        assert_citations(reloaded['sources'], SEGMENTS)

    run(scenario())


def test_multi_user_isolation() -> None:
    async def scenario() -> None:
        await create_tables()
        chat_a = f'iso-a-{uuid.uuid4().hex[:8]}'
        chat_b = f'iso-b-{uuid.uuid4().hex[:8]}'
        await make_chat(chat_a, 'msg', user_id='user-a')
        await make_chat(chat_b, 'msg', user_id='user-b')

        await Chats.append_message_sources_by_id_and_message_id(chat_a, 'msg', segment(0))
        await Chats.append_message_sources_by_id_and_message_id(chat_b, 'msg', segment(39))

        read_a = await Chats.get_message_by_id_and_message_id(chat_a, 'msg')
        read_b = await Chats.get_message_by_id_and_message_id(chat_b, 'msg')

        assert [s['source']['id'] for s in read_a['sources']] == ['kb-file-000']
        assert [s['source']['id'] for s in read_b['sources']] == ['kb-file-039']

        # The storage primitive is scoped by the composite chat/message id:
        # an unknown message id is a no-op rather than writing elsewhere.
        missing = await Chats.append_message_sources_by_id_and_message_id(chat_a, 'does-not-exist', segment(1))
        assert missing is None

    run(scenario())
