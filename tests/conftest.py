"""Every test runs with its own empty home.

axor-wrap's saved connection (``~/.axor/connection.json``) and the CLI agents'
sign-ins live under the developer's real home; a test that reads them passes or
fails by whose machine it runs on, and can print a real key in its failure.
"""
from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _isolated_home(monkeypatch: pytest.MonkeyPatch,
                   tmp_path_factory: pytest.TempPathFactory) -> None:
    home = tmp_path_factory.mktemp("home")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    for name in ("AXOR_PLANE_URL", "AXOR_INGEST_KEY", "AXOR_API_KEY"):
        monkeypatch.delenv(name, raising=False)
