#!/usr/bin/env python

import sys
from pathlib import Path

import oracledb
import pytest

# Add the source directory to the path so we can import the modules
src_dir = Path(__file__).parent.parent / "src"
sys.path.insert(0, str(src_dir))
sys.path.insert(0, str(src_dir / "oraviz_mcp"))

# Import server module for direct access
import oraviz_mcp.server  # noqa: E402,F401


@pytest.fixture(autouse=True)
def _unit_tests_never_open_a_database_connection(request, monkeypatch):
    """Unit tests run against fakes; only tests/integration may reach a real Oracle database."""
    if "integration" in request.path.parts:
        return

    def refuse(*args, **kwargs):
        raise AssertionError(
            "unit tests must not open Oracle connections: patch get_oracle_connection or oracledb.connect"
        )

    monkeypatch.setattr(oracledb, "connect", refuse)
    monkeypatch.setattr(oracledb, "create_pool", refuse)
