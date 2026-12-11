"""Native-root CLI enable-command tests for parked memory providers.

Default cases run the real CLI with a dependency-free PM publication fixture.
Full PM/compiler integration is opt-in (potentially GBs on wheel-less hosts):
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


@pytest.mark.skipif(os.environ.get("HERMES_RUN_E2E") != "1",
                    reason="full PM dependency build is opt-in: HERMES_RUN_E2E=1")
@pytest.mark.parametrize(("inspected", "launch", "shell", "sticky"), _CASES)
def test_native_enable_command_with_dependency_build(
    tmp_path, monkeypatch, inspected, launch, shell, sticky,
):
    run_enable_command_case(tmp_path, monkeypatch, inspected, launch, shell, sticky)
