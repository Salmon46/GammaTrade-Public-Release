from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def own_data_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Keeps tests away from the user's cache and sessions..."""
    folder = tmp_path / "home"
    monkeypatch.setenv("GAMMATRADE_HOME", str(folder))
    # and from the keys of whoever runs them
    monkeypatch.setattr("gammatrade.config.load_env", lambda: None)
    monkeypatch.setattr("gammatrade.cli.load_env", lambda: None)
    return folder
