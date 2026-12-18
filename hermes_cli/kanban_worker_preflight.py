"""A claimed card's model, resolved once for the dispatcher's pre-spawn refusal and the owner's launch
policy, and the refusal itself. Imports no gateway runner: the dispatcher reads config only."""
import logging

logger = logging.getLogger(__name__)


def task_model(task, config) -> tuple[str, bool]:
    """``(model, unresolved)`` the card runs: its ``--model`` (a card's ``--provider`` never comes
    without one); else the profile's own (``model.default``, the claimed welcome trial), the named
    endpoint's model, then the provider's catalog default. ``auto`` and a self-hosted (loopback, LAN)
    server stay ``''`` for the turn to resolve, as the gateway does, before any catalog default, and a
    fallback chain answers an empty primary: nothing here probes a credential or a server."""
    from gateway.session_route_identity import profile_route_identity
    from hermes_cli.anon_auth import trial_model
    from hermes_cli.fallback_config import get_fallback_chain
    from hermes_cli.models import get_default_model_for_provider
    from hermes_cli.runtime_provider_custom import _get_named_custom_provider

    if task.model_override:
        return task.model_override, False
    block = config.get('model')
    if isinstance(block, str) and block.strip():
        return block.strip(), False
    held = dict(block) if isinstance(block, dict) else {}
    model = held.get('default') or held.get('model')
    model = (model.strip() if isinstance(model, str) else '') or trial_model()
    if model:
        return model, False
    identity = profile_route_identity(dict(config, model=held))
    entry = (_get_named_custom_provider(str(held.get('provider') or ''), config=config, resolve_credentials=False)
             if identity.startswith('custom:') else None) or {}
    if not entry and identity not in ('auto', 'custom', 'openrouter'):
        identity = _turn_provider(held, identity)
    if str(entry.get('model') or '').strip():
        return str(entry['model']).strip(), False
    if identity == 'auto':
        return '', False
    base_url = _route_base_url(identity, held, entry)
    if base_url and _self_hosted(base_url):
        return '', False
    model = '' if entry else get_default_model_for_provider(identity)
    return model, not model and not get_fallback_chain(config)


def _turn_provider(held, identity) -> str:
    """The built-in provider the turn's own resolver (``auth.resolve_provider``) runs the held name as, where the
    catalog's aliases may differ: ``qwen`` is Alibaba there but Qwen OAuth for the turn, whose catalog is empty."""
    from hermes_cli.auth import AuthError, resolve_provider
    try:
        return resolve_provider(str(held.get('provider') or ''))
    except AuthError:
        return identity


# Overrides the runtime reads in a provider's own resolver rather than through its registry ``base_url_env_var``.
_RUNTIME_BASE_URL_ENV = {'openai-codex': 'HERMES_CODEX_BASE_URL', 'nous': 'NOUS_INFERENCE_BASE_URL',
                         'qwen-oauth': 'HERMES_QWEN_BASE_URL'}


def _route_base_url(identity, held, entry) -> str:
    from agent.secret_scope import get_secret_str
    from hermes_cli.local_runtime.endpoint import LLAMACPP_ALIASES

    # A named entry owns its own URL; the bare custom and OpenRouter runtime also honor scoped .env.
    base_url = str(entry.get('base_url') or held.get('base_url') or '').strip()
    if entry:
        return base_url
    if identity not in ('custom', 'openrouter'):
        return _builtin_base_url(identity, base_url, get_secret_str)
    if str(held.get('provider') or '').strip().lower() in LLAMACPP_ALIASES:
        return 'http://127.0.0.1'  # the managed llama.cpp server, whatever model.base_url says (_resolve_llamacpp_runtime)
    return (get_secret_str('CUSTOM_BASE_URL').strip() or base_url
            or get_secret_str('OPENROUTER_BASE_URL').strip())


def _builtin_base_url(identity, base_url, get_secret_str) -> str:
    """Where a built-in provider's turn may go. Its scoped ``*_BASE_URL``, ``model.base_url`` and registry default win
    in a different order on each runtime branch (pool row, alias, Anthropic, Foundry), so a self-hosted one of them
    decides; otherwise the first one set, which is public like the rest."""
    from hermes_cli.auth import PROVIDER_REGISTRY
    from hermes_cli.runtime_provider_custom import _DIRECT_API_BASE_URLS
    pconfig = PROVIDER_REGISTRY.get(identity)
    env_var = (getattr(pconfig, 'base_url_env_var', '') or _RUNTIME_BASE_URL_ENV.get(identity)
               or ('OPENAI_BASE_URL' if identity in _DIRECT_API_BASE_URLS else ''))
    urls = [url for url in ((get_secret_str(env_var).strip() if env_var else ''), base_url,
                            str(getattr(pconfig, 'inference_base_url', '') or '')) if url]
    return next((url for url in urls if _self_hosted(url)), urls[0] if urls else '')


def _self_hosted(base_url) -> bool:
    """A loopback, private-network or tailnet (``*.ts.net``) server, or a private-use name: ``*.home.arpa`` plus every
    name model validation already treats as a user's own endpoint (``*.localhost``, ``*.local``, ``*.lan``,
    ``*.internal``, ``*.home``, ``*.localdomain``, single-label). Such a server may pick its own model."""
    import ipaddress

    from agent.model_metadata import is_local_endpoint  # loads the provider registry: only a model-less URL pays
    from hermes_cli.models_validate import _non_public_host
    from utils import base_url_hostname
    host = base_url_hostname(base_url)
    try:
        ipaddress.ip_address(host)
    except ValueError:  # a name: model validation's private-use rules, plus the tailnet and home.arpa suffixes
        return _non_public_host(host) or host.endswith(('.ts.net', '.home.arpa')) or is_local_endpoint(base_url)
    return is_local_endpoint(base_url)  # an IP literal by its scope: a global IPv6 has no dot but is public


class ProfileConfigUnavailable(RuntimeError):
    """The assignee's config backend could not serve it: an infrastructure spawn failure, never "no model"."""


class WorkerPreflightRefusal(RuntimeError):
    """The assigned profile cannot serve the card's explicit provider."""


def worker_profile_for_spawn(task):
    from hermes_cli.profiles import normalize_profile_name, resolve_profile_env
    profile = normalize_profile_name(task.assignee)
    try:
        home = resolve_profile_env(profile)
    except FileNotFoundError:
        # Unpinned fixtures retain the client-side profile resolution path.
        home = None
    return profile, home


def block_preflight_refusal(conn, task, error, result):
    """Classify a refused spawn without spending the card's crash retry budget."""
    if not isinstance(error, WorkerPreflightRefusal):
        return False
    from hermes_cli import kanban_db as kb
    if kb.block_task(conn, task.id, kind='capability', reason=str(error), expected_run_id=task.current_run_id):
        result.auto_blocked.append(task.id)
    return True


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
    """Existence only: opaque pool/singleton containers or scoped env names, never a key value.

    Explicit aws_sdk routes delegate to the SDK chain, as runtime does (roles/SSO need not have
    an env key or a local credential file). Do not probe that chain: it may fetch credentials.
    """
    from agent.secret_scope import current_secret_scope
    from hermes_cli.auth import AuthError, PROVIDER_REGISTRY, read_credential_pool, resolve_provider

    if _configured_route(config, provider):
        return True
    if provider == 'auto':
        return False  # auto-detection resolves credentials, not a concrete provider pin
    try:
        canonical = 'openai-api' if provider == 'openai' else resolve_provider(provider)
    except AuthError:
        return False
    if read_credential_pool(provider) or (canonical != provider and read_credential_pool(canonical)):
        return True
    registered = PROVIDER_REGISTRY.get(canonical)
    if registered and registered.auth_type == 'aws_sdk':
        return True
    if _singleton_present(canonical):
        return True
    key_names = registered.api_key_env_vars if registered else ()
    if canonical == 'openrouter':
        key_names = ('OPENROUTER_API_KEY',)
    scope = current_secret_scope()
    return scope is not None and any(name in scope for name in key_names)


def _singleton_present(provider):
    """Match runtime's singleton seeding without loading/seeding a pool or looking up a token."""
    from hermes_cli.auth import get_provider_auth_state
    if provider not in ('openai-codex', 'xai-oauth', 'nous', 'minimax-oauth'):
        return False
    state = get_provider_auth_state(provider)
    if not isinstance(state, dict):
        return False
    if provider in ('openai-codex', 'xai-oauth'):
        tokens = state.get('tokens')  # structural container only
        return isinstance(tokens, dict) and 'access_token' in tokens
    return 'access_token' in state or (provider == 'nous' and 'agent_key' in state)


def refuse_unresolved_model(task, workspace: str, board: str | None) -> None:
    """Raise (the caller records ``spawn_failed``) when the owner would refuse the card for a missing
    model, or its explicit provider has no route. Provider checks inspect existence only, never
    resolve credentials. A config backend outage (``ConfigBackendUnavailable``,
    a ``SystemExit`` the dispatcher would not catch) raises ``ProfileConfigUnavailable`` instead."""
    from pathlib import Path
    from hermes_cli import kanban_db_dispatch as dispatch
    from hermes_cli.config_backend import ConfigBackendUnavailable
    from hermes_cli.config_effective import load_user_config_effective
    from hermes_cli.kanban_worker_log import open_task_worker_log
    from hermes_cli.profiles import normalize_profile_name, resolve_profile_env

    profile = normalize_profile_name(task.assignee)
    try:
        home = resolve_profile_env(profile)
    except FileNotFoundError:
        if task.provider_override:
            raise WorkerPreflightRefusal(
                f"provider_override {task.provider_override!r} has no credential/route in profile {task.assignee!r}")
        return  # no profile dir: the worker client resolves it (and refuses) itself
    missing_provider = False
    try:
        with dispatch._worker_profile_scope(home):  # the spawn binds it too: an outage defers even a pinned card
            if task.provider_override:
                config = load_user_config_effective(Path(home) / 'config.yaml', fail_closed=True)
                missing_provider = not _provider_present(task.provider_override, config)
            if task.model_override:  # no model lookup; provider pins still need the presence check above
                unresolved = False
            else:
                _, unresolved = task_model(task, load_user_config_effective(Path(home) / 'config.yaml', fail_closed=True))
    except ConfigBackendUnavailable as exc:
        raise ProfileConfigUnavailable(f"config backend unavailable for profile {profile}: {exc}") from exc
    except Exception:  # health: allow BLE001 -- unreadable config included: the owner decides; logged
        logger.debug("kanban model preflight for %s skipped", task.id, exc_info=True)
        return
    if missing_provider:
        raise WorkerPreflightRefusal(
            f"provider_override {task.provider_override!r} has no credential/route in profile {task.assignee!r}")
    if not unresolved:
        return
    # A refusal spends the retry budget; once it blocks the card, set-model alone does not re-run it.
    unblock = f"hermes kanban{f' --board {board}' if board else ''} unblock {task.id}"  # from any current board
    message = f"{missing_model_detail(profile, home)}; then `{unblock}` if it was blocked"
    with open_task_worker_log(task, board) as log:
        log.write(f"Kanban worker refused: {message}\n".encode())
    raise RuntimeError(message)


def missing_model_detail(profile, home):
    """The refusal text: the card's own remedy first (the owner clips ``detail`` at 160 characters),
    then the profile's, with the assignee's root spelled out rather than in one shell's syntax."""
    from hermes_cli.profiles import profile_root_for_env_home
    from pathlib import Path
    root = profile_root_for_env_home(str(home), Path(home))
    return (f"No model configured for profile {profile}; pin one on this card with `hermes kanban set-model`, "
            f"or run `hermes -p {profile} model` with HERMES_HOME={root}")
