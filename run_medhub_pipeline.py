#!/usr/bin/env python3
"""Daily MedHub Mirror to RADClinicalDev ingestion pipeline."""

from __future__ import annotations

import argparse
import datetime as dt
import decimal
import json
import logging
import os
import sys
import uuid
from contextlib import closing
from pathlib import Path
from typing import Any, Iterable

try:
    import pyodbc
except ImportError:  # pragma: no cover - reported cleanly at runtime.
    pyodbc = None  # type: ignore[assignment]


DEFAULT_CONFIG = Path(__file__).resolve().parent / "config" / "medhub_tables.json"
LOG_FORMAT = "%(asctime)s %(levelname)s %(message)s"


class PipelineError(RuntimeError):
    """Raised for expected pipeline validation or load failures."""


def qident(identifier: str) -> str:
    return f"[{identifier.replace(']', ']]')}]"


def qname(schema: str, name: str) -> str:
    return f"{qident(schema)}.{qident(name)}"


def env_value(cfg: dict[str, Any], key: str, default: Any = None) -> Any:
    env_key = cfg.get(f"{key}_env")
    if env_key and os.getenv(env_key) not in (None, ""):
        return os.environ[env_key]
    return cfg.get(key, default)


def parse_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "t", "yes", "y", "on"}


def load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)


def load_config(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as handle:
        config = json.load(handle)
    if "tables" not in config or not isinstance(config["tables"], list):
        raise PipelineError("Config must contain a tables list.")
    return config


def setup_logging(log_dir: Path, level: str) -> Path:
    log_dir.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    log_file = log_dir / f"medhub_pipeline_{stamp}.log"

    root = logging.getLogger()
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    root.handlers.clear()

    formatter = logging.Formatter(LOG_FORMAT)
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(formatter)
    file_handler = logging.FileHandler(log_file, encoding="utf-8")
    file_handler.setFormatter(formatter)

    root.addHandler(console)
    root.addHandler(file_handler)
    return log_file


def require_pyodbc() -> None:
    if pyodbc is None:
        raise PipelineError(
            "pyodbc is not installed. Install dependencies with: "
            "python -m pip install -r requirements.txt"
        )


def build_connection_string(cfg: dict[str, Any], role: str) -> str:
    direct_env = cfg.get("connection_string_env")
    if direct_env and os.getenv(direct_env):
        return os.environ[direct_env]

    driver = env_value(cfg, "driver")
    server = env_value(cfg, "server")
    database = env_value(cfg, "database")
    auth = str(env_value(cfg, "auth", "trusted")).lower()
    encrypt = "yes" if parse_bool(env_value(cfg, "encrypt", "yes"), True) else "no"
    trust_cert = (
        "yes"
        if parse_bool(env_value(cfg, "trust_server_certificate", "yes"), True)
        else "no"
    )

    if not driver or not server or not database:
        raise PipelineError(f"{role} connection is missing driver, server, or database.")

    parts = [
        f"DRIVER={{{driver}}}",
        f"SERVER={server}",
        f"DATABASE={database}",
        f"Encrypt={encrypt}",
        f"TrustServerCertificate={trust_cert}",
        "Connection Timeout=30",
    ]

    if auth == "sql":
        user = env_value(cfg, "user")
        password_env = cfg.get("password_env")
        password = os.getenv(password_env, "") if password_env else cfg.get("password")
        if not user or not password:
            env_msg = f" in {password_env}" if password_env else ""
            raise PipelineError(f"{role} SQL auth requires a user and password{env_msg}.")
        parts.extend([f"UID={user}", f"PWD={password}"])
    elif auth in {"trusted", "windows", "integrated"}:
        parts.append("Trusted_Connection=yes")
    elif auth == "active_directory_integrated":
        parts.append("Authentication=ActiveDirectoryIntegrated")
    else:
        raise PipelineError(
            f"Unsupported {role} auth '{auth}'. Use sql, trusted, or "
            "active_directory_integrated, or provide a full connection string env var."
        )

    return ";".join(parts)


def connect(cfg: dict[str, Any], role: str, autocommit: bool):
    require_pyodbc()
    conn = pyodbc.connect(build_connection_string(cfg, role), autocommit=autocommit)
    conn.timeout = 0
    return conn


def fetch_one(conn, sql: str, params: Iterable[Any] = ()) -> Any:
    cur = conn.cursor()
    cur.execute(sql, tuple(params))
    row = cur.fetchone()
    return row[0] if row else None


def object_type(conn, schema: str, name: str) -> str | None:
    return fetch_one(
        conn,
        """
        SELECT o.type_desc
        FROM sys.objects AS o
        INNER JOIN sys.schemas AS s ON s.schema_id = o.schema_id
        WHERE s.name = ? AND o.name = ?
        """,
        (schema, name),
    )


def get_columns(conn, schema: str, name: str) -> list[dict[str, Any]]:
    cur = conn.cursor()
    cur.execute(
        """
        SELECT
            c.name,
            c.column_id,
            typ.name AS type_name,
            c.max_length,
            c.precision,
            c.scale,
            c.collation_name,
            c.is_nullable,
            c.is_identity,
            c.is_computed
        FROM sys.columns AS c
        INNER JOIN sys.objects AS o ON o.object_id = c.object_id
        INNER JOIN sys.schemas AS s ON s.schema_id = o.schema_id
        INNER JOIN sys.types AS typ ON typ.user_type_id = c.user_type_id
        WHERE s.name = ? AND o.name = ?
        ORDER BY c.column_id
        """,
        (schema, name),
    )
    return [
        {
            "name": row.name,
            "column_id": row.column_id,
            "type_name": row.type_name,
            "max_length": row.max_length,
            "precision": row.precision,
            "scale": row.scale,
            "collation_name": row.collation_name,
            "is_nullable": bool(row.is_nullable),
            "is_identity": bool(row.is_identity),
            "is_computed": bool(row.is_computed),
        }
        for row in cur.fetchall()
    ]


def lower_map(columns: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {col["name"].lower(): col for col in columns}


def resolve_column(columns: list[dict[str, Any]], name: str, context: str) -> dict[str, Any]:
    match = lower_map(columns).get(name.lower())
    if not match:
        raise PipelineError(f"{context} is missing required column '{name}'.")
    return match


def is_rowversion(col: dict[str, Any]) -> bool:
    return col["type_name"].lower() in {"timestamp", "rowversion"}


def target_insert_columns(
    source_columns: list[dict[str, Any]], target_columns: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], list[str]]:
    source_by_lower = lower_map(source_columns)
    selected: list[dict[str, Any]] = []
    skipped_target: list[str] = []

    for col in target_columns:
        col_lc = col["name"].lower()
        if col["is_computed"] or is_rowversion(col):
            skipped_target.append(col["name"])
            continue
        if col_lc in source_by_lower:
            source_col = dict(source_by_lower[col_lc])
            source_col["target_name"] = col["name"]
            source_col["target_meta"] = col
            selected.append(source_col)
        else:
            skipped_target.append(col["name"])

    return selected, skipped_target


def type_declaration(col: dict[str, Any]) -> str:
    type_name = col["type_name"].lower()
    if type_name in {"varchar", "char", "varbinary", "binary"}:
        length = "MAX" if col["max_length"] == -1 else str(col["max_length"])
        decl = f"{type_name}({length})"
    elif type_name in {"nvarchar", "nchar"}:
        length = "MAX" if col["max_length"] == -1 else str(col["max_length"] // 2)
        decl = f"{type_name}({length})"
    elif type_name in {"decimal", "numeric"}:
        decl = f"{type_name}({col['precision']},{col['scale']})"
    elif type_name in {"datetime2", "datetimeoffset", "time"}:
        decl = f"{type_name}({col['scale']})"
    elif type_name == "float" and col.get("precision"):
        decl = f"float({col['precision']})"
    else:
        decl = type_name

    if col.get("collation_name") and type_name in {
        "varchar",
        "char",
        "nvarchar",
        "nchar",
        "text",
        "ntext",
    }:
        decl = f"{decl} COLLATE {col['collation_name']}"
    return decl


def parse_watermark(value: Any, cursor_type: str | None) -> Any:
    if value in (None, ""):
        return None
    kind = (cursor_type or "string").lower()
    if kind in {"int", "integer", "bigint", "smallint", "tinyint"}:
        if isinstance(value, str):
            value = value.strip().strip('"').replace(",", "")
        return int(value)
    if kind in {"decimal", "numeric"}:
        return decimal.Decimal(str(value))
    if kind == "date":
        if isinstance(value, dt.datetime):
            return value.date()
        if isinstance(value, dt.date):
            return value
        return dt.date.fromisoformat(str(value)[:10])
    if kind in {"datetime", "datetime2", "smalldatetime"}:
        if isinstance(value, dt.datetime):
            return value
        if isinstance(value, dt.date):
            return dt.datetime.combine(value, dt.time.min)
        text = str(value).replace("Z", "+00:00")
        parsed = dt.datetime.fromisoformat(text)
        return parsed.replace(tzinfo=None)
    return str(value)


def format_watermark(value: Any, cursor_type: str | None) -> str | None:
    if value is None:
        return None
    kind = (cursor_type or "string").lower()
    if kind == "date":
        if isinstance(value, dt.datetime):
            return value.date().isoformat()
        if isinstance(value, dt.date):
            return value.isoformat()
    if kind in {"datetime", "datetime2", "smalldatetime"} and isinstance(value, dt.date):
        if not isinstance(value, dt.datetime):
            value = dt.datetime.combine(value, dt.time.min)
    if isinstance(value, dt.datetime):
        return value.isoformat(sep=" ", timespec="microseconds")
    if isinstance(value, dt.date):
        return value.isoformat()
    if kind in {"decimal", "numeric"}:
        return format(value, "f")
    return str(value)


def watermark_qname(config: dict[str, Any]) -> str:
    wm = config["watermark_table"]
    return qname(wm.get("schema", "dbo"), wm.get("name", "pipeline_watermark"))


def ensure_watermark_table(conn, config: dict[str, Any]) -> None:
    wm = config["watermark_table"]
    schema = wm.get("schema", "dbo")
    table = wm.get("name", "pipeline_watermark")
    sql = f"""
    IF OBJECT_ID(N'{qname(schema, table)}', N'U') IS NULL
    BEGIN
        CREATE TABLE {qname(schema, table)} (
            table_name sysname NOT NULL CONSTRAINT PK_{table} PRIMARY KEY,
            source_view sysname NOT NULL,
            target_table sysname NOT NULL,
            cursor_column sysname NOT NULL,
            cursor_type varchar(30) NOT NULL,
            watermark_value nvarchar(100) NULL,
            last_success_utc datetime2(7) NULL,
            last_row_count bigint NOT NULL CONSTRAINT DF_{table}_last_row_count DEFAULT (0),
            last_run_id uniqueidentifier NULL,
            updated_at_utc datetime2(7) NOT NULL CONSTRAINT DF_{table}_updated_at DEFAULT SYSUTCDATETIME()
        );
    END
    """
    conn.cursor().execute(sql)
    register_delta_tables(conn, config)
    conn.commit()


def register_delta_tables(conn, config: dict[str, Any]) -> None:
    """Register configured delta tables without advancing existing watermarks."""
    sql = f"""
    MERGE {watermark_qname(config)} AS tgt
    USING (
        SELECT
            CAST(? AS sysname) AS table_name,
            CAST(? AS sysname) AS source_view,
            CAST(? AS sysname) AS target_table,
            CAST(? AS sysname) AS cursor_column,
            CAST(? AS varchar(30)) AS cursor_type,
            CAST(? AS nvarchar(100)) AS watermark_value
    ) AS src
    ON tgt.table_name = src.table_name
    WHEN MATCHED THEN UPDATE SET
        source_view = src.source_view,
        target_table = src.target_table,
        cursor_column = src.cursor_column,
        cursor_type = src.cursor_type
    WHEN NOT MATCHED THEN INSERT (
        table_name,
        source_view,
        target_table,
        cursor_column,
        cursor_type,
        watermark_value
    ) VALUES (
        src.table_name,
        src.source_view,
        src.target_table,
        src.cursor_column,
        src.cursor_type,
        src.watermark_value
    );
    """
    cur = conn.cursor()
    for table_cfg in config["tables"]:
        if table_cfg.get("load_type") != "delta":
            continue
        initial = format_watermark(
            parse_watermark(
                table_cfg.get("initial_watermark"), table_cfg.get("cursor_type")
            ),
            table_cfg.get("cursor_type"),
        )
        if initial is None:
            raise PipelineError(
                f"Delta table '{table_cfg['name']}' requires initial_watermark."
            )
        cur.execute(
            sql,
            (
                table_cfg["name"],
                table_cfg["source_view"],
                table_cfg["target_table"],
                table_cfg["cursor_column"],
                table_cfg["cursor_type"],
                initial,
            ),
        )


def watermark_table_exists(conn, config: dict[str, Any]) -> bool:
    wm = config["watermark_table"]
    return (
        object_type(
            conn,
            wm.get("schema", "dbo"),
            wm.get("name", "pipeline_watermark"),
        )
        == "USER_TABLE"
    )


def get_watermark(conn, config: dict[str, Any], table_cfg: dict[str, Any]) -> Any:
    if not watermark_table_exists(conn, config):
        return None
    value = fetch_one(
        conn,
        f"SELECT watermark_value FROM {watermark_qname(config)} WHERE table_name = ?",
        (table_cfg["name"],),
    )
    if value in (None, ""):
        return None
    return parse_watermark(value, table_cfg.get("cursor_type"))


def update_watermark(
    conn,
    config: dict[str, Any],
    table_cfg: dict[str, Any],
    watermark: Any,
    row_count: int,
    run_id: str,
) -> None:
    cursor_column = table_cfg.get("cursor_column") or ""
    cursor_type = table_cfg.get("cursor_type") or ""
    formatted = format_watermark(watermark, cursor_type)
    cur = conn.cursor()
    cur.execute(
        f"""
        MERGE {watermark_qname(config)} AS tgt
        USING (
            SELECT
                CAST(? AS sysname) AS table_name,
                CAST(? AS sysname) AS source_view,
                CAST(? AS sysname) AS target_table,
                CAST(? AS sysname) AS cursor_column,
                CAST(? AS varchar(30)) AS cursor_type,
                CAST(? AS nvarchar(100)) AS watermark_value,
                CAST(? AS bigint) AS last_row_count,
                CAST(? AS uniqueidentifier) AS last_run_id
        ) AS src
        ON tgt.table_name = src.table_name
        WHEN MATCHED THEN UPDATE SET
            source_view = src.source_view,
            target_table = src.target_table,
            cursor_column = src.cursor_column,
            cursor_type = src.cursor_type,
            watermark_value = src.watermark_value,
            last_success_utc = SYSUTCDATETIME(),
            last_row_count = src.last_row_count,
            last_run_id = src.last_run_id,
            updated_at_utc = SYSUTCDATETIME()
        WHEN NOT MATCHED THEN INSERT (
            table_name,
            source_view,
            target_table,
            cursor_column,
            cursor_type,
            watermark_value,
            last_success_utc,
            last_row_count,
            last_run_id,
            updated_at_utc
        ) VALUES (
            src.table_name,
            src.source_view,
            src.target_table,
            src.cursor_column,
            src.cursor_type,
            src.watermark_value,
            SYSUTCDATETIME(),
            src.last_row_count,
            src.last_run_id,
            SYSUTCDATETIME()
        );
        """,
        (
            table_cfg["name"],
            table_cfg["source_view"],
            table_cfg["target_table"],
            cursor_column,
            cursor_type,
            formatted,
            row_count,
            run_id,
        ),
    )


def cursor_sql_expression(table_cfg: dict[str, Any]) -> str:
    cursor_col = table_cfg.get("cursor_column")
    if not cursor_col:
        raise PipelineError("Missing cursor_column.")
    return table_cfg.get("cursor_expression") or qident(cursor_col)


def source_where_clause(
    table_cfg: dict[str, Any], watermark: Any | None
) -> tuple[str, list[Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    source_filter = table_cfg.get("source_filter")
    if source_filter:
        clauses.append(f"({source_filter})")
    cursor_col = table_cfg.get("cursor_column")
    if table_cfg.get("load_type") == "delta" and cursor_col:
        clauses.append(f"{cursor_sql_expression(table_cfg)} > ?")
        params.append(watermark)
    if not clauses:
        return "", []
    return " WHERE " + " AND ".join(clauses), params


def target_filter_clause(table_cfg: dict[str, Any]) -> str:
    source_filter = table_cfg.get("source_filter")
    return f" WHERE ({source_filter})" if source_filter else ""


def count_rows(conn, schema: str, name: str, where_sql: str = "", params: Iterable[Any] = ()) -> int:
    value = fetch_one(
        conn,
        f"SELECT COUNT_BIG(1) FROM {qname(schema, name)}{where_sql}",
        params,
    )
    return int(value or 0)


def validate_table_mapping(
    source_conn,
    target_conn,
    table_cfg: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[str]]:
    source_type = object_type(
        source_conn, table_cfg["source_schema"], table_cfg["source_view"]
    )
    if source_type != "VIEW":
        raise PipelineError(
            f"Source {qname(table_cfg['source_schema'], table_cfg['source_view'])} "
            f"is not a view; found {source_type or 'missing'}."
        )

    target_type = object_type(
        target_conn, table_cfg["target_schema"], table_cfg["target_table"]
    )
    if target_type != "USER_TABLE":
        raise PipelineError(
            f"Target {qname(table_cfg['target_schema'], table_cfg['target_table'])} "
            f"is not a table; found {target_type or 'missing'}."
        )

    source_cols = get_columns(source_conn, table_cfg["source_schema"], table_cfg["source_view"])
    target_cols = get_columns(target_conn, table_cfg["target_schema"], table_cfg["target_table"])
    insert_cols, skipped_target = target_insert_columns(source_cols, target_cols)
    if not insert_cols:
        raise PipelineError("No writable target columns match source columns.")
    if table_cfg.get("refresh_group") == "pc":
        mapped = {col["name"] for col in insert_cols}
        missing = [col["name"] for col in source_cols if col["name"] not in mapped]
        if missing:
            raise PipelineError(f"Target has no writable column for: {', '.join(missing)}.")

    pk = table_cfg.get("primary_key")
    if table_cfg.get("load_type") in {"delta", "filtered_upsert", "snapshot_delta"}:
        if not pk:
            raise PipelineError(f"{table_cfg['load_type']} load requires primary_key.")
    if table_cfg.get("load_type") == "delta":
        if not table_cfg.get("cursor_column"):
            raise PipelineError("Delta load requires cursor_column.")
        resolve_column(source_cols, pk, "source")
        resolve_column(target_cols, pk, "target")
        resolve_column(source_cols, table_cfg["cursor_column"], "source")
        resolve_column(target_cols, table_cfg["cursor_column"], "target")

    if pk:
        resolve_column(source_cols, pk, "source")
        resolve_column(target_cols, pk, "target")

    insert_names = {col["target_name"].lower() for col in insert_cols}
    required = [table_cfg.get("primary_key"), table_cfg.get("cursor_column")]
    for required_col in [item for item in required if item]:
        if required_col.lower() not in insert_names:
            raise PipelineError(
                f"Required column '{required_col}' cannot be inserted or staged."
            )

    return insert_cols, skipped_target


def create_stage_table(conn, stage_table: str, insert_cols: list[dict[str, Any]]) -> None:
    column_defs = []
    for source_col in insert_cols:
        target_col = source_col["target_meta"]
        column_defs.append(
            f"{qident(source_col['target_name'])} {type_declaration(target_col)} NULL"
        )
    conn.cursor().execute(
        f"""
        IF OBJECT_ID('tempdb..{stage_table}') IS NOT NULL
            DROP TABLE {stage_table};
        CREATE TABLE {stage_table} ({', '.join(column_defs)});
        """
    )


def drop_stage_table(conn, stage_table: str) -> None:
    conn.cursor().execute(
        f"""
        IF OBJECT_ID('tempdb..{stage_table}') IS NOT NULL
            DROP TABLE {stage_table};
        """
    )


def truncate_stage(conn, stage_table: str) -> None:
    conn.cursor().execute(f"TRUNCATE TABLE {stage_table};")


def should_use_fast_executemany(dest_table: str, insert_cols: list[dict[str, Any]]) -> bool:
    if dest_table.startswith("#"):
        return False
    lob_types = {"text", "ntext", "image", "xml"}
    for col in insert_cols:
        target_meta = col["target_meta"]
        if target_meta["type_name"].lower() in lob_types or target_meta["max_length"] == -1:
            return False
    return True


def insert_batch(conn, dest_table: str, insert_cols: list[dict[str, Any]], rows: list[Any]) -> int:
    if not rows:
        return 0
    col_sql = ", ".join(qident(col["target_name"]) for col in insert_cols)
    placeholders = ", ".join("?" for _ in insert_cols)
    sql = f"INSERT INTO {dest_table} ({col_sql}) VALUES ({placeholders})"
    cur = conn.cursor()
    cur.fast_executemany = should_use_fast_executemany(dest_table, insert_cols)
    cur.executemany(sql, [tuple(row) for row in rows])
    return len(rows)


def set_identity_insert(
    conn, target_table: str, insert_cols: list[dict[str, Any]], enabled: bool
) -> None:
    has_identity = any(col["target_meta"]["is_identity"] for col in insert_cols)
    if has_identity:
        state = "ON" if enabled else "OFF"
        conn.cursor().execute(f"SET IDENTITY_INSERT {target_table} {state};")


def source_select_sql(
    table_cfg: dict[str, Any],
    insert_cols: list[dict[str, Any]],
    where_sql: str,
) -> str:
    select_cols = ", ".join(qident(col["name"]) for col in insert_cols)
    sql = (
        f"SELECT {select_cols} "
        f"FROM {qname(table_cfg['source_schema'], table_cfg['source_view'])}"
        f"{where_sql}"
    )
    if table_cfg.get("load_type") == "delta":
        order_cols = [cursor_sql_expression(table_cfg)]
        pk = table_cfg.get("primary_key")
        if pk and pk.lower() != table_cfg["cursor_column"].lower():
            order_cols.append(qident(pk))
        sql += " ORDER BY " + ", ".join(order_cols)
    return sql


def merge_stage(
    conn,
    table_cfg: dict[str, Any],
    stage_table: str,
    insert_cols: list[dict[str, Any]],
) -> int:
    target_table = qname(table_cfg["target_schema"], table_cfg["target_table"])
    pk = table_cfg["primary_key"]
    pk_col = next(col for col in insert_cols if col["target_name"].lower() == pk.lower())

    update_cols = [
        col
        for col in insert_cols
        if col["target_name"].lower() != pk.lower()
        and not col["target_meta"]["is_identity"]
        and not col["target_meta"]["is_computed"]
        and not is_rowversion(col["target_meta"])
    ]
    update_sql = ""
    if update_cols:
        assignments = ", ".join(
            f"tgt.{qident(col['target_name'])} = src.{qident(col['target_name'])}"
            for col in update_cols
        )
        update_sql = f"WHEN MATCHED THEN UPDATE SET {assignments}"

    insert_col_sql = ", ".join(qident(col["target_name"]) for col in insert_cols)
    values_sql = ", ".join(f"src.{qident(col['target_name'])}" for col in insert_cols)

    sql = f"""
    SET NOCOUNT ON;
    MERGE {target_table} WITH (HOLDLOCK) AS tgt
    USING {stage_table} AS src
    ON tgt.{qident(pk_col['target_name'])} = src.{qident(pk_col['target_name'])}
    {update_sql}
    WHEN NOT MATCHED BY TARGET THEN INSERT ({insert_col_sql})
    VALUES ({values_sql});
    SELECT @@ROWCOUNT AS affected_rows;
    """
    cur = conn.cursor()
    cur.execute(sql)
    row = cur.fetchone()
    return int(row[0] if row else 0)


def max_cursor_from_rows(
    rows: list[Any],
    insert_cols: list[dict[str, Any]],
    cursor_column: str,
    cursor_type: str | None,
    current: Any,
) -> Any:
    cursor_index = next(
        index
        for index, col in enumerate(insert_cols)
        if col["target_name"].lower() == cursor_column.lower()
    )
    max_value = current
    for row in rows:
        value = parse_watermark(row[cursor_index], cursor_type)
        if value is not None and (max_value is None or value > max_value):
            max_value = value
    return max_value


def run_full_load(
    source_conn,
    target_conn,
    table_cfg: dict[str, Any],
    insert_cols: list[dict[str, Any]],
    batch_size: int,
) -> dict[str, Any]:
    target_table = qname(table_cfg["target_schema"], table_cfg["target_table"])
    where_sql, params = source_where_clause(table_cfg, None)
    sql = source_select_sql(table_cfg, insert_cols, where_sql)
    extracted = 0
    inserted = 0

    source_cur = source_conn.cursor()
    source_cur.execute(sql, tuple(params))
    target_cur = target_conn.cursor()
    target_cur.execute(f"TRUNCATE TABLE {target_table};")

    identity_on = False
    try:
        set_identity_insert(target_conn, target_table, insert_cols, True)
        identity_on = True
        while True:
            rows = source_cur.fetchmany(batch_size)
            if not rows:
                break
            extracted += len(rows)
            inserted += insert_batch(target_conn, target_table, insert_cols, rows)
    finally:
        if identity_on:
            set_identity_insert(target_conn, target_table, insert_cols, False)

    return {"extracted": extracted, "inserted": inserted}


def prepare_pc_log_window(source_conn) -> None:
    with closing(source_conn.cursor()) as cur:
        first_day, last_day = cur.execute(
            """
            SELECT DATEADD(year, -5, today), today
            FROM (VALUES (CONVERT(date, SYSDATETIME()))) AS run_date(today)
            """
        ).fetchone()
        cur.execute(
            """
            CREATE TABLE #medhub_pc_log_window (log_id bigint NOT NULL PRIMARY KEY)
            """
        )
        cur.execute(
            """
            INSERT INTO #medhub_pc_log_window (log_id)
            SELECT TRY_CONVERT(bigint, CASE WHEN LEFT(logID, 1) = '"'
                THEN STUFF(logID, 1, 1, '') ELSE logID END)
            FROM rad.vw_pc_logs
            WHERE TRY_CONVERT(date, procedure_date, 126) BETWEEN ? AND ?
            """,
            (first_day, last_day),
        )
    logging.info("MedHub PC procedure date window: %s through %s", first_day, last_day)


def reconcile_pc_snapshot(
    conn, table_cfg: dict[str, Any], stage: str, insert_cols: list[dict[str, Any]]
) -> dict[str, int]:
    target = qname(table_cfg["target_schema"], table_cfg["target_table"])
    key = qident(table_cfg["primary_key"])
    key_match = f"src.{key} = tgt.{key}"
    columns = ", ".join(qident(col["target_name"]) for col in insert_cols)
    source_columns = ", ".join(f"src.{qident(col['target_name'])}" for col in insert_cols)
    update_cols = [
        col for col in insert_cols
        if col["target_name"].lower() != table_cfg["primary_key"].lower()
        and not col["target_meta"]["is_identity"]
    ]

    def comparison(alias: str) -> str:
        expressions = []
        for col in update_cols:
            value = f"{alias}.{qident(col['target_name'])}"
            kind = col["target_meta"]["type_name"].lower()
            # EXCEPT compares NULLs and cannot compare the legacy LOB types directly.
            if kind in {"text", "ntext", "xml"}:
                value = f"CONVERT({'varchar' if kind == 'text' else 'nvarchar'}(max), {value})"
            # Use byte comparisons so character case and trailing spaces count as changes.
            if kind in {"char", "varchar", "nchar", "nvarchar", "text", "ntext", "xml", "image"}:
                expressions.append(f"CONVERT(varbinary(max), {value})")
            else:
                expressions.append(value)
        return ", ".join(expressions)

    deleted = fetch_one(
        conn,
        f"""
        SET NOCOUNT ON;
        DELETE tgt FROM {target} AS tgt WITH (TABLOCKX)
        WHERE NOT EXISTS (SELECT 1 FROM {stage} AS src WHERE {key_match});
        SELECT ROWCOUNT_BIG();
        """,
    )
    updated = 0
    if update_cols:
        assignments = ", ".join(
            f"{qident(col['target_name'])} = src.{qident(col['target_name'])}"
            for col in update_cols
        )
        updated = fetch_one(
            conn,
            f"""
            SET NOCOUNT ON;
            UPDATE tgt SET {assignments}
            FROM {target} AS tgt JOIN {stage} AS src ON {key_match}
            WHERE EXISTS (SELECT {comparison('src')} EXCEPT SELECT {comparison('tgt')});
            SELECT ROWCOUNT_BIG();
            """,
        )
    set_identity_insert(conn, target, insert_cols, True)
    try:
        inserted = fetch_one(
            conn,
            f"""
            SET NOCOUNT ON;
            INSERT INTO {target} ({columns})
            SELECT {source_columns} FROM {stage} AS src
            WHERE NOT EXISTS (SELECT 1 FROM {target} AS tgt WHERE {key_match});
            SELECT ROWCOUNT_BIG();
            """,
        )
    finally:
        set_identity_insert(conn, target, insert_cols, False)
    return {"inserted": inserted, "updated": updated, "deleted": deleted}


def run_pc_refresh(
    source_conn, target_conn, tables: list[dict[str, Any]], batch_size: int
) -> None:
    staged = []
    for index, table_cfg in enumerate(tables):
        table_name = table_cfg["name"]
        logging.info("%s: staging %s", table_name, table_cfg["load_type"])
        insert_cols, skipped = validate_table_mapping(source_conn, target_conn, table_cfg)
        if skipped:
            logging.info("%s: unmapped target columns: %s", table_name, skipped)
        stage = f"#medhub_pc_stage_{index}"
        create_stage_table(target_conn, stage, insert_cols)

        where_sql, params = source_where_clause(table_cfg, None)
        sql = source_select_sql(table_cfg, insert_cols, where_sql)
        extracted = 0
        with closing(source_conn.cursor()) as cur:
            cur.execute(sql, tuple(params))
            while rows := cur.fetchmany(batch_size):
                extracted += insert_batch(target_conn, stage, insert_cols, rows)

        key = table_cfg.get("primary_key")
        distinct_keys = f", COUNT_BIG(DISTINCT {qident(key)})" if key else ""
        with closing(target_conn.cursor()) as cur:
            counts = cur.execute(f"SELECT COUNT_BIG(*){distinct_keys} FROM {stage}").fetchone()
        if counts[0] != extracted:
            raise PipelineError(f"{table_name}: staging row count differs from extracted count.")
        if key and counts[1] != extracted:
            raise PipelineError(f"{table_name}: staged {key} contains duplicates or NULLs.")
        staged.append((table_cfg, stage, insert_cols, extracted))

    parent_stage = next(
        (stage for table_cfg, stage, _, _ in staged if table_cfg["source_view"] == "vw_pc_logs"),
        None,
    )
    if parent_stage:
        for table_cfg, stage, _, _ in staged:
            if table_cfg["source_view"] not in {"vw_pc_logs_procedures", "vw_pc_logs_diagnosis"}:
                continue
            if fetch_one(
                target_conn,
                f"""
                SELECT TOP (1) 1
                FROM {stage} AS child
                WHERE NOT EXISTS (
                    SELECT 1
                    FROM {parent_stage} AS parent
                    WHERE TRY_CONVERT(bigint, CASE WHEN LEFT(parent.logID, 1) = '"'
                        THEN STUFF(parent.logID, 1, 1, '') ELSE parent.logID END)
                        = TRY_CONVERT(bigint, child.logID)
                )
                """,
            ):
                raise PipelineError(f"{table_cfg['name']}: staging contains a row without a parent.")

    published = []
    for table_cfg, stage, insert_cols, extracted in staged:
        target = qname(table_cfg["target_schema"], table_cfg["target_table"])
        if table_cfg["load_type"] == "snapshot_delta":
            changes = reconcile_pc_snapshot(target_conn, table_cfg, stage, insert_cols)
        else:
            columns = ", ".join(qident(col["target_name"]) for col in insert_cols)
            with closing(target_conn.cursor()) as cur:
                cur.execute(f"TRUNCATE TABLE {target};")
                set_identity_insert(target_conn, target, insert_cols, True)
                try:
                    cur.execute(f"INSERT INTO {target} ({columns}) SELECT {columns} FROM {stage};")
                finally:
                    set_identity_insert(target_conn, target, insert_cols, False)
            changes = {"inserted": extracted}
        if count_rows(target_conn, table_cfg["target_schema"], table_cfg["target_table"]) != extracted:
            raise PipelineError(f"{target}: destination row count differs from staged count.")
        drop_stage_table(target_conn, stage)
        published.append((table_cfg, extracted, changes))

    target_conn.commit()
    for table_cfg, extracted, changes in published:
        if table_cfg["load_type"] == "snapshot_delta":
            logging.info(
                "%s: snapshot delta extracted=%s inserted=%s updated=%s deleted=%s",
                table_cfg["name"], extracted, changes["inserted"], changes["updated"], changes["deleted"],
            )
        else:
            logging.info("%s: full reload extracted=%s inserted=%s", table_cfg["name"], extracted, extracted)


def run_filtered_upsert_load(
    source_conn,
    target_conn,
    table_cfg: dict[str, Any],
    insert_cols: list[dict[str, Any]],
    batch_size: int,
) -> dict[str, Any]:
    where_sql, params = source_where_clause(table_cfg, None)
    sql = source_select_sql(table_cfg, insert_cols, where_sql)
    stage_table = "#medhub_stage"
    extracted = 0
    affected = 0
    target_table = qname(table_cfg["target_schema"], table_cfg["target_table"])

    source_cur = source_conn.cursor()
    source_cur.execute(sql, tuple(params))
    create_stage_table(target_conn, stage_table, insert_cols)

    identity_on = False
    try:
        set_identity_insert(target_conn, target_table, insert_cols, True)
        identity_on = True
        while True:
            rows = source_cur.fetchmany(batch_size)
            if not rows:
                break
            extracted += len(rows)
            insert_batch(target_conn, stage_table, insert_cols, rows)
            affected += merge_stage(target_conn, table_cfg, stage_table, insert_cols)
            truncate_stage(target_conn, stage_table)
    finally:
        if identity_on:
            set_identity_insert(target_conn, target_table, insert_cols, False)
        drop_stage_table(target_conn, stage_table)

    return {"extracted": extracted, "upserted": affected}


def run_delta_load(
    source_conn,
    target_conn,
    config: dict[str, Any],
    table_cfg: dict[str, Any],
    insert_cols: list[dict[str, Any]],
    batch_size: int,
    run_id: str,
) -> dict[str, Any]:
    stored_watermark = get_watermark(target_conn, config, table_cfg)
    initial = parse_watermark(
        table_cfg.get("initial_watermark"), table_cfg.get("cursor_type")
    )
    before = stored_watermark if stored_watermark is not None else initial
    if before is None:
        raise PipelineError("Delta table has no stored or initial watermark.")

    where_sql, params = source_where_clause(table_cfg, before)
    sql = source_select_sql(table_cfg, insert_cols, where_sql)
    stage_table = "#medhub_stage"
    extracted = 0
    affected = 0
    max_seen = before
    target_table = qname(table_cfg["target_schema"], table_cfg["target_table"])

    source_cur = source_conn.cursor()
    source_cur.execute(sql, tuple(params))
    create_stage_table(target_conn, stage_table, insert_cols)

    identity_on = False
    try:
        set_identity_insert(target_conn, target_table, insert_cols, True)
        identity_on = True
        while True:
            rows = source_cur.fetchmany(batch_size)
            if not rows:
                break
            extracted += len(rows)
            max_seen = max_cursor_from_rows(
                rows,
                insert_cols,
                table_cfg["cursor_column"],
                table_cfg.get("cursor_type"),
                max_seen,
            )
            insert_batch(target_conn, stage_table, insert_cols, rows)
            affected += merge_stage(target_conn, table_cfg, stage_table, insert_cols)
            truncate_stage(target_conn, stage_table)
    finally:
        if identity_on:
            set_identity_insert(target_conn, target_table, insert_cols, False)
        drop_stage_table(target_conn, stage_table)

    update_watermark(target_conn, config, table_cfg, max_seen, extracted, run_id)
    return {
        "extracted": extracted,
        "upserted": affected,
        "watermark_before": before,
        "watermark_after": max_seen,
    }


def dry_run_table(source_conn, target_conn, config: dict[str, Any], table_cfg: dict[str, Any]) -> None:
    insert_cols, skipped_target = validate_table_mapping(source_conn, target_conn, table_cfg)
    if skipped_target:
        logging.info(
            "%s: target columns not loaded from source: %s",
            table_cfg["name"],
            ", ".join(skipped_target),
        )

    if table_cfg["load_type"] == "delta":
        stored = get_watermark(target_conn, config, table_cfg)
        initial = parse_watermark(
            table_cfg.get("initial_watermark"), table_cfg.get("cursor_type")
        )
        watermark = stored if stored is not None else initial
        where_sql, params = source_where_clause(table_cfg, watermark)
        source_count = count_rows(
            source_conn, table_cfg["source_schema"], table_cfg["source_view"], where_sql, params
        )
        target_count = count_rows(
            target_conn, table_cfg["target_schema"], table_cfg["target_table"]
        )
        logging.info(
            "%s: DRY RUN delta source rows=%s target rows=%s watermark=%s cursor=%s",
            table_cfg["name"],
            source_count,
            target_count,
            format_watermark(watermark, table_cfg.get("cursor_type")),
            table_cfg["cursor_column"],
        )
    elif table_cfg["load_type"] == "filtered_upsert":
        where_sql, params = source_where_clause(table_cfg, None)
        source_count = count_rows(
            source_conn, table_cfg["source_schema"], table_cfg["source_view"], where_sql, params
        )
        target_total_count = count_rows(
            target_conn, table_cfg["target_schema"], table_cfg["target_table"]
        )
        target_filtered_count = count_rows(
            target_conn, table_cfg["target_schema"], table_cfg["target_table"], where_sql, params
        )
        logging.info(
            "%s: DRY RUN filtered_upsert source rows=%s target filtered rows=%s target total rows=%s filter=%s",
            table_cfg["name"],
            source_count,
            target_filtered_count,
            target_total_count,
            table_cfg.get("source_filter") or "none",
        )
    else:
        where_sql, params = source_where_clause(table_cfg, None)
        source_count = count_rows(
            source_conn, table_cfg["source_schema"], table_cfg["source_view"], where_sql, params
        )
        target_count = count_rows(
            target_conn, table_cfg["target_schema"], table_cfg["target_table"]
        )
        logging.info(
            "%s: DRY RUN %s source rows=%s target rows=%s filter=%s",
            table_cfg["name"],
            table_cfg["load_type"],
            source_count,
            target_count,
            table_cfg.get("source_filter") or "none",
        )

    logging.info(
        "%s: validated %s writable columns",
        table_cfg["name"],
        len(insert_cols),
    )


def seed_watermark_from_target(
    source_conn,
    target_conn,
    config: dict[str, Any],
    table_cfg: dict[str, Any],
    run_id: str,
    dry_run: bool,
) -> None:
    if table_cfg["load_type"] != "delta":
        logging.info("%s: skipping watermark seed for %s load", table_cfg["name"], table_cfg["load_type"])
        return

    validate_table_mapping(source_conn, target_conn, table_cfg)
    max_value = fetch_one(
        target_conn,
        (
            f"SELECT MAX({cursor_sql_expression(table_cfg)}) "
            f"FROM {qname(table_cfg['target_schema'], table_cfg['target_table'])}"
            f"{target_filter_clause(table_cfg)}"
        ),
    )
    if max_value is None:
        max_value = parse_watermark(
            table_cfg.get("initial_watermark"), table_cfg.get("cursor_type")
        )
    else:
        max_value = parse_watermark(max_value, table_cfg.get("cursor_type"))

    target_count = count_rows(
        target_conn, table_cfg["target_schema"], table_cfg["target_table"]
    )
    if dry_run:
        logging.info(
            "%s: DRY RUN would seed watermark=%s from target rows=%s",
            table_cfg["name"],
            format_watermark(max_value, table_cfg.get("cursor_type")),
            target_count,
        )
        return

    update_watermark(target_conn, config, table_cfg, max_value, target_count, run_id)
    target_conn.commit()
    logging.info(
        "%s: seeded watermark=%s from target rows=%s",
        table_cfg["name"],
        format_watermark(max_value, table_cfg.get("cursor_type")),
        target_count,
    )


def run_table(
    source_conn,
    target_conn,
    config: dict[str, Any],
    table_cfg: dict[str, Any],
    batch_size: int,
    run_id: str,
) -> None:
    insert_cols, skipped_target = validate_table_mapping(source_conn, target_conn, table_cfg)
    if skipped_target:
        logging.info(
            "%s: target columns not loaded from source: %s",
            table_cfg["name"],
            ", ".join(skipped_target),
        )

    if table_cfg["load_type"] == "full":
        result = run_full_load(source_conn, target_conn, table_cfg, insert_cols, batch_size)
        target_conn.commit()
        logging.info(
            "%s: full reload extracted=%s inserted=%s",
            table_cfg["name"],
            result["extracted"],
            result["inserted"],
        )
    elif table_cfg["load_type"] == "filtered_upsert":
        result = run_filtered_upsert_load(
            source_conn, target_conn, table_cfg, insert_cols, batch_size
        )
        target_conn.commit()
        logging.info(
            "%s: filtered_upsert extracted=%s upserted=%s filter=%s",
            table_cfg["name"],
            result["extracted"],
            result["upserted"],
            table_cfg.get("source_filter") or "none",
        )
    elif table_cfg["load_type"] == "delta":
        result = run_delta_load(
            source_conn,
            target_conn,
            config,
            table_cfg,
            insert_cols,
            batch_size,
            run_id,
        )
        target_conn.commit()
        logging.info(
            "%s: delta extracted=%s upserted=%s watermark_before=%s watermark_after=%s",
            table_cfg["name"],
            result["extracted"],
            result["upserted"],
            format_watermark(result["watermark_before"], table_cfg.get("cursor_type")),
            format_watermark(result["watermark_after"], table_cfg.get("cursor_type")),
        )
    else:
        raise PipelineError(f"Unsupported load_type '{table_cfg['load_type']}'.")


def selected_tables(config: dict[str, Any], only: list[str] | None) -> list[dict[str, Any]]:
    if not only:
        return config["tables"]
    wanted = {name.lower() for name in only}
    tables = [table for table in config["tables"] if table["name"].lower() in wanted]
    found = {table["name"].lower() for table in tables}
    missing = sorted(wanted - found)
    if missing:
        raise PipelineError(f"Unknown table(s): {', '.join(missing)}")
    return tables


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG,
        help=f"Path to config JSON. Default: {DEFAULT_CONFIG}",
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=Path(".env"),
        help="Optional .env file to load before connecting. Default: .env",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate mappings and report counts without writing to the target.",
    )
    parser.add_argument(
        "--init-control",
        action="store_true",
        help="Create dbo.pipeline_watermark if needed, then exit unless a load is also requested.",
    )
    parser.add_argument(
        "--seed-watermarks-from-target",
        action="store_true",
        help=(
            "Seed delta-table watermarks from current target max cursor values. "
            "Use before the first live load after an existing snapshot."
        ),
    )
    parser.add_argument(
        "--table",
        action="append",
        help="Run one table by config name. Can be supplied more than once.",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        help="Override batch_size from config.",
    )
    parser.add_argument(
        "--log-dir",
        type=Path,
        help="Override logging.directory from config.",
    )
    parser.add_argument(
        "--log-level",
        help="Override logging.level from config.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv or sys.argv[1:])
    try:
        load_dotenv(args.env_file)
        config = load_config(args.config)
        log_cfg = config.get("logging", {})
        log_dir = args.log_dir or Path(log_cfg.get("directory", "logs"))
        log_level = args.log_level or log_cfg.get("level", "INFO")
        log_file = setup_logging(log_dir, log_level)
        logging.info("Log file: %s", log_file)

        batch_size = args.batch_size or int(config.get("batch_size", 5000))
        if batch_size <= 0:
            raise PipelineError("batch-size must be positive.")

        tables = selected_tables(config, args.table)
        run_id = str(uuid.uuid4())
        logging.info("Starting MedHub pipeline run_id=%s dry_run=%s", run_id, args.dry_run)

        source_conn = connect(config["source"], "source", autocommit=True)
        target_conn = connect(config["target"], "target", autocommit=False)
        failures: list[tuple[str, str]] = []

        if args.dry_run:
            if not watermark_table_exists(target_conn, config):
                logging.warning(
                    "Watermark table %s does not exist; dry-run delta counts use initial watermarks.",
                    watermark_qname(config),
                )
        else:
            ensure_watermark_table(target_conn, config)
            if args.init_control and not args.table:
                logging.info("Initialized watermark table %s.", watermark_qname(config))
                source_conn.close()
                target_conn.close()
                return 0

        pc_tables = [table for table in tables if table.get("refresh_group") == "pc"]
        pc_started = False
        for table_cfg in tables:
            table_name = table_cfg["name"]
            try:
                if table_cfg.get("refresh_group") == "pc" and not args.seed_watermarks_from_target:
                    if pc_started:
                        continue
                    pc_started = True
                    table_name = "MedHub PC refresh"
                    if any(table.get("source_filter") for table in pc_tables):
                        prepare_pc_log_window(source_conn)
                    if args.dry_run:
                        for pc_table in pc_tables:
                            table_name = pc_table["name"]
                            dry_run_table(source_conn, target_conn, config, pc_table)
                    else:
                        run_pc_refresh(source_conn, target_conn, pc_tables, batch_size)
                        logging.info("Published %s MedHub PC table(s) in one transaction", len(pc_tables))
                    continue
                logging.info("%s: starting", table_name)
                if args.seed_watermarks_from_target:
                    seed_watermark_from_target(
                        source_conn,
                        target_conn,
                        config,
                        table_cfg,
                        run_id,
                        args.dry_run,
                    )
                elif args.dry_run:
                    dry_run_table(source_conn, target_conn, config, table_cfg)
                else:
                    run_table(source_conn, target_conn, config, table_cfg, batch_size, run_id)
            except Exception as exc:  # noqa: BLE001 - keep remaining tables moving.
                try:
                    target_conn.rollback()
                except Exception:
                    pass
                failures.append((table_name, str(exc)))
                logging.exception("%s: failed", table_name)

        source_conn.close()
        target_conn.close()

        if failures:
            logging.error("Pipeline completed with %s failure(s):", len(failures))
            for table_name, message in failures:
                logging.error("  %s: %s", table_name, message)
            return 1

        logging.info("Pipeline completed successfully for %s table(s).", len(tables))
        return 0
    except Exception as exc:  # noqa: BLE001 - top-level CLI guard.
        logging.exception("Pipeline failed before table processing: %s", exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
