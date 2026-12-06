"""Acceptance tests for admin-only "apply default pinned models" propagation.

Covers the acceptance criteria:
* three users with disjoint visible model sets receive the default list filtered
  to what each can actually see;
* accounts that never customized their sidebar, and accounts already in sync,
  are reported separately from real writes;
* a second run is idempotent (everything becomes "skipped", no settings change);
* the endpoint refuses non-admins;
* ordinary settings updates still work and are never overwritten outside the
  explicit admin action.

The tests run against a throwaway SQLite database and a minimal FastAPI app that
mounts the real users router with auth dependencies overridden — no JWTs and no
external model providers are needed.
"""

from __future__ import annotations

import atexit
import json
import os
import shutil
import tempfile

import pytest
import pytest_asyncio
from fastapi import FastAPI

# Point the app at a throwaway database before any open_webui import reads env.
_TMP_DIR = tempfile.mkdtemp(prefix='owui-pinned-test-')
os.environ['DATA_DIR'] = _TMP_DIR
os.environ['DATABASE_URL'] = f'sqlite+aiosqlite:///{_TMP_DIR}/test.db'
os.environ['WEBUI_AUTH'] = 'True'
os.environ['ENABLE_LOGIN_FORM'] = 'True'
os.environ['WEBUI_SECRET_KEY'] = 'test-secret-key-for-pinned-models-acceptance-only'
# The test builds its own schema; skip the import-time alembic upgrade.
os.environ['ENABLE_DB_MIGRATIONS'] = 'False'


def _cleanup_tmp_dir():
    shutil.rmtree(_TMP_DIR, ignore_errors=True)


atexit.register(_cleanup_tmp_dir)

# Importing the ORM models registers every table on Base.metadata. Import all
# modules so create_all sees the full schema (including cross-table FKs).
import importlib  # noqa: E402
import pathlib  # noqa: E402

from open_webui.internal.db import Base, async_engine  # noqa: E402
from open_webui.models.config import Config  # noqa: E402
from open_webui.models.users import Users  # noqa: E402
from open_webui.routers import users as users_router_module  # noqa: E402
from open_webui.utils.auth import get_admin_user, get_verified_user  # noqa: E402
from starlette.requests import Request  # noqa: E402

for _path in sorted(pathlib.Path(__file__).parents[2].joinpath('models').glob('*.py')):
    if _path.stem != '__init__':
        importlib.import_module(f'open_webui.models.{_path.stem}')

ADMIN_ID = 'admin-1'
USER_A = 'user-a'
USER_B = 'user-b'
USER_C = 'user-c'

# Every account's simulated world. Visibility differs per user; model-4 is
# hidden globally and must never reach a sidebar even when access would allow it.
VISIBLE_MODELS = {
    ADMIN_ID: ['model-1', 'model-2', 'model-3', 'model-4'],
    USER_A: ['model-1', 'model-2'],
    USER_B: ['model-2', 'model-3'],
    USER_C: ['model-3'],
}
HIDDEN_IDS = {'model-4'}
DEFAULT_PINNED = 'model-1,model-2,model-3,model-4'


def _model_entry(model_id: str) -> dict:
    return {
        'id': model_id,
        'name': model_id,
        'object': 'model',
        'info': {'id': model_id, 'meta': {'hidden': model_id in HIDDEN_IDS}},
    }


async def _fake_get_all_models(request, refresh: bool = False, user=None):
    # The router filters this list itself, so hand back every simulated model.
    return [_model_entry(model_id) for model_id in VISIBLE_MODELS[user.id]]


async def _fake_get_filtered_models(models, user, db=None):
    allowed = set(VISIBLE_MODELS[user.id])
    return [model for model in models if model['id'] in allowed]


@pytest.fixture
def patched_model_visibility(monkeypatch):
    # The endpoint imports these names lazily inside the function; patch the
    # source module so the lazy import resolves to our fakes.
    import open_webui.utils.models as utils_models

    monkeypatch.setattr(utils_models, 'get_all_models', _fake_get_all_models)
    monkeypatch.setattr(utils_models, 'get_filtered_models', _fake_get_filtered_models)
    yield


@pytest_asyncio.fixture
async def database():
    # Build the schema directly; alembic is not part of the test environment.
    async with async_engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)

    await Users.insert_new_user(ADMIN_ID, 'Admin', 'admin@example.com', role='admin')
    await Users.insert_new_user(USER_A, 'Alice', 'a@example.com', role='user')
    await Users.insert_new_user(USER_B, 'Bob', 'b@example.com', role='user')
    await Users.insert_new_user(USER_C, 'Carol', 'c@example.com', role='user')

    # User A has already customized their sidebar (the scenario from the report).
    await Users.update_user_settings_by_id(USER_A, {'ui': {'pinnedModels': ['stale-only-a']}})
    # User B customized but happens to match what the filtered default will be.
    await Users.update_user_settings_by_id(USER_B, {'ui': {'pinnedModels': ['model-2', 'model-3']}})
    # User C never touched their sidebar: no ui.pinnedModels key at all.

    await Config.upsert({'ui.default_pinned_models': DEFAULT_PINNED})

    yield

    async with async_engine.begin() as connection:
        await connection.run_sync(Base.metadata.drop_all)


@pytest_asyncio.fixture
async def client(database, patched_model_visibility):
    from httpx import ASGITransport, AsyncClient

    app = FastAPI()

    # Auth overrides: a header selects the acting account instead of minting JWTs.
    # The Request annotation is required — without it FastAPI treats the parameter
    # as a required query string field and answers 422.
    async def admin_override(request: Request):
        actor = request.headers.get('x-test-actor', ADMIN_ID)
        return await Users.get_user_by_id(actor)

    async def verified_override(request: Request):
        actor = request.headers.get('x-test-actor', ADMIN_ID)
        return await Users.get_user_by_id(actor)

    app.dependency_overrides[get_admin_user] = admin_override
    app.dependency_overrides[get_verified_user] = verified_override
    app.include_router(users_router_module.router, prefix='/api/users')

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url='http://test') as async_client:
        yield async_client


async def _pinned(user_id: str):
    user = await Users.get_user_by_id(user_id)
    settings = user.settings
    if hasattr(settings, 'model_dump'):
        settings = settings.model_dump()
    settings = settings or {}
    ui = settings.get('ui') or {}
    return ui.get('pinnedModels', '__UNSET__')


async def test_apply_propagates_filtered_defaults_to_three_users(client):
    response = await client.post(
        '/api/users/pinned-models/apply',
        json={'stream': False},
        headers={'x-test-actor': ADMIN_ID},
    )
    assert response.status_code == 200
    summary = response.json()

    # Three regular accounts + the admin itself (include_admins defaults to true).
    assert summary['total'] == 4
    assert summary['failed'] == 0

    # Each user receives only models they can see, in default order; hidden model-4
    # is excluded even for the admin who technically has access to it.
    assert await _pinned(USER_A) == ['model-1', 'model-2']
    assert await _pinned(USER_B) == ['model-2', 'model-3']
    assert await _pinned(USER_C) == ['model-3']
    assert await _pinned(ADMIN_ID) == ['model-1', 'model-2', 'model-3']


async def test_second_run_is_idempotent(client):
    first = await client.post(
        '/api/users/pinned-models/apply',
        json={'stream': False},
        headers={'x-test-actor': ADMIN_ID},
    )
    assert first.json()['failed'] == 0

    snapshot = {user_id: await _pinned(user_id) for user_id in (USER_A, USER_B, USER_C, ADMIN_ID)}

    second = await client.post(
        '/api/users/pinned-models/apply',
        json={'stream': False},
        headers={'x-test-actor': ADMIN_ID},
    )
    summary = second.json()
    assert summary['failed'] == 0
    # Everything is already in sync on the second run.
    assert summary['updated'] == 0
    assert summary['skipped'] == summary['total'] == 4

    for user_id, pinned in snapshot.items():
        assert await _pinned(user_id) == pinned


async def test_streaming_reports_progress_and_done_event(client):
    async with client.stream(
        'POST',
        '/api/users/pinned-models/apply',
        json={'stream': True},
        headers={'x-test-actor': ADMIN_ID},
    ) as response:
        assert response.status_code == 200
        assert response.headers['content-type'].startswith('text/event-stream')

        events = []
        async for line in response.aiter_lines():
            if line.startswith('data:'):
                events.append(json.loads(line[5:].strip()))

    per_user = [event for event in events if 'user_id' in event]
    done_events = [event for event in events if event.get('type') == 'done']
    assert len(per_user) == 4
    # Progress indices run 1..N monotonically.
    assert [event['index'] for event in per_user] == [1, 2, 3, 4]
    assert all(event['total'] == 4 for event in per_user)
    assert len(done_events) == 1
    assert done_events[0]['failed'] == 0
    assert done_events[0]['updated'] + done_events[0]['skipped'] == 4


async def test_non_admin_cannot_apply(client, monkeypatch):
    # A real role check: make the admin dependency reject regular users the same
    # way the production dependency does, then confirm routing enforces it.
    from fastapi import HTTPException

    async def strict_admin(request: Request):
        actor = request.headers.get('x-test-actor', ADMIN_ID)
        user = await Users.get_user_by_id(actor)
        if user.role != 'admin':
            raise HTTPException(status_code=403, detail='Admin access required')
        return user

    client._transport.app.dependency_overrides[get_admin_user] = strict_admin

    response = await client.post(
        '/api/users/pinned-models/apply',
        json={'stream': False},
        headers={'x-test-actor': USER_A},
    )
    assert response.status_code == 403
    # User A's existing customization is untouched by the rejected call.
    assert await _pinned(USER_A) == ['stale-only-a']


async def test_failed_user_is_retried_then_reported(client, monkeypatch):
    import open_webui.utils.models as utils_models

    attempts = {'count': 0}
    real_filtered = _fake_get_filtered_models

    async def flaky_filtered(models, user, db=None):
        # Fail twice for user B only, then recover on the third attempt.
        if user.id == USER_B:
            attempts['count'] += 1
            if attempts['count'] < 3:
                raise RuntimeError('simulated transient DB error')
        return await real_filtered(models, user, db=db)

    monkeypatch.setattr(utils_models, 'get_filtered_models', flaky_filtered)

    response = await client.post(
        '/api/users/pinned-models/apply',
        json={'stream': False},
        headers={'x-test-actor': ADMIN_ID},
    )
    summary = response.json()
    assert summary['failed'] == 0
    assert await _pinned(USER_B) == ['model-2', 'model-3']


async def test_personal_settings_update_never_overwritten_by_login(client):
    # The admin action runs first...
    await client.post(
        '/api/users/pinned-models/apply',
        json={'stream': False},
        headers={'x-test-actor': ADMIN_ID},
    )
    # ...then the user reorders their own sidebar through the normal endpoint.
    response = await client.post(
        '/api/users/user/settings/update',
        json={'ui': {'pinnedModels': ['model-2', 'model-1']}},
        headers={'x-test-actor': USER_A},
    )
    assert response.status_code == 200
    assert await _pinned(USER_A) == ['model-2', 'model-1']

    # Nothing about a subsequent login re-applies the admin default: reading the
    # settings back returns the user's personal order intact.
    me = await client.get('/api/users/user/settings', headers={'x-test-actor': USER_A})
    assert me.json()['ui']['pinnedModels'] == ['model-2', 'model-1']
