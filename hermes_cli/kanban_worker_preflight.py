"""Read-only capability checks before a Kanban worker process is created.

This is an existence check, not authentication: do not resolve a provider, refresh
OAuth, load/rotate a credential pool, or inspect any credential's secret fields.
"""
from pathlib import Path


class WorkerPreflightRefusal(RuntimeError):
    """The assigned profile cannot serve the card's explicit provider."""


def block_preflight_refusal(conn, task, error, result):
    """Classify a refused spawn without spending the card's crash retry budget."""
    if not isinstance(error, WorkerPreflightRefusal):
        return False
    from hermes_cli import kanban_db as kb
    if kb.block_task(conn, task.id, kind='capability', reason=str(error), expected_run_id=task.current_run_id):
        result.auto_blocked.append(task.id)
    return True


def worker_profile_for_spawn(task):
    from hermes_cli.profiles import normalize_profile_name, resolve_profile_env

    profile = normalize_profile_name(task.assignee)
    try:
        home = resolve_profile_env(profile)
    except FileNotFoundError:
        # Unpinned isolated fixtures retain the launcher's existing resolution path.
        home = None
    refuse_unresolved_model(task, home)
    return profile, home


def _configured_route(config, provider):
    from hermes_cli.config import is_provider_enabled
    from hermes_cli.providers import custom_provider_aliases

    providers = config.get('providers')
    if isinstance(providers, dict):
        for name, entry in providers.items():
            if (isinstance(entry, dict) and is_provider_enabled(entry)
                    and provider in custom_provider_aliases(str(entry.get('name') or name), str(name))
                    and (entry.get('base_url') or entry.get('api') or entry.get('url'))):
                return True
    legacy = config.get('custom_providers')
    for entry in legacy if isinstance(legacy, list) else ():
        if (isinstance(entry, dict) and is_provider_enabled(entry)
                and provider in custom_provider_aliases(str(entry.get('name') or ''))
                and (entry.get('base_url') or entry.get('api') or entry.get('url'))):
            return True
    model = config.get('model')
    return (provider == 'custom' and isinstance(model, dict)
            and model.get('provider') == 'custom' and bool(model.get('base_url')))


def _provider_present(provider, config):
    from agent.secret_scope import current_secret_scope
    from hermes_cli.auth import AuthError, PROVIDER_REGISTRY, read_credential_pool, resolve_provider

    if _configured_route(config, provider):
        return True
    if provider == 'auto':
        return False  # auto-detection resolves credentials, not a concrete provider pin
    try:
        # Historical Kanban cards spell the API-key provider 'openai'; current
        # registry metadata names it 'openai-api'. This does not rewrite the pin.
        canonical = 'openai-api' if provider == 'openai' else resolve_provider(provider)
    except AuthError:
        return False
    # Pool metadata only: no entry is selected and no token/key field is accessed.
    if read_credential_pool(provider) or (canonical != provider and read_credential_pool(canonical)):
        return True
    registered = PROVIDER_REGISTRY.get(canonical)
    key_names = registered.api_key_env_vars if registered else ()
    if canonical == 'openrouter':  # runtime identity intentionally outside PROVIDER_REGISTRY
        key_names = ('OPENROUTER_API_KEY',)
    scope = current_secret_scope()
    return scope is not None and any(name in scope for name in key_names)


def refuse_unresolved_model(task, profile_home):
    """Refuse an unresolvable explicit provider, never the unpinned profile default.

    Bind the assignee's home AND secret scope: a key in the dispatcher's environment
    must not qualify a different profile. Only presence is inspected, never its value.
    """
    provider = task.provider_override
    if not provider:
        return
    from hermes_cli.config_effective import load_user_config_effective
    from hermes_cli.kanban_db_dispatch import _worker_profile_scope

    if profile_home:
        with _worker_profile_scope(profile_home):
            config = load_user_config_effective(Path(profile_home) / 'config.yaml')
            if _provider_present(provider, config):
                return
    raise WorkerPreflightRefusal(
        f"provider_override {provider!r} has no credential/route in profile {task.assignee!r}")
