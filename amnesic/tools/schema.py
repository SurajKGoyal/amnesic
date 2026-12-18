"""
db_get_schema, db_list_tables — schema introspection with knowledge merge.

Supports MSSQL, PostgreSQL, MySQL, SQLite.
FQN normalization is driver-specific.
Schema results are cached in the KnowledgeStore and enriched with annotations.
Cached schemas report their age and a `stale` flag so the agent can decide
whether to force_refresh — the cache is never silently refreshed for you.
"""

import logging
import os
from datetime import datetime, timezone

from sqlalchemy import text

from amnesic.config import ConnectionConfig, load_config, resolve_connection
from amnesic.drivers import get_engine, safe_connect
from amnesic.readonly import validate_identifier
from amnesic.store import get_store

_log = logging.getLogger(__name__)
# Bad AMNESIC_SCHEMA_TTL_DAYS values already reported. _resolve_schema_ttl_days
# runs on every db_get_schema call; one warning per value is enough.
_warned_ttl_env_values: set[str] = set()

_DEFAULT_SCHEMA_TTL_DAYS = 30


def _resolve_schema_ttl_days(conn_cfg: ConnectionConfig) -> int:
    """Staleness threshold in days: per-connection override, then env, then 30.

    0 at either level disables staleness reporting entirely.
    """
    if conn_cfg.schema_cache_ttl_days is not None:
        return conn_cfg.schema_cache_ttl_days
    env_raw = os.environ.get("AMNESIC_SCHEMA_TTL_DAYS")
    if env_raw is not None and env_raw.strip() != "":
        try:
            days = int(env_raw)
        except ValueError:
            days = -1
        if days >= 0:
            return days
        # Unreadable global setting: keep serving schemas with the default
        # rather than failing every call over a typo, but say so — the TOML
        # setting rejects the same values with a ConfigError.
        if env_raw in _warned_ttl_env_values:
            return _DEFAULT_SCHEMA_TTL_DAYS
        _warned_ttl_env_values.add(env_raw)
        _log.warning(
            "Ignoring AMNESIC_SCHEMA_TTL_DAYS=%r: expected a whole number of days "
            ">= 0 (0 disables staleness reporting). Using the default of %d days.",
            env_raw, _DEFAULT_SCHEMA_TTL_DAYS,
        )
    return _DEFAULT_SCHEMA_TTL_DAYS


def _parse_cache_stamp(stamp: str) -> datetime | None:
    """Parse a cached_at stamp into an aware UTC datetime.

    Accepts both the current ISO-8601 form (2026-02-14T09:31:02Z) and the
    legacy SQLite datetime('now') form (2026-02-14 09:31:02). Returns None
    for anything unparseable — the caller reports unknown age instead of
    guessing.
    """
    raw = stamp.strip()
    if raw.endswith("Z"):
        raw = raw[:-1]
    raw = raw.replace(" ", "T", 1) if " " in raw and "T" not in raw else raw
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _cache_info(
    cached: bool,
    stamp: str | None,
    ttl_days: int,
) -> dict:
    """Build the cached_at / cache_age_days / stale / hint block for db_get_schema.

    `cached_at` and `cache_age_days` are always present. A fresh fetch is
    written to the cache before its stamp is read back, so they carry the
    current time even when `cached` is false; they are null only when no
    stamp exists (rows cached before the cached_at column, or a table with
    no columns) or, for `cache_age_days`, when the stamp is unparseable.

    `stale` and `hint` appear only when the cache is past the TTL — never as
    `stale: false` — like the column-level `deprecated` flag. A model only
    needs to act on true, and omitting false saves tokens on every fresh call.
    """
    info: dict = {"cached": cached}
    if stamp is None:
        # No stamp (legacy rows predating cached_at, or no columns): report
        # unknown age rather than pretending the cache is fresh.
        info["cached_at"] = None
        info["cache_age_days"] = None
        return info
    parsed = _parse_cache_stamp(stamp)
    if parsed is None:
        info["cached_at"] = stamp
        info["cache_age_days"] = None
        return info
    # Clamp at zero: a skewed or future-dated stamp is a clock artifact,
    # not a negative cache age.
    age_days = max(0, (datetime.now(timezone.utc) - parsed).days)
    info["cached_at"] = stamp
    info["cache_age_days"] = age_days
    if ttl_days <= 0:
        # Staleness reporting disabled — age is still surfaced, the flag is not.
        return info
    if age_days >= ttl_days:
        info["stale"] = True
        # force_refresh is the only action that refreshes the column cache;
        # db_detect_drift audits annotations and would leave it stale.
        info["hint"] = (
            f"Schema cached {age_days} days ago. "
            "Pass force_refresh=true to re-fetch it from the database."
        )
    return info


# ---------------------------------------------------------------------------
# FQN normalization per driver
# ---------------------------------------------------------------------------

def normalize_fqn(table: str, conn: ConnectionConfig) -> tuple[str, str, str, str]:
    """
    Parse a table reference into (fqn, db, schema, table_name) tuples.

    MSSQL:      db.schema.table  (defaults: conn.database, dbo)
    PostgreSQL: schema.table     (default: public)
    MySQL:      database.table   (no schema concept)
    SQLite:     table            (just the name)

    Returns:
        (fqn, db, schema, table_name)
        where fqn is the canonical lowercase key used in the store.
    """
    driver = conn.driver.lower()
    parts = [p.strip() for p in table.split(".")]

    if driver == "sqlite":
        table_name = parts[-1]
        return table_name.lower(), "", "", table_name

    if driver in ("postgres", "postgresql"):
        if len(parts) == 2:
            schema, table_name = parts
        elif len(parts) == 1:
            schema, table_name = conn.default_schema or "public", parts[0]
        else:
            schema, table_name = parts[-2], parts[-1]
        fqn = f"{schema}.{table_name}".lower()
        return fqn, "", schema, table_name

    if driver == "mysql":
        if len(parts) == 2:
            db, table_name = parts
        else:
            db, table_name = conn.database, parts[0]
        fqn = f"{db}.{table_name}".lower()
        return fqn, db, "", table_name

    if driver == "mssql":
        if len(parts) == 3:
            db, schema, table_name = parts
        elif len(parts) == 2:
            db, schema, table_name = conn.database, parts[0], parts[1]
        else:
            db, schema, table_name = conn.database, conn.default_schema or "dbo", parts[0]
        fqn = f"{db}.{schema}.{table_name}".lower()
        return fqn, db, schema, table_name

    # Fallback: treat as table name only
    table_name = parts[-1]
    return table_name.lower(), "", "", table_name


# ---------------------------------------------------------------------------
# Per-driver schema fetch SQL
# ---------------------------------------------------------------------------

def _fetch_schema_from_db(
    table: str, conn_cfg: ConnectionConfig
) -> list[dict]:
    """Fetch raw column metadata from the database (no cache)."""
    engine = get_engine(conn_cfg)
    driver = conn_cfg.driver.lower()
    fqn, db, schema, table_name = normalize_fqn(table, conn_cfg)

    # Validate identifiers before any interpolation
    validate_identifier(table_name, "table")
    if db:
        validate_identifier(db, "database")
    if schema:
        validate_identifier(schema, "schema")

    with safe_connect(engine, conn_cfg) as conn_db:
        if driver == "sqlite":
            # PRAGMA doesn't support parameterized table names — identifier validated above
            result = conn_db.execute(text(f"PRAGMA table_info({table_name})"))
            rows = result.fetchall()
            columns = []
            for row in rows:
                # PRAGMA table_info returns (cid, name, type, notnull, dflt_value, pk).
                # pk is 0 for non-PK columns, or 1..N giving 1-based PK order.
                pk_pos = int(row[5] or 0)
                col: dict = {
                    "column_name": row[1],   # name
                    "data_type": row[2],     # type
                    "is_nullable": "YES" if not row[3] else "NO",  # notnull (inverted)
                    "max_length": None,
                    "pk_position": pk_pos,
                }
                if pk_pos > 0:
                    col["is_primary_key"] = True
                columns.append(col)
            return columns

        if driver == "mssql":
            sql = text(
                f"SELECT COLUMN_NAME AS column_name, DATA_TYPE AS data_type, "
                f"IS_NULLABLE AS is_nullable, CHARACTER_MAXIMUM_LENGTH AS max_length "
                f"FROM [{db}].INFORMATION_SCHEMA.COLUMNS "
                f"WHERE TABLE_SCHEMA = :schema AND TABLE_NAME = :table "
                f"ORDER BY ORDINAL_POSITION"
            )
            result = conn_db.execute(sql, {"schema": schema, "table": table_name})

        elif driver in ("postgres", "postgresql"):
            sql = text(
                "SELECT COLUMN_NAME AS column_name, DATA_TYPE AS data_type, "
                "IS_NULLABLE AS is_nullable, CHARACTER_MAXIMUM_LENGTH AS max_length "
                "FROM INFORMATION_SCHEMA.COLUMNS "
                "WHERE TABLE_SCHEMA = :schema AND TABLE_NAME = :table "
                "ORDER BY ORDINAL_POSITION"
            )
            result = conn_db.execute(sql, {"schema": schema, "table": table_name})

        elif driver == "mysql":
            sql = text(
                "SELECT COLUMN_NAME AS column_name, DATA_TYPE AS data_type, "
                "IS_NULLABLE AS is_nullable, CHARACTER_MAXIMUM_LENGTH AS max_length "
                "FROM INFORMATION_SCHEMA.COLUMNS "
                "WHERE TABLE_SCHEMA = :schema AND TABLE_NAME = :table "
                "ORDER BY ORDINAL_POSITION"
            )
            result = conn_db.execute(sql, {"schema": db, "table": table_name})

        else:
            raise ValueError(f"Unsupported driver for schema fetch: {conn_cfg.driver}")

        rows = result.fetchall()
        return [
            {
                "column_name": row[0],
                "data_type": row[1],
                "is_nullable": row[2],
                "max_length": row[3],
            }
            for row in rows
        ]


def _fetch_indexes_from_db(
    table: str, conn_cfg: ConnectionConfig
) -> list[dict] | None:
    """Fetch index metadata for a table from the live database (no cache).

    Returns a list of index dicts for drivers that support index introspection
    (currently SQLite), or None for drivers where index fetching is not yet
    implemented so callers can distinguish unknown metadata from an empty list.
    """
    driver = conn_cfg.driver.lower()
    if driver != "sqlite":
        return None

    engine = get_engine(conn_cfg)
    _, _, _, table_name = normalize_fqn(table, conn_cfg)
    validate_identifier(table_name, "table")

    with safe_connect(engine, conn_cfg) as conn_db:
        # PRAGMA doesn't support parameterized table names — identifier validated above.
        idx_rows = conn_db.execute(
            text(f"PRAGMA index_list({table_name})")
        ).fetchall()

        indexes: list[dict] = []
        for row in idx_rows:
            # PRAGMA index_list returns (seq, name, unique, origin, partial).
            idx_name = row[1]
            is_unique = bool(row[2])
            origin = row[3]
            is_partial = bool(row[4])

            # Skip SQLite's internal autoindexes backing PRIMARY KEY constraints
            # (non-integer / composite PKs): PKs are already surfaced in
            # primary_key, and INTEGER PRIMARY KEY creates no index_list entry.
            if origin == "pk":
                continue

            # Use SQLite's table-valued pragma_index_info with a bound parameter
            # instead of string interpolation: immune to SQL injection and safely
            # handles valid quoted index names (hyphens, spaces, embedded quotes).
            info_rows = conn_db.execute(
                text(
                    "SELECT seqno, cid, name "
                    "FROM pragma_index_info(:index_name) "
                    "ORDER BY seqno"
                ),
                {"index_name": idx_name},
            ).fetchall()

            cols: list[str | None] = []
            has_expressions = False
            for _, cid, col_name in info_rows:
                if cid == -2:
                    # Expression slot in index key — preserve exact position with None
                    # (JSON null) so it cannot collide with any real column name.
                    cols.append(None)
                    has_expressions = True
                elif cid >= 0 and col_name is not None:
                    cols.append(col_name)

            if not cols:
                continue

            entry: dict = {
                "name": idx_name,
                "columns": cols,
                "unique": is_unique,
            }
            if is_partial:
                entry["partial"] = True
            if has_expressions:
                entry["has_expressions"] = True
            indexes.append(entry)

    indexes.sort(key=lambda item: item["name"])
    return indexes


def fetch_all_table_fqns_from_db(conn_cfg: ConnectionConfig) -> set[str]:
    """Return the canonical FQNs of every base table in the live database.

    FQNs match normalize_fqn's output exactly (lowercased, driver-specific
    shape) so they can be compared directly against the knowledge store's keys.
    Used by db_detect_drift. Read-only.
    """
    engine = get_engine(conn_cfg)
    driver = conn_cfg.driver.lower()
    db = conn_cfg.database

    with safe_connect(engine, conn_cfg) as conn_db:
        if driver == "sqlite":
            result = conn_db.execute(text(
                "SELECT name FROM sqlite_master "
                "WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ))
            return {row[0].lower() for row in result.fetchall()}

        if driver == "mssql":
            validate_identifier(db, "database")
            result = conn_db.execute(text(
                f"SELECT TABLE_SCHEMA, TABLE_NAME FROM [{db}].INFORMATION_SCHEMA.TABLES "
                f"WHERE TABLE_TYPE = 'BASE TABLE'"
            ))
            return {f"{db}.{r[0]}.{r[1]}".lower() for r in result.fetchall()}

        if driver in ("postgres", "postgresql"):
            result = conn_db.execute(text(
                "SELECT table_schema, table_name FROM information_schema.tables "
                "WHERE table_type = 'BASE TABLE' "
                "AND table_schema NOT IN ('pg_catalog', 'information_schema')"
            ))
            return {f"{r[0]}.{r[1]}".lower() for r in result.fetchall()}

        if driver == "mysql":
            result = conn_db.execute(
                text(
                    "SELECT TABLE_NAME FROM information_schema.tables "
                    "WHERE TABLE_SCHEMA = :db AND TABLE_TYPE = 'BASE TABLE'"
                ),
                {"db": db},
            )
            return {f"{db}.{r[0]}".lower() for r in result.fetchall()}

        raise ValueError(f"Unsupported driver for table listing: {conn_cfg.driver}")


def _merge_knowledge_into_schema(
    fqn: str,
    columns: list[dict],
    conn_name: str,
) -> dict:
    """Merge table + column knowledge annotations into schema results.

    Fetches all column knowledge for the table in a single SQLite query
    (previously N+1 — one query per column).
    """
    store = get_store(conn_name)
    table_knowledge = store.get_table_knowledge(fqn)
    table_description = table_knowledge.get("description", "") if table_knowledge else ""
    table_deprecated = bool(table_knowledge and table_knowledge.get("deprecated"))
    table_deprecated_reason = (
        table_knowledge.get("deprecated_reason", "") if table_knowledge else ""
    )

    # Single query for all column annotations — keyed by lowercase column_name
    # to match the v0.1.11 convention (column_name is stored lowercase).
    all_col_knowledge: dict[str, dict] = {
        ck["column_name"]: ck
        for ck in store.get_all_column_knowledge(fqn)
    }

    enriched = []
    for col in columns:
        col_name = col.get("column_name", "").lower().strip()
        col_knowledge = all_col_knowledge.get(col_name)
        enriched_col = dict(col)
        if col_knowledge:
            if col_knowledge.get("description"):
                enriched_col["description"] = col_knowledge["description"]
            if col_knowledge.get("enum_values"):
                enriched_col["enum_values"] = col_knowledge["enum_values"]
            if col_knowledge.get("foreign_key"):
                enriched_col["foreign_key"] = col_knowledge["foreign_key"]
            if col_knowledge.get("example_values"):
                enriched_col["example_values"] = col_knowledge["example_values"]
            # Surface deprecation so the AI is warned off a stale column.
            if col_knowledge.get("deprecated"):
                enriched_col["deprecated"] = True
                enriched_col["deprecated_reason"] = col_knowledge.get("deprecated_reason", "")
        enriched.append(enriched_col)

    return {
        "table_description": table_description,
        "table_deprecated": table_deprecated,
        "table_deprecated_reason": table_deprecated_reason,
        "columns": enriched,
    }


# ---------------------------------------------------------------------------
# Public tool functions
# ---------------------------------------------------------------------------

def db_get_schema(
    table: str,
    connection: str | None = None,
    force_refresh: bool = False,
) -> dict:
    """
    Get column schema for a table, enriched with saved annotations.

    Checks the schema cache first (SQLite store). On cache miss or force_refresh,
    fetches from the database and saves the result. Merges any saved table/column
    annotations (descriptions, enum values, foreign keys) into the response.

    Args:
        table:         Table name, optionally schema-qualified to match your DB —
                       e.g. "users", "public.users" (Postgres), "dbo.Orders"
                       (MSSQL), "mydb.orders" (MySQL). Format is driver-dependent.
        connection:    Connection name from connections.toml. Defaults to first.
        force_refresh: Skip the cache and fetch fresh from the database.

    Returns:
        {table, connection, columns (with annotations and optional
         is_primary_key/is_indexed flags)[, primary_key][, indexes],
         table_description, table_deprecated, table_deprecated_reason,
         cached, cached_at, cache_age_days[, stale][, hint]}
        The public contract for the cache fields is the db_get_schema tool
        description in server.py (what the model sees); see _cache_info for
        the exact rules. TTL: per-connection schema_cache_ttl_days, then
        AMNESIC_SCHEMA_TTL_DAYS, default 30 days; 0 disables the flag.
    """
    connections = load_config()
    conn_cfg = resolve_connection(connection, connections)
    fqn, _, _, _ = normalize_fqn(table, conn_cfg)
    store = get_store(conn_cfg.name)

    cached_columns, primary_key, indexes, stamp = (
        (None, None, None, None)
        if force_refresh
        else store.get_cached_schema_full(fqn)
    )
    cached = cached_columns is not None

    if not cached:
        raw_columns = _fetch_schema_from_db(table, conn_cfg)
        if raw_columns:
            if any(c.get("pk_position") is not None for c in raw_columns):
                pk_cols = sorted(
                    (c for c in raw_columns if (c.get("pk_position") or 0) > 0),
                    key=lambda c: c["pk_position"],
                )
                primary_key = [c["column_name"] for c in pk_cols]
            else:
                primary_key = None

            indexes = _fetch_indexes_from_db(table, conn_cfg)

            # Mark columns covered by full (non-partial) indexes; expression
            # slots (None) are excluded because they do not directly index a
            # bare column. Match SQLite's returned column names directly rather
            # than via .lower() so distinct Unicode identifiers are not merged.
            indexed_cols: set[str] = set()
            if indexes is not None:
                for idx in indexes:
                    if idx.get("partial"):
                        continue
                    for col_name in idx.get("columns", []):
                        if col_name is not None:
                            indexed_cols.add(col_name)

            columns_for_cache: list[dict] = []
            columns = []
            for col in raw_columns:
                cache_col = dict(col)
                if (
                    indexes is not None
                    and col.get("column_name") in indexed_cols
                ):
                    cache_col["is_indexed"] = True
                columns_for_cache.append(cache_col)
                columns.append(
                    {k: v for k, v in cache_col.items() if k != "pk_position"}
                )

            stamp = store.save_cached_schema(fqn, columns_for_cache, indexes=indexes)
        else:
            columns = []
            primary_key = None
            indexes = None
            stamp = store.save_cached_schema(fqn, [])
    else:
        columns = cached_columns

    merged = _merge_knowledge_into_schema(fqn, columns, conn_cfg.name)

    cache = _cache_info(cached, stamp, _resolve_schema_ttl_days(conn_cfg))

    response: dict = {
        "table": fqn,
        "connection": conn_cfg.name,
        "columns": merged["columns"],
    }
    if primary_key is not None:
        response["primary_key"] = primary_key
    if indexes is not None:
        response["indexes"] = indexes
    response.update({
        "table_description": merged["table_description"],
        "table_deprecated": merged["table_deprecated"],
        "table_deprecated_reason": merged["table_deprecated_reason"],
        **cache,
    })
    return response


def db_list_tables(connection: str | None = None) -> dict:
    """
    List all known tables for a connection, with descriptions and column counts.

    Returns tables from the schema cache and table_knowledge store combined.
    A table appears if it has ever been fetched (db_get_schema) or annotated.

    Args:
        connection: Connection name from connections.toml. Defaults to first.

    Returns:
        {connection, database, tables: [{table_fqn, description, aliases, column_count}]}
    """
    connections = load_config()
    conn_cfg = resolve_connection(connection, connections)
    store = get_store(conn_cfg.name)
    tables = store.list_tables()

    return {
        "connection": conn_cfg.name,
        "database": conn_cfg.database,
        "tables": tables,
    }
