# AGENTS.md — oraviz-mcp

Visualization-first MCP server for Oracle AI Database: seven tools whose results are bounded by configuration and report their own truncation instead of dumping data (the context contract).

Tests: `uv sync --extra dev`, then `uv run pytest` (hermetic unit suite, 90% coverage gate).
Live tests (`tests/integration`) create and drop tables: run `uv run pytest tests/integration --no-cov` only with `ORAVIZ_TEST_DSN` pointing at a disposable local container.

- The demo credentials (`oraviz` / `OraViz2026`, port 1530) belong to a throwaway container; never reuse them anywhere real.
- A behavior change ships with its tests and the README/CHANGELOG updates that describe it.
- Conventional commits, imperative subject under 72 characters, body explains why. No AI attribution.
