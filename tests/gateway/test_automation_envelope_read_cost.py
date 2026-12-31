"""Route-owned wakes need the newest envelope, not every admission in a large history."""
import pytest

from tests.gateway.test_wake_during_restart_drain_authority import authority_route, start_human_turn


@pytest.mark.asyncio
async def test_route_owned_envelope_does_not_materialize_the_admission_history(monkeypatch):
    from gateway.session_automation import committed_route_envelope

    runner, adapter, authority, source = await authority_route(monkeypatch, [])
    await start_human_turn(runner, adapter, authority, source, None)
    key = runner._session_key_for_source(source)
    entry = runner.session_store.lookup_by_session_key(key)
    expected = committed_route_envelope(authority, entry)
    assert expected is not None

    def full_history(**kwargs):
        raise AssertionError('route-owned wake materialized the full admission history')

    monkeypatch.setattr(authority.persistence.admissions, 'list', full_history)
    assert committed_route_envelope(authority, entry) == expected
