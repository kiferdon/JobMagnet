"""Owner-requested read-only SQL over a service's assistant views.

The database role is the boundary: `<service>_assistant` can select only the
`assistant_*` views of its own schema. The text guard below only rejects
obvious non-queries early with a clearer error.
"""

from datetime import date, datetime, time
from decimal import Decimal
from uuid import UUID
import re

import psycopg

from job_watcher.contracts.assistant import READ_SERVICES

MAX_ROWS = 200
MAX_CELL_CHARACTERS = 2000
MAX_RESULT_CHARACTERS = 60000
STATEMENT_TIMEOUT_MS = 5000
DSN_VARIABLE = "JOB_WATCHER_ASSISTANT_DSN"


class ReadRejected(ValueError):
    pass


def guard_sql(sql):
    """Return the statement if it is one SELECT/WITH query, else raise ReadRejected."""
    if not isinstance(sql, str) or not sql.strip():
        raise ReadRejected("read_empty")
    if len(sql) > 4000:
        raise ReadRejected("read_too_long")
    if ";" in sql:
        raise ReadRejected("read_multiple_statements")
    if "\x00" in sql:
        raise ReadRejected("read_invalid_text")
    if not re.match(r"(?is)^\s*(select|with)\b", sql):
        raise ReadRejected("read_not_select")
    return sql.strip()


def _cell(value):
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return value if value == value and abs(value) != float("inf") else str(value)
    if isinstance(value, (Decimal, UUID)):
        return str(value)
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, (bytes, bytearray, memoryview)):
        return "[binary]"
    if isinstance(value, (list, tuple)):
        return [_cell(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _cell(v) for k, v in value.items()}
    text = str(value)
    return text if len(text) <= MAX_CELL_CHARACTERS else text[:MAX_CELL_CHARACTERS] + "…"


def _cap(value):
    if isinstance(value, str) and len(value) > MAX_CELL_CHARACTERS:
        return value[:MAX_CELL_CHARACTERS] + "…"
    if isinstance(value, list):
        return [_cap(v) for v in value]
    if isinstance(value, dict):
        return {k: _cap(v) for k, v in value.items()}
    return value


def _connect(environ, service):
    dsn = environ.get(DSN_VARIABLE)
    if service not in READ_SERVICES or not dsn:
        raise ReadRejected("read_unavailable")
    try:
        return psycopg.connect(
            dsn,
            connect_timeout=10,
            options=(
                f"-c search_path={service},pg_catalog"
                f" -c statement_timeout={STATEMENT_TIMEOUT_MS}"
                " -c default_transaction_read_only=on"
                " -c idle_in_transaction_session_timeout=10000"
            ),
        )
    except psycopg.OperationalError:
        raise ReadRejected("read_unavailable") from None


def _error(error):
    if isinstance(error, psycopg.errors.QueryCanceled):
        return "read_timeout", "The query exceeded the time limit."
    code = (
        "read_not_permitted"
        if isinstance(error, psycopg.errors.InsufficientPrivilege)
        else "read_sql_error"
    )
    # The primary message names objects and syntax positions, never parameter values.
    message = getattr(getattr(error, "diag", None), "message_primary", None) or type(error).__name__
    return code, message[:500]


def run_read(environ, service, sql):
    """Execute one guarded query and return a bounded, JSON-safe result."""
    try:
        sql = guard_sql(sql)
    except ReadRejected as error:
        return {"error_code": str(error), "error": "Only one SELECT or WITH query is allowed."}
    try:
        conn = _connect(environ, service)
    except ReadRejected as error:
        return {"error_code": str(error), "error": "Assistant reads are not configured."}
    try:
        with conn:
            conn.read_only = True
            with conn.cursor() as cursor:
                # The newline keeps a trailing line comment from swallowing the wrapper.
                cursor.execute(
                    "SELECT * FROM (" + sql + "\n) AS assistant_read LIMIT " + str(MAX_ROWS + 1)
                )
                columns = [c.name for c in cursor.description or []]
                fetched = cursor.fetchall()
            conn.rollback()
    except psycopg.Error as error:
        code, message = _error(error)
        return {"error_code": code, "error": message}
    finally:
        conn.close()
    truncated = len(fetched) > MAX_ROWS
    rows = []
    size = 0
    for raw in fetched[:MAX_ROWS]:
        row = [_cap(_cell(v)) for v in raw]
        size += len(repr(row))
        if size > MAX_RESULT_CHARACTERS:
            truncated = True
            break
        rows.append(row)
    return {"columns": columns, "rows": rows, "row_count": len(rows), "truncated": truncated}


CATALOG_SQL = """SELECT c.relname,obj_description(c.oid,'pg_class'),a.attname,
  format_type(a.atttypid,a.atttypmod),col_description(c.oid,a.attnum)
FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
JOIN pg_attribute a ON a.attrelid=c.oid AND a.attnum>0 AND NOT a.attisdropped
WHERE n.nspname=%s AND c.relkind='v' AND c.relname LIKE 'assistant\\_%%'
  AND has_table_privilege(c.oid,'SELECT')
ORDER BY c.relname,a.attnum"""


def read_catalog(environ, service):
    """Describe the views this service's assistant role may read."""
    try:
        conn = _connect(environ, service)
    except ReadRejected as error:
        return {"error_code": str(error)}
    try:
        with conn:
            rows = conn.execute(CATALOG_SQL, (service,)).fetchall()
            conn.rollback()
    except psycopg.Error as error:
        return {"error_code": _error(error)[0]}
    finally:
        conn.close()
    views = {}
    for view, description, column, kind, note in rows:
        entry = views.setdefault(view, {"description": description or "", "columns": []})
        entry["columns"].append(
            {"name": column, "type": kind, **({"description": note} if note else {})}
        )
    return {"service": service, "views": views}


def handle_read(environ, service, incoming):
    operation = incoming.get("operation")
    arguments = incoming.get("arguments") or {}
    if operation == "read_catalog":
        return read_catalog(environ, service)
    if operation == "read_data":
        if set(arguments) - {"sql"}:
            raise ValueError("unsupported read argument")
        return run_read(environ, service, arguments.get("sql"))
    raise ValueError("unsupported read operation")
