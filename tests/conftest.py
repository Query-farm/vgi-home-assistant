"""Shared fixtures: the mock Home Assistant and a worker client pointed at it."""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
from vgi.client import Client

ROOT = Path(__file__).resolve().parent.parent


def _start_mock(**env: str) -> tuple[subprocess.Popen[str], str]:
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "test" / "mock_ha" / "server.py")],
        stdout=subprocess.PIPE,
        text=True,
        env={**os.environ, **env},
    )
    assert proc.stdout is not None
    line = proc.stdout.readline().strip()
    assert line.startswith("PORT:"), line
    return proc, f"http://127.0.0.1:{line.removeprefix('PORT:')}"


@pytest.fixture(scope="session")
def mock_ha() -> Iterator[str]:
    """Start test/mock_ha/server.py (flaky mode: every GET path answers 429 once) and return its URL."""
    proc, url = _start_mock(MOCK_HA_FLAKY="1")
    yield url
    proc.terminate()
    proc.wait(timeout=10)


@pytest.fixture(scope="session")
def client(mock_ha: str) -> Iterator[Client]:
    """A worker subprocess, launched the way DuckDB does, configured through the environment."""
    env = {**os.environ, "HA_URL": mock_ha, "HA_TOKEN": "test-token"}
    env.pop("HA_ALLOW_WRITES", None)
    old = os.environ.copy()
    os.environ.clear()
    os.environ.update(env)
    try:
        with Client([sys.executable, "-m", "home_assistant_worker.worker"]) as c:
            yield c
    finally:
        os.environ.clear()
        os.environ.update(old)
