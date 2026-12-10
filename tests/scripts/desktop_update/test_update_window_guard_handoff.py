"""S6: native POSIX handoff against a fixture installation, not a real app.

BASH_ENV intercepts only absolute macOS UI calls; the unchanged repo posix.sh
performs its real marker, updater invocation, bundle-swap and result protocol.
"""
from pathlib import Path
import json
import os
import subprocess
import sys

import pytest

REPO = Path(__file__).resolve().parents[3]


@pytest.mark.platforms("macos")
@pytest.mark.parametrize("refuse", [True, False], ids=["guard-deferred", "swap-positive-control"])
def test_posix_keeps_old_bundle_on_guard_deferral(tmp_path, monkeypatch, refuse):
    home = tmp_path / ".hermes"
    home.mkdir()
    (home / "config.yaml").write_text('updates:\n  maintenance_window:\n    allow: []\n')
    install = tmp_path / "source"
    from hermes_cli import _startup_fast
    monkeypatch.setattr(_startup_fast, "project_root_str", lambda: str(install))
    (install / "pm").mkdir(parents=True)
    bindir = install / ".hermes/bin"
    bindir.mkdir(parents=True)
    hermes = bindir / "hermes"
    hermes.write_text(
        f"#!{sys.executable}\n"
        "import os, sys\nfrom pathlib import Path\nfrom types import SimpleNamespace\n"
        "if '--help' in sys.argv:\n    print('--keep-stash'); sys.exit(0)\n"
        "if os.environ['FIXTURE_REFUSE'] == '0':\n    print('fixture update success'); sys.exit(0)\n"
        f"sys.path.insert(0, {str(REPO)!r})\n"
        "from hermes_cli.update_window_guard import update_guard\n"
        "with update_guard(SimpleNamespace(gateway=True), Path.cwd()):\n"
        "    raise AssertionError('guard admitted forbidden update')\n")
    hermes.chmod(0o755)
    old = tmp_path / "Applications/Hermes.app"
    rebuilt = install / "apps/desktop/release/mac/Hermes.app"
    for path, version in [(old, "old"), (rebuilt, "new")]:
        path.mkdir(parents=True)
        (path / "version").write_text(version)
    opens = tmp_path / "open-targets"
    shell_env = tmp_path / "ui-stubs.sh"
    shell_env.write_text(
        'function /usr/bin/open() { printf "%s\\n" "$@" >> "$FIXTURE_OPEN_LOG"; }\n'
        'function /usr/bin/osascript() { return 0; }\n'
        'function /usr/bin/xattr() { return 0; }\n')
    env = {**os.environ, "HOME": str(tmp_path), "HERMES_HOME": str(home),
           "TMPDIR": str(tmp_path), "BASH_ENV": str(shell_env),
           "FIXTURE_OPEN_LOG": str(opens), "FIXTURE_REFUSE": "1" if refuse else "0",
           "HERMES_UPDATE_SHIM_GRACE_SECONDS": "0", "PYTHONDONTWRITEBYTECODE": "1"}
    run = subprocess.run(
        ["/bin/bash", str(REPO / "scripts/desktop-update/posix.sh"), "--daemonized",
         "--install-root", str(install), "--desktop-pid", "0", "--no-ui",
         "--relaunch-target", str(old)],
        env=env, capture_output=True, text=True, timeout=60, check=False)
    result = json.loads((home / ".hermes-update-result.json").read_text())
    log = (home / "logs/desktop-update-handoff.log").read_text()
    assert run.returncode == (75 if refuse else 0), run.stdout + run.stderr
    assert result["ok"] is (not refuse)
    assert result["exit_code"] == (75 if refuse else 0)
    assert ("Update deferred (window):" in result["message"]) is refuse
    assert ("swapped app bundle" in log) is (not refuse)
    assert (old / "version").read_text() == ("old" if refuse else "new")
    assert opens.read_text().splitlines() == [str(old)]
    assert not old.with_suffix(".app.new").exists()
    assert not old.with_suffix(".app.old").exists()
    if refuse:
        receipt = json.loads((home / "logs/update_receipts/latest-update.json").read_text())
        assert receipt["outcome"] == "deferred" and receipt["deferred_reason"] == "window"
    print(json.dumps({"fixture_refused": refuse, "result": result,
                      "opened": opens.read_text().splitlines(), "bundle": (old / "version").read_text()}))
