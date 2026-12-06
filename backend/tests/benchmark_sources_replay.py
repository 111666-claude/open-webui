#!/usr/bin/env python3
"""Fixed 40 x 50 KB tool-event replay: write amplification vs final citations.

The workload replays 40 ``source`` tool events, each carrying a ~50 KB knowledge
segment, through the same persistence entry point the Open WebUI socket event
relay uses (``Chats.append_message_sources_by_id_and_message_id`` / the real
``get_event_emitter`` closure).

Two implementations are measured on identical workloads:

* ``legacy`` — the previous relay behaviour: read the whole accumulated
  ``sources`` list, append in Python, re-upsert the full message row. Every
  event binds the entire growing JSON array, so write bytes are quadratic.
* ``incremental`` — the fixed behaviour: one delta-only JSON append UPDATE per
  new source with a canonical-content fingerprint dedup. Write bytes are linear
  in the total source size; duplicate events and retries converge.

The script reports database write bytes (SQL statement + bound parameter
payload captured at the SQLAlchemy cursor boundary), the final citation order
and numbers, duplicate-replay convergence and a linearity slope check.

Run from anywhere:

    python3 backend/tests/benchmark_sources_replay.py
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import tempfile
import unittest.mock
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = REPO_ROOT / 'backend'
sys.path.insert(0, str(BACKEND_DIR))

SEGMENT_COUNT = 40
SEGMENT_BYTES = 50 * 1024
SCALE_SMALL = 10

# --- Isolated, migration-free SQLite database (must precede open_webui import).
BENCH_DIR = Path(tempfile.mkdtemp(prefix='uid8-sources-bench-'))
os.environ['WEBUI_SECRET_KEY'] = 'benchmark-secret-key'
os.environ['ENABLE_DB_MIGRATIONS'] = 'false'
os.environ['DATABASE_ENABLE_SQLITE_WAL'] = 'false'
os.environ['DATABASE_URL'] = f'sqlite:///{BENCH_DIR}/sources_replay.db'

from open_webui.internal.db import AsyncSessionLocal, async_engine  # noqa: E402
from open_webui.models.chat_messages import ChatMessage  # noqa: E402
from open_webui.models.chats import Chat, Chats  # noqa: E402
from sqlalchemy import event  # noqa: E402


def make_segment(index: int, size: int = SEGMENT_BYTES) -> dict[str, Any]:
    """Build one citation source shaped like a ``view_knowledge_file`` result."""
    header = f'knowledge segment {index:03d} '
    body = header + ('s' * max(0, size - len(header)))
    return {
        'source': {
            'id': f'kb-file-{index:03d}',
            'name': f'knowledge_segment_{index:03d}.txt',
            'type': 'file',
        },
        'document': [body],
        'metadata': [
            {
                'file_id': f'kb-file-{index:03d}',
                'name': f'knowledge_segment_{index:03d}.txt',
                'source': f'knowledge_segment_{index:03d}.txt',
                'segment_index': index,
            }
        ],
        # Citation numbers are assigned before emission and must survive storage.
        'citation_ids': [index + 1],
    }


class WriteByteCounter:
    """Sum the bytes of write SQL statements and their bound payloads."""

    WRITE_PREFIXES = ('insert', 'update', 'delete', 'replace', 'create', 'drop', 'alter')

    def __init__(self, engine) -> None:
        self.bytes_written = 0
        self.statements = 0
        self._listener = lambda conn, cursor, statement, parameters, context, executemany: self._count(
            statement, parameters
        )
        event.listen(engine.sync_engine, 'before_cursor_execute', self._listener)

    def _value_bytes(self, value: Any) -> int:
        if value is None:
            return 0
        if isinstance(value, str):
            return len(value.encode('utf-8'))
        if isinstance(value, (bytes, bytearray)):
            return len(value)
        try:
            return len(json.dumps(value, ensure_ascii=False, default=str).encode('utf-8'))
        except (TypeError, ValueError):
            return len(str(value).encode('utf-8'))

    def _count(self, statement: str, parameters: Any) -> None:
        if not statement.lstrip().lower().startswith(self.WRITE_PREFIXES):
            return
        self.statements += 1
        self.bytes_written += len(statement.encode('utf-8'))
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

    def reset(self) -> None:
        self.bytes_written = 0
        self.statements = 0


async def prepare_chat(chat_id: str, message_id: str, user_id: str = 'bench-user') -> None:
    async with AsyncSessionLocal() as session:
        session.add(
            Chat(
                id=chat_id,
                user_id=user_id,
                title='sources replay',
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


async def run_legacy_replay(chat_id: str, message_id: str, count: int) -> list[dict]:
    """The pre-fix relay branch: read all sources, append, rewrite the message."""
    for i in range(count):
        data = make_segment(i)
        sources = await Chats.get_message_metadata(chat_id, message_id, 'sources')
        if not isinstance(sources, list):
            sources = []
        sources.append(data)
        await Chats.upsert_message_to_chat_by_id_and_message_id(chat_id, message_id, {'sources': sources}, touch=False)
    message = await Chats.get_message_by_id_and_message_id(chat_id, message_id)
    return message.get('sources') or []


async def run_incremental_replay(chat_id: str, message_id: str, count: int) -> list[dict]:
    """The fixed relay branch via the new incremental model API."""
    for i in range(count):
        await Chats.append_message_sources_by_id_and_message_id(chat_id, message_id, make_segment(i))
    message = await Chats.get_message_by_id_and_message_id(chat_id, message_id)
    return message.get('sources') or []


async def run_emitter_replay(chat_id: str, message_id: str, count: int) -> list[dict]:
    """Replay raw tool ``source`` events through the real socket event emitter."""
    from open_webui.socket import main as socket_main

    emitter = await socket_main.get_event_emitter(
        {'user_id': 'bench-user', 'chat_id': chat_id, 'message_id': message_id}
    )
    noop_emit = unittest.mock.AsyncMock()
    with unittest.mock.patch.object(socket_main.sio, 'emit', new=noop_emit):
        for i in range(count):
            await emitter({'type': 'source', 'data': make_segment(i)})
    message = await Chats.get_message_by_id_and_message_id(chat_id, message_id)
    return message.get('sources') or []


def citation_order_ok(sources: list[dict], count: int) -> bool:
    ids = [s.get('source', {}).get('id') for s in sources]
    numbers = [(s.get('citation_ids') or [None])[0] for s in sources if isinstance(s, dict)]
    return ids == [f'kb-file-{i:03d}' for i in range(count)] and numbers == list(range(1, count + 1))


def kb(num_bytes: int) -> float:
    return num_bytes / 1024


async def main_async() -> int:
    # Schema for the two tables the persistence path touches.
    async with async_engine.begin() as conn:
        await conn.run_sync(lambda connection: Chat.__table__.create(connection, checkfirst=True))
        await conn.run_sync(lambda connection: ChatMessage.__table__.create(connection, checkfirst=True))

    counter = WriteByteCounter(async_engine)
    results: list[dict[str, Any]] = []
    checks: list[tuple[str, bool, str]] = []

    async def scenario(label: str, chat_id: str, message_id: str, count: int, runner) -> list[dict]:
        await prepare_chat(chat_id, message_id)
        counter.reset()
        sources = await runner(chat_id, message_id, count)
        results.append(
            {
                'scenario': label,
                'n': count,
                'write_bytes': counter.bytes_written,
                'write_statements': counter.statements,
                'sources': len(sources),
                'order_ok': citation_order_ok(sources, count),
            }
        )
        return sources

    # --- Fixed 40 x 50 KB comparison: legacy vs incremental (model entry).
    legacy40 = await scenario(
        'legacy read-all/rewrite', 'chat-legacy-40', 'msg-legacy-40', SEGMENT_COUNT, run_legacy_replay
    )
    new40 = await scenario(
        'incremental delta-append', 'chat-new-40', 'msg-new-40', SEGMENT_COUNT, run_incremental_replay
    )

    # --- Linearity slope at N=10 vs N=40 for both implementations.
    await scenario('legacy read-all/rewrite', 'chat-legacy-10', 'msg-legacy-10', SCALE_SMALL, run_legacy_replay)
    await scenario('incremental delta-append', 'chat-new-10', 'msg-new-10', SCALE_SMALL, run_incremental_replay)

    # --- Faithful tool-event replay through the production emitter.
    emitter_sources = await scenario(
        'real emitter tool replay', 'chat-emitter-40', 'msg-emitter-40', SEGMENT_COUNT, run_emitter_replay
    )

    # --- Duplicate tool events / full retry replay must converge.
    dup_chat, dup_msg = 'chat-dup', 'msg-dup'
    await prepare_chat(dup_chat, dup_msg)
    for _ in range(2):  # replay the whole fixed stream twice (redelivery + retry)
        for i in range(SEGMENT_COUNT):
            await Chats.append_message_sources_by_id_and_message_id(dup_chat, dup_msg, make_segment(i))
    counter.reset()
    for i in range(SEGMENT_COUNT):  # one more identical replay, measured
        await Chats.append_message_sources_by_id_and_message_id(dup_chat, dup_msg, make_segment(i))
    duplicate_replay_bytes = counter.bytes_written
    dup_message = await Chats.get_message_by_id_and_message_id(dup_chat, dup_msg)
    dup_sources = dup_message.get('sources') or []

    # --- Multi-user isolation: a second user/chat never sees the first's sources.
    iso_chat_a, iso_msg_a, iso_chat_b, iso_msg_b = 'chat-iso-a', 'msg-iso-a', 'chat-iso-b', 'msg-iso-b'
    await prepare_chat(iso_chat_a, iso_msg_a, user_id='user-a')
    await prepare_chat(iso_chat_b, iso_msg_b, user_id='user-b')
    await Chats.append_message_sources_by_id_and_message_id(iso_chat_a, iso_msg_a, make_segment(0))
    await Chats.append_message_sources_by_id_and_message_id(iso_chat_b, iso_msg_b, make_segment(39))
    read_a = await Chats.get_message_by_id_and_message_id(iso_chat_a, iso_msg_a)
    read_b = await Chats.get_message_by_id_and_message_id(iso_chat_b, iso_msg_b)
    iso_ok = (
        len(read_a.get('sources') or []) == 1
        and read_a['sources'][0]['source']['id'] == 'kb-file-000'
        and len(read_b.get('sources') or []) == 1
        and read_b['sources'][0]['source']['id'] == 'kb-file-039'
    )

    # --- Report.
    print('\n=== Source persistence replay: 40 segments x 50 KB ===')
    print(f'{"scenario":32s} {"N":>3s} {"write bytes":>14s} {"KB":>9s} {"stmts":>6s} {"refs":>5s} order')
    for r in results:
        print(
            f'{r["scenario"]:32s} {r["n"]:>3d} {r["write_bytes"]:>14,d} '
            f'{kb(r["write_bytes"]):>9,.1f} {r["write_statements"]:>6d} '
            f'{r["sources"]:>5d} {"OK" if r["order_ok"] else "FAIL"}'
        )
    print(
        f'\nDuplicate/retry replay: final refs={len(dup_sources)} '
        f'(expect {SEGMENT_COUNT}), third full replay write bytes={duplicate_replay_bytes:,d} (expect 0)'
    )
    print(f'Multi-user isolation: {"OK" if iso_ok else "FAIL"}')

    legacy40_bytes = next(r['write_bytes'] for r in results if r['scenario'].startswith('legacy') and r['n'] == 40)
    new40_bytes = next(
        r['write_bytes'] for r in results if r['scenario'] == 'incremental delta-append' and r['n'] == 40
    )
    legacy10_bytes = next(r['write_bytes'] for r in results if r['scenario'].startswith('legacy') and r['n'] == 10)
    new10_bytes = next(
        r['write_bytes'] for r in results if r['scenario'] == 'incremental delta-append' and r['n'] == 10
    )
    total_source_bytes = SEGMENT_COUNT * SEGMENT_BYTES

    legacy_slope = legacy40_bytes / max(1, legacy10_bytes)
    new_slope = new40_bytes / max(1, new10_bytes)
    print(f'\nSlope N=40/N=10: legacy={legacy_slope:.2f} (quadratic ~14.9), incremental={new_slope:.2f} (linear ~4.0)')
    print(f'Incremental write/total-source ratio at N=40: {new40_bytes / total_source_bytes:.3f} (linear ~1.0)')
    print(f'Write reduction vs legacy at N=40: {legacy40_bytes / max(1, new40_bytes):.1f}x')

    checks.append(('legacy keeps 40 ordered citations', citation_order_ok(legacy40, SEGMENT_COUNT), ''))
    checks.append(('incremental keeps 40 ordered citations', citation_order_ok(new40, SEGMENT_COUNT), ''))
    checks.append(('real emitter keeps 40 ordered citations', citation_order_ok(emitter_sources, SEGMENT_COUNT), ''))
    checks.append(
        ('incremental writes are linear (N40/N10 in [3.6, 4.4])', 3.6 <= new_slope <= 4.4, f'slope={new_slope:.2f}')
    )
    checks.append(
        (
            'incremental N=40 bytes within 1.6x total source size',
            new40_bytes <= int(total_source_bytes * 1.6),
            f'{new40_bytes} vs {total_source_bytes}',
        )
    )
    checks.append(('legacy amplification is quadratic (N40/N10 > 10)', legacy_slope > 10, f'slope={legacy_slope:.2f}'))
    checks.append(
        (
            'incremental cuts writes by >= 10x vs legacy',
            legacy40_bytes >= new40_bytes * 10,
            f'{legacy40_bytes} vs {new40_bytes}',
        )
    )
    checks.append(
        ('duplicate/retry replay yields exactly 40 refs', len(dup_sources) == SEGMENT_COUNT, str(len(dup_sources)))
    )
    checks.append(('duplicate replay performs no writes', duplicate_replay_bytes == 0, str(duplicate_replay_bytes)))
    checks.append(('multi-user chats stay isolated', iso_ok, ''))

    print('\n=== Checks ===')
    failed = 0
    for name, ok, detail in checks:
        print(f'[{"PASS" if ok else "FAIL"}] {name}' + (f' ({detail})' if detail and not ok else ''))
        if not ok:
            failed += 1

    await async_engine.dispose()
    shutil.rmtree(BENCH_DIR, ignore_errors=True)
    if failed:
        print(f'\nBENCHMARK FAILED: {failed} check(s) failed')
        return 1
    print('\nBENCHMARK PASSED: source persistence is incremental and linear.')
    return 0


if __name__ == '__main__':
    raise SystemExit(asyncio.run(main_async()))
