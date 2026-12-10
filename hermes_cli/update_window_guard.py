"""Opt-in root maintenance admission for the single ``hermes update`` entry."""
from __future__ import annotations

from argparse import Namespace
from contextlib import closing, contextmanager, redirect_stdout
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from io import StringIO
from pathlib import Path
import re
import sqlite3
import subprocess
from time import monotonic, sleep
from typing import NoReturn
from zoneinfo import ZoneInfo

from ruamel.yaml.error import YAMLError

from hermes_cli.config_backend import ConfigBackendUnavailable


@dataclass(frozen=True)
class MaintenanceWindow:
    tz: ZoneInfo
    allow: tuple[tuple[time, time], ...]
    deny: tuple[tuple[time, time], ...]
    drain_ceiling_s: float
    update_budget_s: float

    @classmethod
    def parse(cls, raw: dict) -> MaintenanceWindow:
        if not isinstance(raw, dict):
            raise ValueError("maintenance_window must be a mapping")
        def ranges(key, default):
            values = raw.get(key, default)
            if not isinstance(values, list):
                raise ValueError(f"{key} must be a list of HH:MM-HH:MM ranges")
            result = []
            for value in values:
                if not isinstance(value, str) or not re.fullmatch(r"\d{2}:\d{2}-\d{2}:\d{2}", value):
                    raise ValueError(f"invalid {key} range")
                start, end = (time.fromisoformat(part) for part in value.split("-"))
                if start == end:
                    raise ValueError("empty maintenance range")
                result.append((start, end))
            return tuple(result)
        def seconds(key, default):
            value = raw.get(key, default)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value < float("inf"):
                raise ValueError(f"invalid {key}")
            return float(value)
        return cls(ZoneInfo(raw.get("tz", "America/Chicago")),
                   ranges("allow", ["20:30-04:45"]), ranges("deny", ["05:15-06:15"]),
                   seconds("drain_ceiling_s", 2400), seconds("update_budget_s", 1200))


def _containing_ends(ranges, now, tz):
    local = now.astimezone(tz)
    for start, end in ranges:
        for day in (local.date() - timedelta(days=1), local.date()):
            left = datetime.combine(day, start, tzinfo=tz)
            right = datetime.combine(day + timedelta(days=end <= start), end, tzinfo=tz)
            if left.timestamp() <= now.timestamp() < right.timestamp():
                yield right.timestamp()


def window_refusal(updates: dict, *, now: datetime | None = None) -> str | None:
    """A missing/null window is disabled; an empty mapping enables the documented defaults."""
    raw = updates.get("maintenance_window")
    if raw is None:
        return None
    window = MaintenanceWindow.parse(raw)
    now = now or datetime.now(UTC)
    if now.tzinfo is None:
        raise ValueError("maintenance clock must be timezone-aware")
    if any(_containing_ends(window.deny, now, window.tz)):
        return "inside a denied maintenance range"
    ends = list(_containing_ends(window.allow, now, window.tz))
    if not ends:
        return "outside the maintenance allow ranges"
    if now.timestamp() + window.drain_ceiling_s + window.update_budget_s > max(ends):
        return "insufficient maintenance time for drain and update budget"
    return None


def _defer(reason: str, detail: str, override: str | None = None) -> NoReturn:
    from hermes_cli import update_receipt

    message = f"Update deferred ({reason}): {' '.join(detail.split())}"
    update_receipt.begin_update_receipt()
    # The existing Desktop handoff may already own a marker. Read-only
    # attribution must happen here too: admission refuses before the normal
    # locked update opens its receipt.
    from hermes_cli.update_cmd import _record_update_initiator
    _record_update_initiator()
    update_receipt.record_fact("deferred_reason", reason)
    update_receipt.record_fact("exit_code", 75)
    if override is not None:
        update_receipt.record_fact("window_override", override)
    update_receipt.finalize_update_receipt("deferred", stop_reason=message)
    print(message)
    raise SystemExit(75)


def _root_updates() -> dict:
    from agent.runtime_scope import bind_profile_scope
    from hermes_cli.config_effective import load_user_config_effective
    from hermes_constants import get_default_hermes_root

    root = get_default_hermes_root()
    with bind_profile_scope(root, hydrate_secrets=False):
        config = load_user_config_effective(root / "config.yaml", fail_closed=True)
    updates = config.get("updates", {})
    if not isinstance(updates, dict):
        raise ValueError("updates must be a mapping")
    return updates


def _pin_token(marker: Path) -> str | None:
    try:
        marker.lstat()
    except FileNotFoundError:
        return None
    tokens = marker.read_text(encoding="utf-8").split()
    if not tokens:
        raise ValueError("pin marker is empty")
    return tokens[0]


def pin_refusal(marker: Path, target_sha: str) -> str | None:
    """Only an absent marker skips the rule; tokens are compared without normalization."""
    try:
        token = _pin_token(marker)
    except (OSError, ValueError) as exc:
        return f"pin marker unreadable: {exc}"
    return "requested target does not match the runtime pin" if token is not None and token != target_sha else None


def requested_target_sha(args, project_root: Path) -> str:
    """Use the existing read-only channel selector; never fetch to discover a pin target.

    Mutable branch delivery cannot be certified before a writing fetch without changing
    the updater's branch/fork semantics. Refuse it rather than guessing from cached refs.
    The immutable selection is reused by apply, so a moving release feed is not re-read.
    """
    from hermes_cli import update_cmd_check
    from hermes_cli.update_owning_install import owning_install_root
    from hermes_constants import get_hermes_home

    if owning_install_root(project_root) is not None:
        raise ValueError("cannot resolve a pin before owning-install reexec")
    branch = (getattr(args, "branch", None) or "main").strip() or "main"
    request = {"home": str(get_hermes_home())}
    def stop():
        raise ValueError("requested target is unresolved; an immutable source target is required")
    with redirect_stdout(StringIO()):
        selection = update_cmd_check.select_apply_target(args, branch, request, git_cmd=["git"], stop=stop)
    sha = selection[1]
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError("cannot certify mutable branch before fetch; an immutable source target is required")
    args._maintenance_target = (selection, request)
    return sha


def count_running() -> int:
    """Read the dispatcher's live-board set, pin-first and deduplicated, without migrations."""
    from agent.runtime_scope import bind_profile_scope
    from hermes_cli import kanban_db as kb
    from hermes_constants import get_default_hermes_root

    total = 0
    with bind_profile_scope(get_default_hermes_root(), hydrate_secrets=False), kb.pin_first_board_resolution():
        paths = {kb.kanban_db_path(board["slug"]).resolve()
                 for board in kb.list_boards(include_archived=False)}
    for path in paths:
        try:
            path.stat()
        except FileNotFoundError:
            continue
        # mode=ro refuses an absent DB and never runs connect()/schema repair/migrations.
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as conn:
            total += conn.execute("SELECT count(*) FROM tasks WHERE status = 'running'").fetchone()[0]
    return total


@contextmanager
def _paused_dispatch(override):
    from agent.runtime_scope import bind_profile_scope
    from hermes_cli.subcommands.pause import cmd_pause, cmd_resume
    from hermes_constants import get_default_hermes_root

    root = get_default_hermes_root()
    sentinel = root / "ESTOP"
    try:
        sentinel.lstat()
    except FileNotFoundError:
        already_paused = False
    else:
        already_paused = True
    if already_paused:
        # A pause predating this update is the operator's, not ours to clear or overwrite.
        yield
        return
    ours = None
    try:
        try:
            with bind_profile_scope(root, hydrate_secrets=False), redirect_stdout(StringIO()):
                cmd_pause(Namespace(reason="update window drain"))
            ours = sentinel.read_bytes()  # engage() is best-effort: prove it actually paused.
        except OSError as exc:
            _defer("drain_ceiling", f"cannot pause dispatch: {exc}", override)
        yield
    finally:
        with bind_profile_scope(root, hydrate_secrets=False), redirect_stdout(StringIO()):
            try:
                current = sentinel.read_bytes()
            except FileNotFoundError:
                current = None
            # Do not lift a later, separately engaged operator pause.
            if ours is None or current is None or current == ours:
                cmd_resume(Namespace())


def _drain(ceiling: float, override: str | None):
    deadline = monotonic() + ceiling
    while count_running():
        remaining = deadline - monotonic()
        if remaining <= 0:
            _defer("drain_ceiling", "kanban workers are still running", override)
        sleep(min(30, remaining))


@contextmanager
def update_guard(args, project_root: Path):
    """Admission is outside the updater's marker, reexec and exception boundaries."""
    if any(getattr(args, name, False) for name in (
            "check", "plan", "install_id", "list_venv_holders", "set_channel")):
        yield
        return
    override = getattr(args, "window_override", None)
    try:
        updates = _root_updates()
        refusal = window_refusal(updates)
    except (OSError, ValueError, TypeError, KeyError, YAMLError, ConfigBackendUnavailable) as exc:
        _defer("window", f"maintenance configuration unreadable: {exc}", override)
    if updates.get("maintenance_window") is None:
        yield
        return
    if refusal and override is None:
        _defer("window", refusal, override)
    marker_value = updates.get("pin_marker")
    if marker_value is not None:
        try:
            marker = Path(marker_value).expanduser()
            token = _pin_token(marker)
            if token is not None:
                target = requested_target_sha(args, project_root)
                refusal = pin_refusal(marker, target)
                if token != target or refusal:
                    _defer("pin", refusal or "requested target does not match the runtime pin", override)
        except (OSError, ValueError, TypeError, subprocess.SubprocessError) as exc:
            _defer("pin", str(exc), override)
    with _paused_dispatch(override):
        try:
            _drain(MaintenanceWindow.parse(updates["maintenance_window"]).drain_ceiling_s, override)
        except (OSError, sqlite3.Error) as exc:
            _defer("drain_ceiling", f"cannot read kanban drain state: {exc}", override)
        yield
