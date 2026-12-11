"""Test-only wheel availability gate; platform/interpreter tags are data."""
from __future__ import annotations

from pathlib import Path
import tomllib
from urllib.parse import unquote, urlsplit

from packaging.tags import sys_tags
from packaging.utils import parse_wheel_filename


def dependency_build_skip_reason(lock_path, supported_tags=None, *, force=False):
    """Return a reason only when the locked cryptography would need a build.

    Missing/ambiguous package data and invalid wheels fail rather than silently
    dropping integration coverage. No downloads, hostname rules or host spoofing.
    """
    if force:
        return None
    lock = tomllib.loads(Path(lock_path).read_text(encoding="utf-8-sig"))
    packages = [p for p in lock["package"] if p["name"] == "cryptography"]
    if len(packages) != 1:
        raise ValueError("expected one locked cryptography package for the build gate")
    tags = set(sys_tags() if supported_tags is None else supported_tags)
    for wheel in packages[0].get("wheels", []):
        filename = unquote(urlsplit(wheel["url"]).path.rsplit("/", 1)[-1])
        if parse_wheel_filename(filename)[3] & tags:
            return None
    return (f"locked cryptography {packages[0]['version']} has no compatible wheel; "
            "full PM build skipped (HERMES_RUN_E2E=1 forces it)")
