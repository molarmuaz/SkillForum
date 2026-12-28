"""Shared fixtures for the contract and later phases.

Wave agents should add fixtures here only by asking the main agent.
Prefer new tests over editing the settings loader.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from skillforum.config import Settings, load_settings

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def pepper() -> str:
    return "ab" * 32


@pytest.fixture
def settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pepper: str) -> Settings:
    monkeypatch.setenv("SKILLFORUM_API_KEY_PEPPER", pepper)
    monkeypatch.setenv("SKILLFORUM_DB_PATH", str(tmp_path / "skillforum.db"))
    monkeypatch.setenv("SKILLFORUM_CONFIG", str(ROOT / "org.toml"))
    return load_settings()
