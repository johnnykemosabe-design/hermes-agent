"""Kanban pins must not borrow a profile's credential or mid-turn fallback ladder."""
import json
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from gateway.run import GatewayRunner  # bootstrap before the per-test I/O fence
from run_agent import AIAgent


CHAIN = [{'provider': 'anthropic', 'model': 'other-family-model'}]


def claimed_policy(tmp_path, monkeypatch, pin):
    from gateway.session_contract import SessionActor as Principal
    from gateway.session_kanban import build_kanban_policy
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_connect import connect

    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setenv('HERMES_KANBAN_HOME', str(tmp_path))
    monkeypatch.delenv('HERMES_KANBAN_DB', raising=False)
    monkeypatch.delenv('HERMES_DELEGATED_CHILD', raising=False)
    monkeypatch.setattr('hermes_cli.profiles.resolve_profile_env', lambda name: str(tmp_path))
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    kb.create_board('owned')
    with closing(connect(board='owned')) as conn:
        tid = kb.create_task(conn, title='Pinned route', assignee='default',
                             workspace_kind='dir', workspace_path=str(workspace), **pin)
        kb.recompute_ready(conn)
        task = kb.claim_task(conn, tid)
    actor = Principal('owner', str(tmp_path), frozenset({'session:create'}), 'transport')
    connection = SimpleNamespace(authority=SimpleNamespace(profile_id=str(tmp_path)), actor=actor, native_owner=True)
    config = {'model': {'provider': 'openai', 'default': 'pinned-model'},
              'fallback_providers': CHAIN, 'platform_toolsets': {'cli': ['terminal']}}
    params = dict(board='owned', task_id=tid, run_id=task.current_run_id, claim_lock=task.claim_lock)
    return build_kanban_policy(connection, params, config)[0]


@pytest.mark.parametrize('pin', [
    {'model_override': 'pinned-model', 'provider_override': 'openai'},
    {'model_override': 'pinned-model'},
    {},
], ids=['provider-model', 'model-only', 'unpinned'])
@pytest.mark.parametrize('managed', [False, True], ids=['in-process', 'managed'])
def test_credential_resolution_never_substitutes_a_pinned_route(tmp_path, monkeypatch, pin, managed):
    from gateway.session_worker_construct import _fallback_chain, route_runtime, worker_route
    from hermes_cli.auth import AuthError

    policy = claimed_policy(tmp_path, monkeypatch, pin)
    requested = []

    def resolve(**kwargs):
        provider = kwargs['requested']
        requested.append(provider)
        if provider == 'openai':
            raise AuthError('HTTP 401 Incorrect API key', provider='openai')
        return {'provider': provider, 'api_key': 'synthetic', 'base_url': 'https://example.invalid/v1'}

    monkeypatch.setattr('hermes_cli.runtime_provider.resolve_runtime_provider', resolve)
    monkeypatch.setattr('hermes_cli.runtime_provider_custom._resolve_named_custom_runtime', lambda **kw: None)
    authority = SimpleNamespace(runner=SimpleNamespace(_refresh_fallback_model=lambda: CHAIN))
    construct = {'api_key': None, 'fallback_model': _fallback_chain(authority, policy)}

    def run():
        if managed:
            return worker_route(policy, construct)
        return route_runtime(policy, policy.config(), policy.model, None)

    if pin:
        with pytest.raises(AuthError, match='kanban card.*openai/pinned-model'):
            run()
        assert requested == ['openai']
    else:
        run()
        assert requested == ['openai', 'anthropic']


@pytest.mark.parametrize('pin', [
    {'model_override': 'pinned-model', 'provider_override': 'openai'},
    {'model_override': 'pinned-model'},
    {},
], ids=['provider-model', 'model-only', 'unpinned'])
def test_owner_mid_run_chain_respects_card_pin(tmp_path, monkeypatch, pin):
    from gateway.session_worker_construct import _fallback_chain

    policy = claimed_policy(tmp_path, monkeypatch, pin)
    refresh = Mock(return_value=CHAIN)
    authority = SimpleNamespace(runner=SimpleNamespace(_refresh_fallback_model=refresh))
    assert _fallback_chain(authority, policy) == (None if pin else CHAIN)
    # The per-turn chain must not mutate the profile's configuration.
    assert policy.config()['fallback_providers'] == CHAIN


@pytest.mark.parametrize('cached', [False, True], ids=['fresh', 'cached'])
@pytest.mark.parametrize('pinned', [True, False], ids=['pinned', 'unpinned'])
def test_in_process_agent_construction_respects_card_pin(tmp_path, monkeypatch, pinned, cached):
    from gateway.session_execution import GatewaySessionAgentMixin

    policy = claimed_policy(tmp_path, monkeypatch, {'model_override': 'pinned-model'} if pinned else {})
    monkeypatch.setattr('gateway.session_policy.policy_for_source', lambda runner, source: policy)
    built = {}
    turn = GatewaySessionAgentMixin.__new__(GatewaySessionAgentMixin)
    runner = SimpleNamespace(_prefill_messages=None, _service_tier=None, _session_db=None,
                             _refresh_fallback_model=lambda: CHAIN,
                             _idle_compact_after_for_source=lambda *args: 0)
    runner.session_authority = SimpleNamespace(runner=runner, profile_id=str(tmp_path))
    turn._runner = runner
    source = SimpleNamespace(chat_id='c', user_id='u', user_id_alt=None, user_name=None, chat_name=None,
                             chat_type='dm', thread_id=None)
    turn._ctx = SimpleNamespace(source=source, user_config={}, enabled_toolsets=[], disabled_toolsets=None,
                                session_id='s', session_key='k', AIAgent=lambda **kw: built.update(kw))
    route = {'model': policy.model, 'runtime': {}}
    if cached:
        agent = SimpleNamespace(_fallback_activated=False)
        runner._agent_config_signature = lambda *a, **kw: 'sig'
        runner._extract_cache_busting_config = lambda cfg: {}
        runner._apply_fallback_chain_to_agent = lambda agent, chain: built.update(fallback_model=chain)
        turn._skip_context_files = lambda key: False
        turn._cached_sid_is_dead = lambda *args: (None, False)
        turn._current_message_count = lambda: 0
        turn._lookup_cached_agent = lambda *args: turn._CachedAgentLookup(agent=agent, reused=True)
        resolved, reused = turn._resolve_turn_agent(route, 'cli', None, 1, None, {})
        assert reused and resolved is agent
    else:
        turn._build_fresh_agent(route, 'cli', None, 1, None, {}, False)
    assert built['fallback_model'] == (None if pinned else CHAIN)


@pytest.mark.parametrize('pinned', [True, False], ids=['pinned', 'unpinned'])
def test_http_401_cannot_record_usage_on_a_borrowed_provider(tmp_path, monkeypatch, pinned):
    """Real conversation loop and SQLite accounting; only HTTP transport is synthetic."""
    import httpx
    from openai import OpenAI
    from persistence_assembly import open_persistence, profile_scope
    from tests.fixtures.storage_holder import raw_holder
    from gateway.session_worker_construct import _fallback_chain

    policy = claimed_policy(tmp_path, monkeypatch, {'model_override': 'pinned-model'} if pinned else {})
    calls = []
    chain = [{'provider': 'openrouter', 'model': 'fallback-model'}]
    authority = SimpleNamespace(runner=SimpleNamespace(_refresh_fallback_model=lambda: chain))

    def respond(request):
        calls.append(request.url.host)
        if request.url.host == 'primary.invalid':
            return httpx.Response(401, json={'error': {'message': 'Incorrect API key', 'type': 'authentication_error'}})
        assert request.url.host == 'fallback.invalid'
        if json.loads(request.content).get('stream'):
            chunk = {'id': 'fixture', 'object': 'chat.completion.chunk', 'created': 0,
                     'model': 'fallback-model', 'choices': [{'index': 0,
                     'delta': {'role': 'assistant', 'content': 'FALLBACK_RAN'}, 'finish_reason': 'stop'}],
                     'usage': {'prompt_tokens': 10, 'completion_tokens': 5, 'total_tokens': 15}}
            return httpx.Response(200, headers={'content-type': 'text/event-stream'},
                                  content=f'data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n')
        return httpx.Response(200, json={
            'id': 'fixture', 'object': 'chat.completion', 'created': 0, 'model': 'fallback-model',
            'choices': [{'index': 0, 'message': {'role': 'assistant', 'content': 'FALLBACK_RAN'}, 'finish_reason': 'stop'}],
            'usage': {'prompt_tokens': 10, 'completion_tokens': 5, 'total_tokens': 15},
        })

    def client(host):
        return OpenAI(api_key='synthetic', base_url=f'https://{host}/v1', max_retries=0,
                      http_client=httpx.Client(transport=httpx.MockTransport(respond)))

    primary, backup = client('primary.invalid'), client('fallback.invalid')
    monkeypatch.setattr('model_tools.get_tool_definitions', lambda *a, **kw: [])
    monkeypatch.setattr('model_tools.check_toolset_requirements', lambda *a, **kw: {})
    monkeypatch.setattr('agent.auxiliary_client.resolve_provider_client', lambda *a, **kw: (backup, 'fallback-model'))
    # Request clients are intentionally rebuilt per attempt; keep every rebuild on
    # the in-memory HTTP transport, not merely the shared agent.client.
    monkeypatch.setattr('agent.agent_runtime_helpers.create_openai_client',
                        lambda agent, kwargs, **kw: client('primary.invalid' if agent.provider == 'openai' else 'fallback.invalid'))
    monkeypatch.setattr('agent.title_generator._auto_title_enabled', lambda: False)
    monkeypatch.setattr('agent.retry_utils.jittered_backoff', lambda *a, **kw: 0.0)
    from gateway import session_kanban
    from dataclasses import asdict
    from hermes_cli.turn_exit import turn_exit_code

    monkeypatch.setattr(session_kanban, '_record_worker_result', lambda *args: None)
    with open_persistence(profile_scope(home=tmp_path)) as db:
        agent = AIAgent(model=policy.model, provider='openai', api_key='synthetic',
                        base_url='https://primary.invalid/v1', api_mode='chat_completions',
                        fallback_model=_fallback_chain(authority, policy), persistence=db,
                        session_id='pin-401', quiet_mode=True, skip_context_files=True, skip_memory=True,
                        max_iterations=2)
        agent.client = primary
        agent._disable_streaming = True
        try:
            frame = {'text': 'Test the route, no tools.', 'policy': asdict(policy)}
            result = session_kanban._run_worker_turns(agent, frame, [])
            db.usage.flush_usage()
            usage = [tuple(row) for row in raw_holder(db)._conn.execute(
                "SELECT model, billing_provider FROM session_model_usage WHERE session_id='pin-401' AND task=''"
            ).fetchall()]
            if pinned:
                assert turn_exit_code(result, kanban_worker=True) != 0
                assert '401' in result['error']
                assert 'kanban card pinned route openai/pinned-model' in result['error']
                assert 'kanban card pinned route openai/pinned-model' in result['final_response']
                assert calls and set(calls) == {'primary.invalid'}
                assert usage == []
            else:
                assert result['final_response'] == 'FALLBACK_RAN'
                assert 'fallback.invalid' in calls
                assert usage == [('fallback-model', 'openrouter')]
        finally:
            agent.close()
            primary.close()
            backup.close()


def test_pin_keeps_same_provider_pool_rotation(tmp_path, monkeypatch):
    from agent.credential_pool import CredentialPool, PooledCredential
    from gateway.session_worker_construct import _fallback_chain, route_runtime

    policy = claimed_policy(tmp_path, monkeypatch,
                            {'model_override': 'pinned-model', 'provider_override': 'openai-api'})
    entries = [PooledCredential(provider='openai-api', id=f'entry-{i}', label=f'entry-{i}',
                                auth_type='api_key', priority=i, source='manual',
                                access_token=f'synthetic-key-{i}', base_url='https://api.openai.com/v1')
               for i in range(2)]
    pool = CredentialPool('openai-api', entries)
    monkeypatch.setattr('hermes_cli.runtime_provider.load_pool', lambda provider: pool)
    runtime, fallback = route_runtime(policy, policy.config(), policy.model, None)
    assert runtime['provider'] == 'openai-api' and fallback is None
    assert runtime['credential_pool'] is pool
    first = pool.current()
    second = pool.mark_exhausted_and_rotate(status_code=401, credential_id=first.id,
                                            error_context={'message': 'Incorrect API key'})
    assert second is not None and second.id != first.id
    assert second.provider == first.provider == 'openai-api'
    authority = SimpleNamespace(runner=SimpleNamespace(_refresh_fallback_model=lambda: CHAIN))
    assert _fallback_chain(authority, policy) is None
