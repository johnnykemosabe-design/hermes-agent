"""Provider override capability refusal happens before Popen, without credential resolution."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture
def profile_board(tmp_path, monkeypatch):
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_connect import connect

    home = tmp_path / '.hermes'
    profile = home / 'profiles' / 'reviewer'
    profile.mkdir(parents=True)
    (profile / 'config.yaml').write_text(json.dumps({'model': {'provider': 'openai-codex', 'default': 'profile-model'}}))
    (profile / 'auth.json').write_text(json.dumps({'credential_pool': {'openai-codex': [{'id': 'fixture-entry'}]}}))
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('HERMES_HOME', str(home))
    monkeypatch.setenv('HERMES_KANBAN_HOME', str(home))
    monkeypatch.delenv('HERMES_KANBAN_DB', raising=False)
    monkeypatch.delenv('HERMES_DELEGATED_CHILD', raising=False)
    # A launch-profile key must not qualify a different assignee profile.
    monkeypatch.setenv('OPENAI_API_KEY', 'launch-profile-only-fixture')
    kb.init_db()
    with connect() as conn:
        yield conn, profile


@pytest.mark.parametrize('provider, admitted', [('openai', False), ('openai-codex', True)])
def test_dispatch_blocks_only_the_unroutable_provider_override(profile_board, monkeypatch, provider, admitted):
    from hermes_cli import kanban_db as kb, kanban_db_dispatch as dispatch

    conn, profile = profile_board
    spawned = []
    hooks = []

    def popen(argv, **kwargs):
        spawned.append((argv, kwargs['env']['HERMES_HOME']))
        kwargs['stdout'].close()
        return SimpleNamespace(pid=424242)

    monkeypatch.setattr('hermes_cli.kanban_db_dispatch.subprocess.Popen', popen)
    monkeypatch.setattr(kb, '_fire_worker_spawned_hook', lambda *args, **kw: hooks.append(args))
    tid = kb.create_task(conn, title='Pinned reviewer', assignee='reviewer',
                         model_override='pinned-model', provider_override=provider)
    result = dispatch.dispatch_once(conn, max_spawn=1, max_in_progress=10)
    task = kb.get_task(conn, tid)
    if admitted:
        assert len(spawned) == len(hooks) == 1
        assert spawned[0][1] == str(profile)
        assert [row[0] for row in result.spawned] == [tid]
        assert task.status == 'running' and task.block_kind is None
    else:
        assert spawned == hooks == []
        assert result.spawned == [] and result.auto_blocked == [tid]
        assert task.status == 'blocked' and task.block_kind == 'capability'
        assert task.worker_pid is None and task.consecutive_failures == 0
        event = next(e for e in kb.list_events(conn, tid) if e.kind == 'blocked')
        assert event.payload['kind'] == 'capability'
        assert "provider_override 'openai' has no credential/route in profile 'reviewer'" in event.payload['reason']
        # A second tick does not retry a capability block.
        dispatch.dispatch_once(conn, max_spawn=1, max_in_progress=10)
        assert spawned == []


@pytest.mark.parametrize('provider, config, pool, env_names, expected', [
    ('openai', {}, {}, {'OPENAI_API_KEY'}, True),
    ('openai', {}, {}, {'OPENAI_CODEX_TOKEN'}, False),
    ('openai', {}, {'openai-api': [{'id': 'opaque'}]}, set(), True),
    ('openai-codex', {}, {'openai-codex': [{'id': 'opaque'}]}, set(), True),
    ('openai-codex', {}, {'openai-codex': []}, set(), False),
    ('openrouter', {}, {}, {'OPENROUTER_API_KEY'}, True),
    ('custom:relay', {'providers': {'relay': {'base_url': 'https://example.invalid/v1'}}}, {}, set(), True),
    ('relay', {'providers': {'relay': {'base_url': 'https://example.invalid/v1'}}}, {}, set(), True),
    ('custom:relay', {'custom_providers': [{'name': 'Relay', 'base_url': 'https://example.invalid/v1'}]}, {}, set(), True),
    ('custom:relay', {'providers': {'relay': {'base_url': 'https://example.invalid/v1', 'enabled': False}}}, {}, set(), False),
    ('custom', {'model': {'provider': 'custom', 'base_url': 'http://localhost:8080/v1'}}, {}, set(), True),
    ('missing', {}, {}, set(), False),
])
def test_route_presence_never_reads_secret_fields(monkeypatch, provider, config, pool, env_names, expected):
    from hermes_cli.kanban_worker_preflight import _provider_present

    class NamesOnly(dict):
        def get(self, *args):
            raise AssertionError('secret value lookup')
        def __getitem__(self, name):
            raise AssertionError('secret value lookup')

    def forbidden(*args, **kwargs):
        raise AssertionError('credential resolution/rotation is forbidden in preflight')

    monkeypatch.setattr('agent.secret_scope.current_secret_scope', lambda: NamesOnly.fromkeys(env_names))
    monkeypatch.setattr('hermes_cli.auth.read_credential_pool', lambda name: pool.get(name, []))
    monkeypatch.setattr('agent.credential_pool.load_pool', forbidden)
    monkeypatch.setattr('hermes_cli.runtime_provider.resolve_runtime_provider', forbidden)
    monkeypatch.setattr('agent.secret_scope.get_secret', forbidden)
    assert _provider_present(provider, config) is expected


def test_preflight_accepts_the_assignee_env_key_without_changing_auth(profile_board):
    from hermes_cli.kanban_worker_preflight import refuse_unresolved_model

    _conn, profile = profile_board
    (profile / '.env').write_text('OPENAI_API_KEY=synthetic-presence-only\n')
    auth_before = (profile / 'auth.json').read_bytes()
    task = SimpleNamespace(provider_override='openai', assignee='reviewer')
    refuse_unresolved_model(task, str(profile))
    assert (profile / 'auth.json').read_bytes() == auth_before
