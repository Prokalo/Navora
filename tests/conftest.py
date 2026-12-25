"""Shared test helper modules live alongside the suite directories."""

import pytest

from navora.evals import grant_store


@pytest.fixture(autouse=True)
def grant_store_home(tmp_path, monkeypatch):
    """Every test's consumed-grant store is a temporary account home, never the real one."""
    home = tmp_path / "account-home"
    home.mkdir()
    monkeypatch.setattr(grant_store, "account_home", lambda: home)
    return home
