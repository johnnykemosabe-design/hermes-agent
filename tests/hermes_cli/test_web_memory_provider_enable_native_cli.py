"""Native-root CLI enable-command tests for parked memory providers.

Default cases run the real CLI with a dependency-free PM publication fixture.
The full PM path also runs by default where uv.lock supplies a cryptography
wheel for the running interpreter/platform. Only wheel-less hosts skip it;
HERMES_RUN_E2E=1 forces that path (never use this override on the Intel iMac):
HERMES_RUN_E2E=1 scripts/run_tests.sh \\
    tests/hermes_cli/test_web_memory_provider_enable_native_cli.py
"""
import os

import pytest

from tests.hermes_cli.test_web_memory_provider_storage import (
    _NATIVE,
    _NATIVE_WORK,
    run_enable_command_case,
)


_CASES = [
    (_NATIVE, _NATIVE_WORK, _NATIVE_WORK, None),  # a named launch inspecting default
    (_NATIVE, _NATIVE, None, "work"),  # default home under a sticky secondary
    (_NATIVE_WORK, _NATIVE, None, None),
]


@pytest.mark.parametrize(("inspected", "launch", "shell", "sticky"), _CASES)
def test_native_enable_command_from_another_shell_enables_only_inspected_home(
    tmp_path, monkeypatch, inspected, launch, shell, sticky,
):
    run_enable_command_case(tmp_path, monkeypatch, inspected, launch, shell, sticky,
                            cli_module="tests.fixtures.enable_cli_no_build")
    assert not list(tmp_path.rglob("publication.json")), "enable must finish its publication"
    assert not (tmp_path / ".cargo").exists(), "enable-command coverage must not compile dependencies"
    for directory in ("cache/uv", "tools"):
        assert not (tmp_path / _NATIVE / directory).exists(), directory


def test_fast_enable_fixture_refuses_dependency_work(tmp_path, monkeypatch):
    from pm.plugin_inputs import Selection
    from tests.fixtures.enable_cli_no_build import publish_dependency_free_selection

    home = tmp_path / _NATIVE
    plugin = home / "plugins" / "needs-build"
    plugin.mkdir(parents=True)
    (home / "config.yaml").write_text("plugins:\n  disabled: [needs-build]\n", encoding="utf-8")
    (plugin / "plugin.yaml").write_text("name: needs-build\n", encoding="utf-8")
    (plugin / "pyproject.toml").write_text(
        '[project]\nname = "needs-build"\nversion = "1.0.0"\n'
        'dependencies = ["enable-fixture-missing-dependency==1.0"]\n', encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_HOME", str(home))
    before = (home / "config.yaml").read_bytes()
    with pytest.raises(AssertionError, match="cannot build dependency-bearing plugins"):
        publish_dependency_free_selection(explicit=True, plugins=Selection({
            "home": str(home), "enabled": ["needs-build"], "disabled": [],
        }))
    assert (home / "config.yaml").read_bytes() == before


@pytest.mark.parametrize("failure", [None, RuntimeError, KeyboardInterrupt])
def test_fast_enable_fixture_finishes_or_recovers_publication(tmp_path, monkeypatch, failure):
    from pathlib import Path
    import hermes_yaml as yaml
    from pm.plugin_inputs import Selection
    from tests.fixtures import enable_cli_no_build as fixture

    home = tmp_path / _NATIVE
    plugin = home / "plugins" / "ownprov"
    plugin.mkdir(parents=True)
    (plugin / "plugin.yaml").write_text("name: ownprov\n", encoding="utf-8")
    config = home / "config.yaml"
    config.write_text("plugins:\n  disabled: [ownprov]\n", encoding="utf-8")
    before = config.read_bytes()
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    selection = Selection({"home": str(home), "enabled": ["ownprov"], "disabled": []})
    root = Path(__file__).resolve().parents[2]
    if failure:
        def interrupted(_root):
            raise failure("interrupted before commit")
        monkeypatch.setattr(fixture, "finish_publication", interrupted)
        with pytest.raises(failure, match="interrupted before commit"):
            fixture.publish_dependency_free_selection(explicit=True, plugins=selection)
        assert config.read_bytes() == before
    else:
        fixture.publish_dependency_free_selection(explicit=True, plugins=selection)
        committed = config.read_bytes()
        fixture.recover_publication(root)
        assert config.read_bytes() == committed
        assert "ownprov" not in (yaml.safe_load(committed)["plugins"].get("disabled") or ())
    assert not list(tmp_path.rglob("publication.json"))


@pytest.mark.parametrize(("wheel_tag", "force", "should_skip"), [
    ("cp311-abi3-macosx_11_0_arm64", False, False),
    ("cp311-abi3-macosx_11_0_x86_64", False, True),
    ("cp311-abi3-macosx_11_0_x86_64", True, False),
    ("cp314-cp314t-macosx_11_0_arm64", False, True),
])
def test_dependency_build_gate_uses_lock_tags(tmp_path, wheel_tag, force, should_skip):
    from packaging.tags import Tag
    from tests.fixtures.locked_wheels import dependency_build_skip_reason

    lock = tmp_path / "uv.lock"
    lock.write_text(
        '[[package]]\nname = "cryptography"\nversion = "1.0"\n'
        f'wheels = [{{url = "https://example.invalid/cryptography-1.0-{wheel_tag}.whl"}}]\n',
        encoding="utf-8",
    )
    reason = dependency_build_skip_reason(
        lock, {Tag("cp311", "abi3", "macosx_11_0_arm64")}, force=force,
    )
    assert bool(reason) is should_skip
    if should_skip:
        assert "no compatible wheel" in reason
        assert "HERMES_RUN_E2E=1" in reason


@pytest.mark.parametrize(("platform_tag", "should_skip"), [
    ("macosx_11_0_arm64", False),
    ("macosx_11_0_x86_64", True),
    ("manylinux_2_17_x86_64", False),
    ("win_amd64", False),
])
def test_dependency_build_gate_reads_committed_lock(platform_tag, should_skip):
    from pathlib import Path
    from packaging.tags import Tag
    from tests.fixtures.locked_wheels import dependency_build_skip_reason

    lock = Path(__file__).resolve().parents[2] / "uv.lock"
    assert bool(dependency_build_skip_reason(lock, {Tag("cp311", "abi3", platform_tag)})) is should_skip


@pytest.mark.parametrize(("inspected", "launch", "shell", "sticky"), _CASES)
def test_native_enable_command_with_dependency_build(
    tmp_path, monkeypatch, inspected, launch, shell, sticky,
):
    from pathlib import Path
    from tests.fixtures.locked_wheels import dependency_build_skip_reason

    reason = dependency_build_skip_reason(
        Path(__file__).resolve().parents[2] / "uv.lock",
        force=os.environ.get("HERMES_RUN_E2E") == "1",
    )
    if reason:
        pytest.skip(reason)
    run_enable_command_case(tmp_path, monkeypatch, inspected, launch, shell, sticky)
