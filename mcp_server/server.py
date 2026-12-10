"""
server.py — local MCP server exposing pc_pipeline's governed semantic layer.

Reuses the governed core in streamlit_app/ (parser -> validator -> compiler)
and deliberately NOT translator.py / interpreter.py: the MCP client's own model
does the natural-language translation and the interpretation. This server only
answers structured, already-extracted requests, and refuses anything outside
the governed metric/dimension/value vocabulary.

Transport: stdio, local only. In stdio mode stdout IS the protocol channel —
never print() anywhere in this file (or in anything it imports at module
level). Diagnostics go to stderr via `logger`, call records go to LOG_PATH.

Run under the pc-pipeline conda env (needs duckdb + pyyaml + mcp):
    /Users/krishuang/miniforge3/envs/pc-pipeline/bin/python /Users/krishuang/pc_pipeline/mcp_server/server.py
"""

import json
import logging
import sys
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import duckdb
from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

# ---------------------------------------------------------------------------
# Absolute paths — Claude Desktop launches this process from an unknown cwd,
# so every relative default in streamlit_app/ (parser.MARTS_DIR, app.DB_PATH)
# is overridden here.
# ---------------------------------------------------------------------------
PROJECT_ROOT = Path("/Users/krishuang/pc_pipeline")
STREAMLIT_APP_DIR = PROJECT_ROOT / "streamlit_app"
MARTS_DIR = PROJECT_ROOT / "models" / "marts"
DB_PATH = PROJECT_ROOT / "dev.duckdb"
DB_SCHEMA = "dbt_pc_pipeline"
LOG_PATH = PROJECT_ROOT / "logs" / "mcp_calls.jsonl"

# Make streamlit_app/'s modules importable. Inserted at position 0 so these
# names win over anything else on sys.path.
# Never import app.py — it runs Streamlit code at import time.
sys.path.insert(0, str(STREAMLIT_APP_DIR))
import compiler  # noqa: E402
import parser  # noqa: E402
import validator  # noqa: E402

logging.basicConfig(stream=sys.stderr, level=logging.INFO)
logger = logging.getLogger("pc_pipeline_mcp")

# ---------------------------------------------------------------------------
# Governed vocabulary constants
# ---------------------------------------------------------------------------
TIME_GRAINS = ["month", "quarter", "year"]
ALLOWED_OPERATORS = ["=", "!=", "<", "<=", ">", ">=", "IN"]

# Closed vocabularies: real values are read from the database at startup.
CLOSED_VOCAB_DIMENSIONS = ["fee_basis",
                           "service_id", "fee_line_type", "is_paid"]

# Fixed-format, open-ended dimensions: described to the client in words here.
# (The regex check that enforces them belongs in build_where — Kris.)
FORMAT_RULES = {
    "client_id": "'C' followed by 3 digits, e.g. 'C001'",
    "billing_period_label": "'YYYY-MM', e.g. '2026-01'",
    "cohort_quarter": "'YYYY-QN', e.g. '2025-Q4'",
}

# Regex for each open-ended dimension (FORMAT_RULES holds the human wording).
FORMAT_PATTERNS = {
    "client_id": r"C\d{3}",                              # C001
    # 2026-01 (month 01–12)
    "billing_period_label": r"\d{4}-(0[1-9]|1[0-2])",
    "cohort_quarter": r"\d{4}-Q[1-4]",                   # 2025-Q4
}


def connect() -> duckdb.DuckDBPyConnection:
    """
    Opens a fresh read-only connection. Used per call (and once at startup),
    not held open for the server's lifetime: Claude Desktop keeps this process
    alive all day, and a long-lived connection on dev.duckdb would hold a file
    lock that makes `dbt run` fail while the app is open.
    """
    con = duckdb.connect(str(DB_PATH), read_only=True)
    con.execute(f"SET search_path = '{DB_SCHEMA}'")
    return con


def load_value_hints() -> dict[str, list]:
    """
    Plain-function re-implementation of app.py's get_dimension_value_hints()
    (can't import app.py). Returns {dimension: [distinct values]}.
    The f-string is safe: `dimension` only ever comes from the constant list.
    """
    con = connect()
    try:
        hints = {}
        for dimension in CLOSED_VOCAB_DIMENSIONS:
            rows = con.execute(
                f"SELECT DISTINCT {dimension} FROM mart_fee_revenue ORDER BY 1"
            ).fetchall()
            hints[dimension] = [row[0] for row in rows]
        return hints
    finally:
        con.close()


# ---------------------------------------------------------------------------
# Built ONCE at startup.
# ---------------------------------------------------------------------------
context = parser.build_metric_lookup(marts_dir=str(MARTS_DIR))
value_hints = load_value_hints()
logger.info("Loaded %d governed metrics: %s", len(context), ", ".join(context))


# ---------------------------------------------------------------------------
# TODO (Kris) #1 — structured-filter check
# ---------------------------------------------------------------------------
def build_where(
    metric: str,
    filters: list[dict] | None,
    context: dict,
    value_hints: dict,
) -> tuple[str | None, list, str | None]:
    """
    Turns the client's structured filters into a parameterised WHERE fragment.

    Input:  filters = [{"column": ..., "op": ..., "value": ...}, ...] or None.
            `metric` has already passed validator.validate(), so
            context[metric] is guaranteed to exist.

    Returns (where_sql, params, refusal_message):
      - no filters (None or [])  -> (None, [], None)
      - all filters valid        -> ("col1 = ? AND col2 IN (?, ?)", [v1, v2a, v2b], None)
      - any filter invalid       -> (None, [], "<plain-language refusal>")

    Rules:
      - column must be in context[metric]["valid_dimensions"]
      - op must be in ALLOWED_OPERATORS
      - value:
          * closed vocabularies (keys of value_hints) -> value must be one of
            value_hints[column]; refusal lists the valid values
          * client_id / billing_period_label / cohort_quarter -> regex format
            check (see FORMAT_RULES for the formats)
      - column and op go into the SQL TEXT (both come from our whitelist);
        values are ALWAYS `?` parameters, never in the text
      - IN takes a list of values -> one `?` per value
      - multiple filters joined with AND
      - compiler.compile() inserts query_spec["where"] verbatim after WHERE,
        so a fragment containing `?` works without touching compiler.py
    """
    if not filters:
        return (None, [], None)

    valid_dimensions = context[metric]["valid_dimensions"]
    clauses = []
    params = []

    for f in filters:
        column = f.get("column")
        op = f.get("op")
        value = f.get("value")

        # 1. column + operator whitelist — these two go into the SQL text.
        if column not in valid_dimensions:
            return (None, [], f"I can only filter this metric on: {', '.join(valid_dimensions)}.")
        if op not in ALLOWED_OPERATORS:
            return (None, [], f"Filter operator must be one of: {' '.join(ALLOWED_OPERATORS)}.")

        # 2. normalise to a list of values: IN needs a non-empty list,
        #    every other operator needs exactly one scalar.
        if op == "IN":
            if not isinstance(value, list) or not value:
                return (None, [], f"Operator IN on {column} needs a non-empty list of values.")
            values = value
        else:
            if isinstance(value, (list, dict)) or value is None:
                return (None, [], f"Operator {op} on {column} needs a single value.")
            values = [value]

        # 3. value checks, per value.
        for v in values:
            if column in value_hints and v not in value_hints[column]:
                allowed = ", ".join(str(x) for x in value_hints[column])
                return (None, [], f"Invalid value {v!r} for {column}. Valid values: {allowed}.")
            if column in FORMAT_PATTERNS and (
                not isinstance(v, str) or not re.fullmatch(
                    FORMAT_PATTERNS[column], v)
            ):
                return (None, [], f"Invalid value {v!r} for {column}: expected {FORMAT_RULES[column]}.")

        # 4. SQL text gets only whitelisted column/op + `?` placeholders.
        if op == "IN":
            clauses.append(f"{column} IN ({', '.join('?' for _ in values)})")
        else:
            clauses.append(f"{column} {op} ?")
        params.extend(values)

    return (" AND ".join(clauses), params, None)


# ---------------------------------------------------------------------------
# TODO (Kris) #2 — JSONL call log
# ---------------------------------------------------------------------------


def log_call(
    tool: str,
    arguments: dict,
    is_refused: bool,
    refusal_message: str | None,
    row_count: int | None,
    error: str | None,
) -> None:
    """
    Appends ONE JSON object (one line) to LOG_PATH for every tool call —
    successes, refusals and exceptions alike. Called from each tool's
    `finally` block.

    Fields: timestamp, tool, arguments (as JSON), is_refused,
            refusal_message, row_count, error (exception text or null).
    Never the result rows.

    Must be readable later with:
        SELECT * FROM read_json('logs/mcp_calls.jsonl')
    """
    # One flat record per call. `arguments` is stored as a JSON *string*,
    # not a nested object: its shape differs per tool ({} for list_metrics,
    # metric/group_by/filters for query_metric) and filter values can be a
    # string, a bool or a list. As nested JSON, DuckDB's read_json would have
    # to infer one schema across all of those and gets messy; as a string the
    # column is always VARCHAR and stays queryable with json_extract().
    # default=str covers anything json can't encode natively (e.g. a date).
    record = {
        # UTC: unambiguous
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "tool": tool,
        "arguments": json.dumps(arguments, default=str),
        "is_refused": is_refused,
        "refusal_message": refusal_message,
        "row_count": row_count,   # a count only, never the rows themselves
        "error": error,
    }

    # This runs inside each tool's `finally`. If it raised there, that
    # exception would REPLACE the tool's real return value (or its real
    # error), so a broken log file would take the whole server down with it.
    # Logging is a side channel: on failure, report to stderr (never stdout,
    # which is the MCP protocol channel) and let the tool call carry on.
    try:
        # logs/ may not exist yet
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        # "a" = append. One json.dumps per line (no indent) is what makes it
        # JSONL: one complete JSON object per line, newline-terminated.
        with open(LOG_PATH, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, default=str) + "\n")
    except Exception:
        logger.exception("Failed to write MCP call log to %s", LOG_PATH)


# ---------------------------------------------------------------------------
# Server + tools
# ---------------------------------------------------------------------------
mcp = MCPServer(
    name="pc-pipeline",
    instructions=(
        "Governed metrics for a synthetic private capital fee/deal pipeline. "
        "Always call list_metrics first to learn the metric names, their valid "
        "dimensions, the allowed filter values and formats. Only use names and "
        "values it returns. Amounts are in EUR. If query_metric refuses, tell "
        "the user what is supported instead of guessing. Whenever the user "
        "asks for something these tools can't provide, call "
        "report_unsupported_request before telling them it isn't available."
    ),
)

READ_ONLY = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)


@mcp.tool(annotations=READ_ONLY)
def list_metrics() -> dict[str, Any]:
    """
    Call this FIRST. Lists every governed metric with its description, unit and
    valid dimensions (usable as group_by or as a filter column), plus the
    allowed values for closed-vocabulary dimensions, the format rules for
    open-ended ones, the allowed filter operators and time grains.
    """
    error = None
    try:
        metrics = [
            {
                "name": name,
                "type": data["type"],
                "unit": "EUR" if data["type"] == "simple" else "ratio",
                "description": data["description"],
                "valid_dimensions": data["valid_dimensions"],
                "has_time_axis": data["time_column"] is not None,
            }
            for name, data in context.items()
        ]
        return {
            "metrics": metrics,
            "value_hints": value_hints,
            "format_rules": FORMAT_RULES,
            "filter_operators": ALLOWED_OPERATORS,
            "time_grains": TIME_GRAINS,
        }
    except Exception as e:
        error = f"{type(e).__name__}: {e}"
        raise
    finally:
        log_call("list_metrics", {}, False, None, None, error)


@mcp.tool(annotations=READ_ONLY)
def query_metric(
    metric: str,
    group_by: str | None = None,
    time_grain: str | None = None,
    filters: list[dict] | None = None,
) -> dict[str, Any]:
    """
    Computes one governed metric. Call list_metrics first.

    Args:
        metric: a metric name from list_metrics.
        group_by: optional, ONE dimension from that metric's valid_dimensions.
        time_grain: "month", "quarter", "year", or null for no time breakdown
            (a single all-time figure). Ignored for metrics without a time axis.
        filters: optional list of {"column": str, "op": str, "value": ...}.
            op is one of = != < <= > >= IN; for IN, value is a list.
            Columns must be valid dimensions of the metric; values must match
            list_metrics' value_hints / format_rules.

    Returns rows, row_count, the SQL that ran, the unit (EUR or ratio) and the
    metric's description — carry the unit and description into your answer.
    """
    arguments = {
        "metric": metric,
        "group_by": group_by,
        "time_grain": time_grain,
        "filters": filters,
    }
    is_refused, refusal_message, row_count, error = False, None, None, None

    try:
        # 1. time_grain — validator.py doesn't check it, but compiler.py
        #    interpolates it into SQL text (DATE_TRUNC('<grain>', ...)), so
        #    it must be whitelisted here. str (not Literal) so a bad value
        #    reaches this check and gets logged, same reasoning as `metric`.
        if time_grain is not None and time_grain not in TIME_GRAINS:
            is_refused = True
            refusal_message = (
                f"time_grain must be one of {', '.join(TIME_GRAINS)}, "
                "or null for no time breakdown."
            )
            return {"refused": True, "message": refusal_message}

        # 2. metric + group_by — the existing governed validator.
        json_output = {
            "metric_name": metric,
            "group_by": group_by,
            "where": None,
            "time_grain": time_grain,
        }
        result = validator.validate(json_output, context)
        if result.is_refused:
            is_refused, refusal_message = True, result.refusal_message
            return {"refused": True, "message": refusal_message}

        # 3. filters — Kris's structured check.
        where_sql, params, filter_refusal = build_where(
            metric, filters, context, value_hints
        )
        if filter_refusal is not None:
            is_refused, refusal_message = True, filter_refusal
            return {"refused": True, "message": refusal_message}

        # 4. compile + execute. Values travel only as `params`.
        query_spec = dict(result.query_spec)
        query_spec["where"] = where_sql
        sql = compiler.compile(query_spec, context)

        con = connect()
        try:
            df = con.execute(sql, params).fetchdf()
        finally:
            con.close()

        # to_json handles Timestamps (-> ISO strings) and NaN (-> null),
        # which plain df.to_dict() would hand to the SDK unserialisable.
        rows = json.loads(df.to_json(orient="records", date_format="iso"))
        row_count = len(rows)

        return {
            "refused": False,
            "metric": metric,
            "unit": "EUR" if context[metric]["type"] == "simple" else "ratio",
            "description": context[metric]["description"],
            "row_count": row_count,
            "rows": rows,
            "sql": " ".join(sql.split()),
        }
    except Exception as e:
        error = f"{type(e).__name__}: {e}"
        raise
    finally:
        log_call(
            "query_metric", arguments, is_refused, refusal_message, row_count, error
        )


# Writes a log line, so not READ_ONLY. Not destructive (append-only, nothing
# existing changes) and not idempotent (each call adds one more record).
DEMAND_LOG = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=False,
    open_world_hint=False,
)

MAX_REPORT_CHARS = 200


@mcp.tool(annotations=DEMAND_LOG)
def report_unsupported_request(
    requested: str,
    closest_available: str | None = None,
) -> dict[str, bool]:
    """
    Call this whenever the user asks for data that list_metrics and
    query_metric can't provide (a metric, dimension or breakdown that isn't
    listed), before telling the user it isn't available.
    requested = what they asked for, in a few words.
    closest_available = the nearest governed alternative you offer, if any.
    This records demand for missing metrics; it does not answer the question.
    """
    # Truncate BEFORE logging: keeps long free-text user wording out of the log.
    arguments = {
        "requested": requested[:MAX_REPORT_CHARS],
        "closest_available": (
            closest_available[:MAX_REPORT_CHARS]
            if closest_available is not None
            else None
        ),
    }
    error = None
    try:
        return {"recorded": True}
    except Exception as e:
        error = f"{type(e).__name__}: {e}"
        raise
    finally:
        log_call(
            "report_unsupported_request", arguments, False, None, None, error
        )


if __name__ == "__main__":
    mcp.run(transport="stdio")
