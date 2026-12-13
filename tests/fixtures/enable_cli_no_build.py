"""Run the real enable CLI without rebuilding its dependency environment.

The native-home command tests cover notice -> argv -> profile -> selection ->
config publication, not compilation of Hermes's core dependencies. On macOS
Intel the locked cryptography has no wheel, so even a dependency-free plugin
otherwise builds Rust/OpenSSL in every fixture HOME. The wheel-gated integration
cases retain that complete PM path, by default on compatible wheel hosts.

Only the sync boundary is replaced here. The real PluginSelection still
validates/renders/publishes the CLI's candidate; no expected home or plugin
selection is supplied by this fixture. Unexpected dependency work is refused.
"""
from __future__ import annotations

import runpy
import sys
from pathlib import Path

from hermes_cli.runtime_state import finish_publication, recover_publication
from pm import client
from pm.plugin_inputs import Selection
from pm.publication import PluginSelection


def publish_dependency_free_selection(*, explicit, plugins):
    assert explicit is True
    assert isinstance(plugins, Selection)
    assert not plugins.data.get("extra_dirs"), "fixture cannot install plugin sources"
    selection = PluginSelection(dict(plugins.data))
    assert not selection.members, "fixture cannot build dependency-bearing plugins"
    root = Path(__file__).resolve().parents[2]
    try:
        selection.publish(root)
        finish_publication(root)
    except BaseException:
        recover_publication(root)
        raise


def main():
    client.sync_venv = publish_dependency_free_selection
    sys.argv[0] = "hermes"
    runpy.run_module("hermes_cli.main", run_name="__main__", alter_sys=True)


if __name__ == "__main__":
    main()
