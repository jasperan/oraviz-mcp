"""Standing repository rules, enforced instead of described.

Static checks over ``src/oraviz_mcp`` (``ast``), packaging metadata (``tomllib``/``json``) and the
test layout. Hermetic and fast: nothing here opens a database or the network. A failure message
names the rule that was broken.
"""

import ast
import json
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from oraviz_mcp import __version__, tool_policy

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src" / "oraviz_mcp"
MODULES = sorted(SRC.glob("*.py"))

TOOLS = frozenset(
    {
        "execute_query",
        "list_tables",
        "get_table_schema",
        "sample_table_data",
        "get_table_details",
        "profile_table",
        "create_chart",
    }
)


def parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def callee(node: ast.Call) -> str:
    """Bare name of the called function or method."""
    return node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, "attr", "")


def registered_tools(tree: ast.Module) -> dict[str, ast.FunctionDef]:
    return {
        node.name: node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef)
        and any(
            isinstance(decorator, ast.Call)
            and isinstance(decorator.func, ast.Name)
            and decorator.func.id == "_register_tool"
            for decorator in node.decorator_list
        )
    }


# --- Tool surface -----------------------------------------------------------------------------


def test_tool_surface_is_exactly_the_seven_reviewed_tools():
    found = set(registered_tools(parse(SRC / "server.py")))
    assert found == TOOLS, (
        f"Tool surface changed (added {sorted(found - TOOLS)}, removed {sorted(TOOLS - found)}). "
        "The server keeps seven single-purpose tools: new capability means a new server or an "
        "explicit owner decision, not another tool. If the change is intended, update TOOLS here, "
        "KNOWN_TOOLS, README, server.json and the tests together."
    )
    assert tool_policy.KNOWN_TOOLS == TOOLS, "tool_policy.KNOWN_TOOLS must list exactly the registered tools"


def test_tools_register_only_through_the_sanitizing_wrapper():
    tree = parse(SRC / "server.py")
    wrapper = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_register_tool")
    inside = {id(node) for node in ast.walk(wrapper)}
    stray = [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute)
        and node.attr == "tool"
        and ast.unparse(node.value) == "mcp"
        and id(node) not in inside
    ]
    assert not stray, (
        f"server.py:{stray}: register tools with @_register_tool so failures are sanitized "
        "before they reach FastMCP logging or the model"
    )


# --- Context contract ------------------------------------------------------------------------


def test_string_returning_tools_render_through_render_rows():
    tools = registered_tools(parse(SRC / "server.py"))
    row_tools = [name for name, node in tools.items() if ast.unparse(node.returns) == "str"]
    assert row_tools, "expected at least one text-returning tool"
    for name in row_tools:
        calls = {callee(node) for node in ast.walk(tools[name]) if isinstance(node, ast.Call)}
        assert calls & {"render_rows", "_markdown_preview"}, (
            f"{name} returns text but does not render through render_rows: every row-returning "
            "tool emits the metadata line (row count, truncation flag) plus one escaped markdown table"
        )


def test_database_reads_are_bounded():
    offenders = []
    for path in MODULES:
        for node in ast.walk(parse(path)):
            if isinstance(node, ast.Call) and callee(node) == "fetchall":
                offenders.append(f"{path.name}:{node.lineno} fetchall()")
            if isinstance(node, ast.Call) and callee(node) == "fetchmany" and not (node.args or node.keywords):
                offenders.append(f"{path.name}:{node.lineno} fetchmany() without a size")
    assert not offenders, (
        f"Unbounded fetch: {offenders}. Results are bounded by configuration: fetch at most "
        "limit + 1 rows and report truncation instead of dumping data."
    )


# --- stdout belongs to the stdio transport -----------------------------------------------------


def test_nothing_writes_to_stdout():
    offenders = []
    for path in MODULES:
        for node in ast.walk(parse(path)):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in {"print", "input"}:
                offenders.append(f"{path.name}:{node.lineno} {node.func.id}()")
            elif (
                isinstance(node, ast.Attribute)
                and isinstance(node.value, ast.Name)
                and node.value.id == "sys"
                and node.attr in {"stdout", "__stdout__"}
            ):
                offenders.append(f"{path.name}:{node.lineno} sys.{node.attr}")
            elif (
                isinstance(node, ast.Call)
                and callee(node) == "PrintLoggerFactory"
                and not any(k.arg == "file" and ast.unparse(k.value) == "sys.stderr" for k in node.keywords)
            ):
                offenders.append(f"{path.name}:{node.lineno} PrintLoggerFactory without file=sys.stderr")
    assert not offenders, (
        f"{offenders}: stdout carries the stdio MCP protocol. Log to stderr through structlog; never print()."
    )


# --- Thread safety of chart rendering ----------------------------------------------------------


def _imported_modules(tree: ast.Module):
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield node.lineno, alias.name
        elif isinstance(node, ast.ImportFrom):
            yield node.lineno, node.module or ""
            for alias in node.names:
                yield node.lineno, f"{node.module}.{alias.name}"


def test_pyplot_is_never_imported():
    banned = ("matplotlib.pyplot", "matplotlib.pylab", "pylab")
    offenders = [
        f"{path.name}:{line} {name}"
        for path in MODULES
        for line, name in _imported_modules(parse(path))
        if name == banned[2] or name.startswith(banned[:2])
    ]
    assert not offenders, (
        f"{offenders}: tool calls run on a worker pool and pyplot keeps global state that is not "
        "thread-safe. Render with matplotlib.figure.Figure and FigureCanvasAgg (see charts.py)."
    )


def test_rendering_a_chart_leaves_pyplot_unloaded():
    script = (
        "import sys\n"
        "from oraviz_mcp.charts import render_chart\n"
        "assert render_chart(['X', 'Y'], [('a', 1), ('b', 2)], 'bar').startswith(b'\\x89PNG')\n"
        "sys.exit(1 if 'matplotlib.pyplot' in sys.modules else 0)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        env={**os.environ, "PYTHONPATH": str(SRC.parent)},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, "rendering must not import matplotlib.pyplot (not thread-safe)\n" + result.stderr


# --- Oracle gotchas --------------------------------------------------------------------------


def _string_constants():
    for path in MODULES:
        for node in ast.walk(parse(path)):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                yield path.name, node.lineno, node.value


def test_no_read_only_transaction_and_no_reserved_bind_name():
    offenders = []
    for name, line, text in _string_constants():
        if re.search(r"SET\s+TRANSACTION", text, re.IGNORECASE):
            offenders.append(
                f"{name}:{line} sets a transaction mode: SET TRANSACTION READ ONLY raises ORA-01466 for tables "
                "created or modified shortly before the query, which breaks create-then-query. The lexical "
                "guard plus object-level READ grants are the read-only boundary."
            )
        if re.search(r":table\b", text, re.IGNORECASE):
            offenders.append(f"{name}:{line} binds :table, which Oracle reserves; use :table_name")
    assert not offenders, "\n".join(offenders)


def test_lob_values_are_never_read():
    offenders = []
    for path in MODULES:
        for node in ast.walk(parse(path)):
            if isinstance(node, ast.Call) and callee(node) == "read":
                offenders.append(f"{path.name}:{node.lineno} .read()")
            names = [
                getattr(node, "attr", None),
                getattr(node, "arg", None),
                getattr(node, "id", None),
                node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None,
            ]
            if "fetch_lobs" in names:
                offenders.append(f"{path.name}:{node.lineno} fetch_lobs")
    assert not offenders, (
        f"{offenders}: raw LOB locators must never be read or materialized. Keep the output type handler "
        "(_lob_locator) and the <LOB> marker so large objects are not pulled just to be truncated."
    )


# --- Values in, constants out ----------------------------------------------------------------

# Where SQL text is built: the only module allowed to call .execute().
SQL_MODULE = "server.py"
SQL_WORDS = re.compile(r"\b(SELECT|FROM|WHERE|JOIN|FETCH|AS)\b")  # SQL is written upper-case here

# Every expression that may be interpolated into SQL text, and why it is safe. Anything else
# (a table name, a column, a limit, a label) is a value: bind it with :name or validate and quote it.
REVIEWED_SQL_INTERPOLATIONS = {
    "prefix": "constant 'all_'/'user_' dictionary-view prefix",
    "owner_predicate": "constant predicate text; the owner itself is bound as :owner",
    "owner_select": "constant select-list text",
    "'AND cst.owner = :owner' if schema else ''": "constant predicate text; the owner is bound",
    "qualified_name(schema, table)": "validated identifiers, each quoted with quote_identifier",
    "quote_identifier(alias)": "generated alias, quoted",
    "', '.join(select_parts)": "fragments assembled from constants and quoted identifiers",
    "_METRIC_EXPRESSION[metric].format(column=quoted)": "constant template filled with a quoted identifier",
    "limit": "integer produced by validate_max_rows",
}
CONSTANT_ONLY_NAMES = {"prefix", "owner_predicate", "owner_select"}


def _sql_fstrings(tree: ast.Module):
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            literal = "".join(part.value for part in node.values if isinstance(part, ast.Constant))
            if SQL_WORDS.search(literal):
                yield node


def _is_constant_choice(value: ast.expr) -> bool:
    if isinstance(value, ast.Constant):
        return isinstance(value.value, str)
    return isinstance(value, ast.IfExp) and _is_constant_choice(value.body) and _is_constant_choice(value.orelse)


def test_execute_is_only_called_where_sql_is_built():
    callers = {
        path.name
        for path in MODULES
        if any(isinstance(n, ast.Call) and callee(n) == "execute" for n in ast.walk(parse(path)))
    }
    assert callers == {SQL_MODULE}, f"cursor.execute() belongs in {SQL_MODULE} only, found {sorted(callers)}"


def test_sql_text_interpolates_only_reviewed_fragments():
    tree = parse(SRC / SQL_MODULE)
    used = set()
    for node in _sql_fstrings(tree):
        for part in node.values:
            if isinstance(part, ast.FormattedValue):
                expression = ast.unparse(part.value)
                used.add(expression)
                assert expression in REVIEWED_SQL_INTERPOLATIONS, (
                    f"{SQL_MODULE}:{node.lineno} interpolates {expression!r} into SQL. SQL values are always bound "
                    "(:name); identifiers are validated then quoted (qualified_name/quote_identifier); numeric "
                    "limits only interpolate validated ints. Review it, then list it in REVIEWED_SQL_INTERPOLATIONS."
                )
    stale = set(REVIEWED_SQL_INTERPOLATIONS) - used
    assert not stale, f"REVIEWED_SQL_INTERPOLATIONS lists expressions no SQL uses any more: {sorted(stale)}"


def test_sql_is_not_built_by_concatenation_or_formatting():
    tree = parse(SRC / SQL_MODULE)
    sql_fstrings = set(_sql_fstrings(tree))

    def sql_like(node: ast.AST | None) -> bool:
        if isinstance(node, ast.Constant):
            return isinstance(node.value, str) and bool(SQL_WORDS.search(node.value))
        return node in sql_fstrings

    offenders = []
    for node in ast.walk(tree):
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Mod)) and (
            sql_like(node.left) or sql_like(node.right)
        ):
            offenders.append(f"{SQL_MODULE}:{node.lineno} concatenation/%-formatting")
        if isinstance(node, ast.Call) and callee(node) == "format" and sql_like(getattr(node.func, "value", None)):
            offenders.append(f"{SQL_MODULE}:{node.lineno} str.format")
        if isinstance(node, ast.Call) and callee(node) == "execute" and node.args:
            if not isinstance(node.args[0], (ast.Name, ast.Constant, ast.JoinedStr)):
                offenders.append(f"{SQL_MODULE}:{node.lineno} execute() argument built inline")
    assert not offenders, f"{offenders}: bind values with :name placeholders instead of building SQL text"


def test_interpolated_names_stay_constant_or_validated():
    tree = parse(SRC / SQL_MODULE)
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            name = node.targets[0].id
            if name in CONSTANT_ONLY_NAMES:
                assert _is_constant_choice(node.value), (
                    f"{SQL_MODULE}:{node.lineno}: {name} is interpolated into SQL and must stay a constant string"
                )
    sample = registered_tools(tree)["sample_table_data"]
    limits = [
        ast.unparse(n.value)
        for n in ast.walk(sample)
        if isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "limit" for t in n.targets)
    ]
    assert limits and all(value.startswith("validate_max_rows(") for value in limits), (
        f"sample_table_data interpolates its row limit into SQL; it must come from validate_max_rows, got {limits}"
    )


# --- Audit privacy ----------------------------------------------------------------------------

LOG_METHODS = {"debug", "info", "warning", "error", "critical", "exception", "log"}
# Metadata only: counts, flags, configuration names, validated schema/table identifiers and the
# exception *type*. SQL text, bind values, labels, credentials, DSNs, tokens, rows and raw database
# errors are never log fields; extend this set only after reviewing what the new field can carry.
ALLOWED_LOG_FIELDS = {
    "chart_type", "column_count", "columns", "default", "exact_row_count", "exception_type", "expected",
    "max_rows", "maximum", "minimum", "object_count", "reason", "row_count", "sample_size", "schema",
    "table", "table_name", "transport", "truncated", "variable",
}  # fmt: skip


def _log_calls(node: ast.AST, handler: ast.ExceptHandler | None = None):
    """Yield (logger call, innermost enclosing except clause) for structlog calls."""
    if isinstance(node, ast.ExceptHandler):
        handler = node
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "logger"
        and node.func.attr in LOG_METHODS
    ):
        yield node, handler
    for child in ast.iter_child_nodes(node):
        yield from _log_calls(child, handler)


def _handler_types(handler: ast.ExceptHandler) -> set[str]:
    caught = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
    return {ast.unparse(item) for item in caught if item is not None}


def test_logging_carries_metadata_only():
    problems = []
    seen = 0
    for path in MODULES:
        for call, handler in _log_calls(parse(path)):
            seen += 1
            where = f"{path.name}:{call.lineno}"
            if call.func.attr in {"exception", "log"}:
                problems.append(f"{where} logger.{call.func.attr}() can attach tracebacks")
            if len(call.args) != 1 or not (isinstance(call.args[0], ast.Constant) and isinstance(call.args[0].value, str)):
                problems.append(f"{where} the message must be one constant string (no interpolated data)")
            for keyword in call.keywords:
                if keyword.arg not in ALLOWED_LOG_FIELDS:
                    problems.append(f"{where} log field {keyword.arg!r} is not on the reviewed metadata list")
                if handler is not None and handler.name and any(
                    isinstance(n, ast.Name) and n.id == handler.name for n in ast.walk(keyword.value)
                ):
                    rendered = ast.unparse(keyword.value)
                    static = rendered == f"str({handler.name})" and _handler_types(handler) == {"TransportSecurityError"}
                    if rendered != f"type({handler.name}).__name__" and not static:
                        problems.append(f"{where} logs the caught exception ({rendered}); log only its type name")
    assert seen > 20, f"expected to inspect the package's logger calls, saw {seen}"
    assert not problems, (
        "Audit privacy: never log SQL, arguments, tokens, credentials, DSNs, results or raw database errors.\n"
        + "\n".join(problems)
    )


# --- Dependencies and releases ----------------------------------------------------------------


def _project() -> dict:
    return tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))


def _requirement_name(spec: str) -> str:
    return re.sub(r"[-_.]+", "-", re.match(r"[A-Za-z0-9_.-]+", spec).group()).lower()


def test_runtime_dependencies_change_only_by_decision():
    project = _project()["project"]
    runtime = {_requirement_name(spec) for spec in project["dependencies"]}
    dev = {_requirement_name(spec) for spec in project["optional-dependencies"]["dev"]}
    assert runtime == {"fastmcp", "oracledb", "matplotlib", "numpy", "python-dotenv", "structlog"}, (
        f"Runtime dependencies are {sorted(runtime)}. Add one only with a stated justification, "
        "then update this test."
    )
    assert "tiktoken" in dev and "tiktoken" not in runtime, "benchmark tooling (tiktoken) belongs to the dev extra"
    assert not {"python-pptx", "pptx"} & (runtime | dev), "python-pptx runs ad hoc via `uv run --with`, not as a dependency"


def test_package_does_not_import_benchmark_or_deck_tooling():
    offenders = [
        f"{path.name}:{line} {name}"
        for path in MODULES
        for line, name in _imported_modules(parse(path))
        if name.split(".")[0] in {"tiktoken", "pptx"}
    ]
    assert not offenders, f"{offenders}: tiktoken and python-pptx are tooling, not runtime dependencies"


def test_coverage_gate_is_not_lowered():
    assert _project()["tool"]["coverage"]["report"]["fail_under"] >= 90


def test_release_versions_are_aligned():
    pyproject = _project()["project"]["version"]
    server_json = json.loads((ROOT / "server.json").read_text(encoding="utf-8"))
    label = re.search(r'org\.opencontainers\.image\.version="([^"]+)"', (ROOT / "Dockerfile").read_text())
    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    locked = [p["version"] for p in lock["package"] if re.sub(r"[-_.]+", "-", p["name"]) == "oraviz-mcp"]
    versions = {
        "pyproject.toml": pyproject,
        "oraviz_mcp.__version__": __version__,
        "server.json version": server_json["version"],
        "server.json image tag": server_json["runtime"]["image"].rsplit(":", 1)[-1],
        "Dockerfile image.version label": label.group(1) if label else None,
        "uv.lock": locked[0] if locked else None,
    }
    assert len(set(versions.values())) == 1, (
        f"Bump versions together; server.json advertises the GHCR image tag the Docker job publishes: {versions}"
    )


# --- Documentation matches behavior -----------------------------------------------------------


def test_every_environment_variable_and_tool_is_documented():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    template = (ROOT / ".env.template").read_text(encoding="utf-8")
    variables = {
        text
        for _name, _line, text in _string_constants()
        if re.fullmatch(r"(ORACLE|LOG)_[A-Z0-9_]+", text)
    }
    assert len(variables) > 20, f"expected to find the package's environment variables, found {sorted(variables)}"
    undocumented = [v for v in sorted(variables) if v not in readme]
    assert not undocumented, f"environment variables missing from the README.md configuration table: {undocumented}"
    unlisted = [v for v in sorted(variables) if v not in template]
    assert not unlisted, f"environment variables missing from .env.template: {unlisted}"
    unlisted_tools = [t for t in sorted(TOOLS) if t not in readme]
    assert not unlisted_tools, f"tools missing from README.md: {unlisted_tools}"


# --- Test layout ------------------------------------------------------------------------------


def test_live_database_tests_are_opt_in():
    modules = sorted((ROOT / "tests" / "integration").glob("test_*.py"))
    assert modules, "expected live tests under tests/integration"
    for path in modules:
        guards = [
            ast.unparse(node.value)
            for node in parse(path).body
            if isinstance(node, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "pytestmark" for t in node.targets)
        ]
        assert any("skipif" in guard and "ORAVIZ_TEST_DSN" in guard for guard in guards), (
            f"{path.name} must skip unless ORAVIZ_TEST_DSN is set (module-level pytestmark skipif), "
            "so a plain `pytest` run stays hermetic"
        )


def test_unit_tests_cannot_open_a_real_connection():
    import oracledb

    with pytest.raises(AssertionError, match="unit tests must not open Oracle connections"):
        oracledb.connect(user="u", password="p", dsn="localhost:1/none")
