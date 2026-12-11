from pathlib import Path
from typing import Any
from urllib.request import OpenerDirector

import pytest


@pytest.fixture(autouse=True)
def isolated_settag_state(tmp_path_factory, monkeypatch) -> Path:
    """Keep every test off the real user state and live network.

    The write journal and workbench live outside the repository, so without
    this a test that applies a plan would write into the developer's own music
    library state. The config file is isolated too: `run` reads it whenever
    --tasks or --genre-sample is unset, so a personal config would otherwise
    change what those tests observe. Blocking urllib opener calls prevents any
    test that forgets to pass offline=True or mock fetch from hitting the network.
    """
    base = tmp_path_factory.mktemp("settag-state")
    monkeypatch.setenv("SETTAG_JOURNAL_DB", str(base / "journal.sqlite3"))
    monkeypatch.setenv("SETTAG_STATE_DB", str(base / "state.sqlite3"))
    monkeypatch.setenv("SETTAG_CONFIG", str(base / "config.toml"))
    monkeypatch.setenv("SETTAG_BEATPORT_CACHE", str(base / "beatport-cache"))

    def _forbid_network(self: OpenerDirector, fullurl: Any, *_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError(f"Unexpected live network request during test: {fullurl}")

    monkeypatch.setattr(OpenerDirector, "open", _forbid_network)
    return base
