"""
Tests for SQLite primary key and index detection in db_get_schema (#11).

Covers:
  - Demo SQLite DB end-to-end (PKs, secondary indexes, confirmed-empty indexes)
  - Single, TEXT, composite (definition-order vs PK-order), and absent PKs
  - Unique, multi-column, partial, pure-expression, and mixed-expression indexes
  - SQL safety (validate_identifier on tables; parameterized pragma_index_info
    safely handling quoted/special index names without dropping metadata)
  - Cache round-trips, force_refresh for added AND removed indexes, clear_knowledge
  - Backward compatibility: legacy store migration, unknown vs confirmed-empty
    metadata, preserved store signatures, and non-SQLite driver behavior
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from amnesic._demo import build_demo_db
from amnesic._paths import knowledge_path
from amnesic.config import ConnectionConfig, invalidate_config_cache
from amnesic.drivers import clear_engine_cache
from amnesic.store import KnowledgeStore, close_store, get_store
from amnesic.tools.schema import (
    _fetch_indexes_from_db,
    _fetch_schema_from_db,
    db_get_schema,
)


def _write_sqlite_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, db_path: Path
) -> str:
    """Write a cross-platform connections.toml (POSIX slashes for TOML safety)."""
    toml = (
        f"[connections.{name}]\n"
        f'driver = "sqlite"\n'
        f'database = "{db_path.as_posix()}"\n'
    )
    cfg_path = tmp_path / "connections.toml"
    cfg_path.write_text(toml, encoding="utf-8")
    monkeypatch.setenv("AMNESIC_CONFIG", str(cfg_path))
    monkeypatch.setenv("AMNESIC_HOME", str(tmp_path))
    invalidate_config_cache()
    return name


@pytest.fixture()
def demo_conn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    """Self-contained demo SQLite database with isolated config and knowledge store."""
    db_path = build_demo_db(tmp_path / "demo.sqlite3")
    conn_name = _write_sqlite_config(tmp_path, monkeypatch, "demo", db_path)
    yield conn_name
    clear_engine_cache()
    close_store(conn_name)
    invalidate_config_cache()


@pytest.fixture()
def make_sqlite_conn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Factory creating a temporary SQLite DB from DDL and wiring it into config."""
    created: list[str] = []

    def factory(ddl: str, name: str = "custom") -> tuple[str, Path]:
        db_path = tmp_path / f"{name}.sqlite3"
        conn = sqlite3.connect(db_path)
        try:
            conn.executescript(ddl)
            conn.commit()
        finally:
            conn.close()
        _write_sqlite_config(tmp_path, monkeypatch, name, db_path)
        created.append(name)
        return name, db_path

    yield factory

    for conn_name in created:
        clear_engine_cache()
        close_store(conn_name)
    invalidate_config_cache()


def _col_by_name(result: dict, name: str) -> dict:
    return next(c for c in result["columns"] if c["column_name"] == name)


# ---------------------------------------------------------------------------
# Demo SQLite DB end-to-end
# ---------------------------------------------------------------------------

class TestDemoSqliteDatabase:
    def test_orders_primary_key_and_index(self, demo_conn: str) -> None:
        result = db_get_schema("orders", connection=demo_conn)

        assert result["cached"] is False
        assert result["primary_key"] == ["id"]
        assert result["indexes"] == [
            {
                "name": "idx_orders_customer",
                "columns": ["customer_id"],
                "unique": False,
            }
        ]

        id_col = _col_by_name(result, "id")
        cust_col = _col_by_name(result, "customer_id")
        status_col = _col_by_name(result, "status")

        assert id_col["is_primary_key"] is True
        assert "is_indexed" not in id_col
        assert cust_col["is_indexed"] is True
        assert "is_primary_key" not in cust_col
        assert "is_primary_key" not in status_col
        assert "is_indexed" not in status_col

    def test_order_items_multiple_indexes(self, demo_conn: str) -> None:
        result = db_get_schema("order_items", connection=demo_conn)

        assert result["primary_key"] == ["id"]
        assert result["indexes"] == [
            {"name": "idx_items_order", "columns": ["order_id"], "unique": False},
            {"name": "idx_items_product", "columns": ["product_id"], "unique": False},
        ]
        assert _col_by_name(result, "id")["is_primary_key"] is True
        assert _col_by_name(result, "order_id")["is_indexed"] is True
        assert _col_by_name(result, "product_id")["is_indexed"] is True
        assert "is_indexed" not in _col_by_name(result, "quantity")

    def test_customers_confirmed_empty_indexes(self, demo_conn: str) -> None:
        """customers has a PK and genuinely 0 secondary indexes -> indexes == []."""
        result = db_get_schema("customers", connection=demo_conn)

        assert result["primary_key"] == ["id"]
        assert "indexes" in result
        assert result["indexes"] == []

        # Cached read must preserve the confirmed-empty list too.
        cached = db_get_schema("customers", connection=demo_conn)
        assert cached["cached"] is True
        assert cached["primary_key"] == ["id"]
        assert cached["indexes"] == []

    def test_cache_roundtrip_matches_fresh_fetch(self, demo_conn: str) -> None:
        fresh = db_get_schema("orders", connection=demo_conn)
        cached = db_get_schema("orders", connection=demo_conn)

        assert fresh["cached"] is False
        assert cached["cached"] is True
        assert cached["columns"] == fresh["columns"]
        assert cached["primary_key"] == fresh["primary_key"]
        assert cached["indexes"] == fresh["indexes"]


# ---------------------------------------------------------------------------
# Primary keys (single, TEXT, composite, absent)
# ---------------------------------------------------------------------------

class TestPrimaryKeys:
    def test_text_primary_key_does_not_duplicate_pk_autoindex(self, make_sqlite_conn) -> None:
        conn_name, _ = make_sqlite_conn(
            "CREATE TABLE countries (code TEXT PRIMARY KEY, name TEXT NOT NULL);"
        )
        result = db_get_schema("countries", connection=conn_name)

        assert result["primary_key"] == ["code"]
        assert result["indexes"] == []
        assert _col_by_name(result, "code")["is_primary_key"] is True
        assert "is_indexed" not in _col_by_name(result, "code")

    def test_composite_primary_key_preserves_key_order(self, make_sqlite_conn) -> None:
        conn_name, _ = make_sqlite_conn(
            """
            CREATE TABLE memberships (
                org_id  INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                role    TEXT NOT NULL,
                PRIMARY KEY (user_id, org_id)
            );
            """
        )
        fresh = db_get_schema("memberships", connection=conn_name)
        cached = db_get_schema("memberships", connection=conn_name)

        # Must follow PRIMARY KEY (user_id, org_id), NOT column declaration order.
        for res in (fresh, cached):
            assert res["primary_key"] == ["user_id", "org_id"]
            assert res["indexes"] == []
            assert _col_by_name(res, "user_id")["is_primary_key"] is True
            assert _col_by_name(res, "org_id")["is_primary_key"] is True
            assert "is_primary_key" not in _col_by_name(res, "role")

    def test_table_with_confirmed_no_primary_key_and_no_indexes(self, make_sqlite_conn) -> None:
        conn_name, _ = make_sqlite_conn(
            "CREATE TABLE audit_log (event TEXT, created_at TEXT);"
        )
        fresh = db_get_schema("audit_log", connection=conn_name)
        cached = db_get_schema("audit_log", connection=conn_name)

        for res in (fresh, cached):
            assert "primary_key" in res and res["primary_key"] == []
            assert "indexes" in res and res["indexes"] == []
            for col in res["columns"]:
                assert "is_primary_key" not in col
                assert "is_indexed" not in col

    def test_pk_column_with_explicit_secondary_index_has_both_flags(self, make_sqlite_conn) -> None:
        conn_name, _ = make_sqlite_conn(
            """
            CREATE TABLE memberships (
                org_id  INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                PRIMARY KEY (user_id, org_id)
            );
            CREATE INDEX idx_memberships_org ON memberships(org_id);
            """
        )
        result = db_get_schema("memberships", connection=conn_name)

        assert result["primary_key"] == ["user_id", "org_id"]
        assert result["indexes"] == [
            {"name": "idx_memberships_org", "columns": ["org_id"], "unique": False}
        ]
        org_col = _col_by_name(result, "org_id")
        assert org_col["is_primary_key"] is True
        assert org_col["is_indexed"] is True


# ---------------------------------------------------------------------------
# Indexes (unique, multi-column, partial, expression)
# ---------------------------------------------------------------------------

class TestIndexes:
    def test_unique_index_and_unique_constraint(self, make_sqlite_conn) -> None:
        conn_name, _ = make_sqlite_conn(
            """
            CREATE TABLE users (
                id    INTEGER PRIMARY KEY,
                email TEXT UNIQUE,
                slug  TEXT
            );
            CREATE UNIQUE INDEX idx_users_slug ON users(slug);
            """
        )
        fresh = db_get_schema("users", connection=conn_name)
        cached = db_get_schema("users", connection=conn_name)

        for res in (fresh, cached):
            by_cols = {tuple(i["columns"]): i for i in res["indexes"]}
            assert ("email",) in by_cols
            assert by_cols[("email",)]["unique"] is True
            assert ("slug",) in by_cols
            assert by_cols[("slug",)]["unique"] is True
            assert by_cols[("slug",)]["name"] == "idx_users_slug"
            assert _col_by_name(res, "email")["is_indexed"] is True
            assert _col_by_name(res, "slug")["is_indexed"] is True

    def test_multi_column_index_preserves_order(self, make_sqlite_conn) -> None:
        conn_name, _ = make_sqlite_conn(
            """
            CREATE TABLE events (
                id         INTEGER PRIMARY KEY,
                a          INTEGER,
                b          INTEGER,
                created_at TEXT
            );
            CREATE INDEX idx_events_b_a ON events(b, a);
            """
        )
        fresh = db_get_schema("events", connection=conn_name)
        cached = db_get_schema("events", connection=conn_name)

        for res in (fresh, cached):
            assert res["indexes"] == [
                {"name": "idx_events_b_a", "columns": ["b", "a"], "unique": False}
            ]
            assert _col_by_name(res, "a")["is_indexed"] is True
            assert _col_by_name(res, "b")["is_indexed"] is True
            assert "is_indexed" not in _col_by_name(res, "created_at")

    def test_partial_index_flagged_and_does_not_mark_column_unconditionally_indexed(
        self, make_sqlite_conn
    ) -> None:
        conn_name, _ = make_sqlite_conn(
            """
            CREATE TABLE tasks (
                id     INTEGER PRIMARY KEY,
                status INTEGER,
                owner  TEXT
            );
            CREATE INDEX idx_tasks_open ON tasks(status) WHERE status = 1;
            """
        )
        fresh = db_get_schema("tasks", connection=conn_name)
        cached = db_get_schema("tasks", connection=conn_name)

        for res in (fresh, cached):
            assert res["indexes"] == [
                {
                    "name": "idx_tasks_open",
                    "columns": ["status"],
                    "unique": False,
                    "partial": True,
                }
            ]
            # Partial index does not cover all rows, so status must NOT be marked is_indexed.
            assert "is_indexed" not in _col_by_name(res, "status")

    def test_partial_and_full_index_on_same_column(self, make_sqlite_conn) -> None:
        conn_name, _ = make_sqlite_conn(
            """
            CREATE TABLE tasks (
                id     INTEGER PRIMARY KEY,
                status INTEGER
            );
            CREATE INDEX idx_tasks_full ON tasks(status);
            CREATE INDEX idx_tasks_partial ON tasks(status) WHERE status > 0;
            """
        )
        result = db_get_schema("tasks", connection=conn_name)

        assert result["indexes"] == [
            {"name": "idx_tasks_full", "columns": ["status"], "unique": False},
            {
                "name": "idx_tasks_partial",
                "columns": ["status"],
                "unique": False,
                "partial": True,
            },
        ]
        assert _col_by_name(result, "status")["is_indexed"] is True

    def test_pure_expression_index(self, make_sqlite_conn) -> None:
        conn_name, _ = make_sqlite_conn(
            """
            CREATE TABLE users (
                id    INTEGER PRIMARY KEY,
                email TEXT
            );
            CREATE INDEX idx_users_lower_email ON users(LOWER(email));
            """
        )
        fresh = db_get_schema("users", connection=conn_name)
        cached = db_get_schema("users", connection=conn_name)

        for res in (fresh, cached):
            assert res["indexes"] == [
                {
                    "name": "idx_users_lower_email",
                    "columns": [None],
                    "unique": False,
                    "has_expressions": True,
                }
            ]
            assert "is_indexed" not in _col_by_name(res, "email")

    def test_mixed_column_and_expression_index_preserves_key_positions(
        self, make_sqlite_conn
    ) -> None:
        conn_name, _ = make_sqlite_conn(
            """
            CREATE TABLE records (
                id    INTEGER PRIMARY KEY,
                a     INTEGER,
                email TEXT,
                b     INTEGER
            );
            CREATE INDEX idx_records_mixed ON records(a, LOWER(email), b);
            """
        )
        fresh = db_get_schema("records", connection=conn_name)
        cached = db_get_schema("records", connection=conn_name)

        for res in (fresh, cached):
            assert res["indexes"] == [
                {
                    "name": "idx_records_mixed",
                    "columns": ["a", None, "b"],
                    "unique": False,
                    "has_expressions": True,
                }
            ]
            assert _col_by_name(res, "a")["is_indexed"] is True
            assert _col_by_name(res, "b")["is_indexed"] is True
            assert "is_indexed" not in _col_by_name(res, "email")

    def test_partial_expression_index_preserves_both_flags(self, make_sqlite_conn) -> None:
        conn_name, _ = make_sqlite_conn(
            """
            CREATE TABLE users (
                id     INTEGER PRIMARY KEY,
                email  TEXT,
                active INTEGER
            );
            CREATE INDEX idx_active_lower_email ON users(LOWER(email)) WHERE active = 1;
            """
        )
        fresh = db_get_schema("users", connection=conn_name)
        cached = db_get_schema("users", connection=conn_name)

        for res in (fresh, cached):
            assert res["indexes"] == [
                {
                    "name": "idx_active_lower_email",
                    "columns": [None],
                    "unique": False,
                    "partial": True,
                    "has_expressions": True,
                }
            ]
            assert "is_indexed" not in _col_by_name(res, "email")

    def test_expression_slot_null_distinct_from_literal_column_name(
        self, make_sqlite_conn
    ) -> None:
        """Expression slots (None) never collide with a literal '<expression>' column."""
        conn_name, _ = make_sqlite_conn(
            """
            CREATE TABLE expr_collision (
                id             INTEGER PRIMARY KEY,
                "<expression>" TEXT,
                email          TEXT
            );
            CREATE INDEX idx_real_expr ON expr_collision(LOWER(email));
            """
        )
        fresh = db_get_schema("expr_collision", connection=conn_name)
        cached = db_get_schema("expr_collision", connection=conn_name)

        for res in (fresh, cached):
            assert res["indexes"] == [
                {
                    "name": "idx_real_expr",
                    "columns": [None],
                    "unique": False,
                    "has_expressions": True,
                }
            ]
            # The literal "<expression>" column must NOT be marked indexed.
            assert "is_indexed" not in _col_by_name(res, "<expression>")
            assert "is_indexed" not in _col_by_name(res, "email")

        # Indexing the literal column alongside an expression slot preserves both cleanly.
        conn_name2, _ = make_sqlite_conn(
            """
            CREATE TABLE expr_literal_mixed (
                id             INTEGER PRIMARY KEY,
                "<expression>" TEXT,
                email          TEXT
            );
            CREATE INDEX idx_lit_and_expr
                ON expr_literal_mixed("<expression>", LOWER(email));
            """,
            name="custom2",
        )
        fresh2 = db_get_schema("expr_literal_mixed", connection=conn_name2)
        cached2 = db_get_schema("expr_literal_mixed", connection=conn_name2)

        for res in (fresh2, cached2):
            assert res["indexes"] == [
                {
                    "name": "idx_lit_and_expr",
                    "columns": ["<expression>", None],
                    "unique": False,
                    "has_expressions": True,
                }
            ]
            assert _col_by_name(res, "<expression>")["is_indexed"] is True
            assert "is_indexed" not in _col_by_name(res, "email")

    def test_unicode_distinct_column_names_not_merged_by_lower(
        self, make_sqlite_conn
    ) -> None:
        """SQLite treats non-ASCII case variants as distinct columns; match directly."""
        conn_name, _ = make_sqlite_conn(
            """
            CREATE TABLE unicode_cols (
                id    INTEGER PRIMARY KEY,
                "Ä"   TEXT,
                "ä"   TEXT,
                Email TEXT
            );
            CREATE INDEX idx_upper_umlaut ON unicode_cols("Ä");
            CREATE INDEX idx_email_ci ON unicode_cols(email);
            """
        )
        fresh = db_get_schema("unicode_cols", connection=conn_name)
        cached = db_get_schema("unicode_cols", connection=conn_name)

        for res in (fresh, cached):
            assert res["indexes"] == [
                {"name": "idx_email_ci", "columns": ["Email"], "unique": False},
                {"name": "idx_upper_umlaut", "columns": ["Ä"], "unique": False},
            ]
            assert _col_by_name(res, "Ä")["is_indexed"] is True
            assert "is_indexed" not in _col_by_name(res, "ä")
            assert _col_by_name(res, "Email")["is_indexed"] is True


# ---------------------------------------------------------------------------
# SQL safety and valid quoted index names
# ---------------------------------------------------------------------------

class TestSqlSafetyAndQuotedIndexNames:
    def test_quoted_and_special_index_names_handled_safely_without_data_loss(
        self, make_sqlite_conn
    ) -> None:
        conn_name, db_path = make_sqlite_conn(
            """
            CREATE TABLE items (
                id   INTEGER PRIMARY KEY,
                a    INTEGER,
                b    TEXT,
                c    TEXT
            );
            CREATE INDEX "idx-hyphen" ON items(a);
            CREATE INDEX "idx with space" ON items(b);
            CREATE INDEX "idx""quote; DROP TABLE items; --" ON items(c, a);
            """
        )
        fresh = db_get_schema("items", connection=conn_name)
        cached = db_get_schema("items", connection=conn_name)

        expected_indexes = [
            {"name": "idx with space", "columns": ["b"], "unique": False},
            {
                "name": 'idx"quote; DROP TABLE items; --',
                "columns": ["c", "a"],
                "unique": False,
            },
            {"name": "idx-hyphen", "columns": ["a"], "unique": False},
        ]

        for res in (fresh, cached):
            assert res["indexes"] == expected_indexes
            assert _col_by_name(res, "a")["is_indexed"] is True
            assert _col_by_name(res, "b")["is_indexed"] is True
            assert _col_by_name(res, "c")["is_indexed"] is True

        # Prove the table was never dropped or modified by the adversarial index name.
        check_conn = sqlite3.connect(db_path)
        try:
            tbl = check_conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='items'"
            ).fetchone()
            assert tbl is not None
        finally:
            check_conn.close()

    def test_unsafe_table_name_still_rejected(self, tmp_path: Path) -> None:
        conn_cfg = ConnectionConfig(
            name="unsafe_test",
            driver="sqlite",
            database=(tmp_path / "x.sqlite3").as_posix(),
        )
        with pytest.raises(ValueError, match="Invalid table"):
            _fetch_schema_from_db("orders; DROP TABLE orders", conn_cfg)
        with pytest.raises(ValueError, match="Invalid table"):
            _fetch_indexes_from_db("orders; DROP TABLE orders", conn_cfg)


# ---------------------------------------------------------------------------
# Cache refresh (added and removed indexes) & clear_knowledge
# ---------------------------------------------------------------------------

class TestCacheRefreshAndClear:
    def test_force_refresh_picks_up_added_and_removed_indexes(
        self, make_sqlite_conn
    ) -> None:
        conn_name, db_path = make_sqlite_conn(
            """
            CREATE TABLE orders (
                id          INTEGER PRIMARY KEY,
                customer_id INTEGER,
                status      INTEGER
            );
            CREATE INDEX idx_orders_customer ON orders(customer_id);
            """
        )

        # Initial fetch caches 1 index.
        r1 = db_get_schema("orders", connection=conn_name)
        assert [i["name"] for i in r1["indexes"]] == ["idx_orders_customer"]
        assert _col_by_name(r1, "customer_id")["is_indexed"] is True
        assert "is_indexed" not in _col_by_name(r1, "status")

        # Add a second index on the live DB.
        conn = sqlite3.connect(db_path)
        try:
            conn.execute("CREATE INDEX idx_orders_status ON orders(status)")
            conn.commit()
        finally:
            conn.close()

        # Without force_refresh, cache still reflects the old state.
        r_stale = db_get_schema("orders", connection=conn_name)
        assert r_stale["cached"] is True
        assert [i["name"] for i in r_stale["indexes"]] == ["idx_orders_customer"]

        # force_refresh=True picks up the newly added index.
        r_added = db_get_schema("orders", connection=conn_name, force_refresh=True)
        assert r_added["cached"] is False
        assert [i["name"] for i in r_added["indexes"]] == [
            "idx_orders_customer",
            "idx_orders_status",
        ]
        assert _col_by_name(r_added, "status")["is_indexed"] is True

        # Subsequent cached read sees the updated indexes.
        r_added_cached = db_get_schema("orders", connection=conn_name)
        assert r_added_cached["cached"] is True
        assert r_added_cached["indexes"] == r_added["indexes"]
        assert _col_by_name(r_added_cached, "status")["is_indexed"] is True

        # Drop one index -> force_refresh removes it and clears its column flag.
        conn = sqlite3.connect(db_path)
        try:
            conn.execute("DROP INDEX idx_orders_customer")
            conn.commit()
        finally:
            conn.close()

        r_removed_one = db_get_schema("orders", connection=conn_name, force_refresh=True)
        assert [i["name"] for i in r_removed_one["indexes"]] == ["idx_orders_status"]
        assert "is_indexed" not in _col_by_name(r_removed_one, "customer_id")
        assert _col_by_name(r_removed_one, "status")["is_indexed"] is True

        # Drop the last remaining index -> confirmed empty list [] on fresh & cached reads.
        conn = sqlite3.connect(db_path)
        try:
            conn.execute("DROP INDEX idx_orders_status")
            conn.commit()
        finally:
            conn.close()

        r_removed_all = db_get_schema("orders", connection=conn_name, force_refresh=True)
        r_removed_all_cached = db_get_schema("orders", connection=conn_name)
        for res in (r_removed_all, r_removed_all_cached):
            assert res["indexes"] == []
            assert "is_indexed" not in _col_by_name(res, "customer_id")
            assert "is_indexed" not in _col_by_name(res, "status")

    def test_clear_knowledge_wipes_schema_index_cache(self, demo_conn: str) -> None:
        db_get_schema("orders", connection=demo_conn)
        store = get_store(demo_conn)
        before = store._conn.execute(
            "SELECT COUNT(*) FROM schema_index_cache"
        ).fetchone()[0]
        assert before == 1

        store.clear_knowledge()
        after = store._conn.execute(
            "SELECT COUNT(*) FROM schema_index_cache"
        ).fetchone()[0]
        assert after == 0


# ---------------------------------------------------------------------------
# Backward compatibility: legacy store migration & unknown vs empty
# ---------------------------------------------------------------------------

class TestBackwardCompatibilityAndLegacyMigration:
    def test_legacy_store_migrates_and_distinguishes_unknown_from_empty(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Build a live SQLite DB that has PKs and indexes.
        live_db = build_demo_db(tmp_path / "live.sqlite3")
        conn_name = _write_sqlite_config(tmp_path, monkeypatch, "legacy_demo", live_db)

        # Hand-craft a pre-#11 knowledge DB (no pk_position, no is_indexed,
        # no schema_index_cache table) containing a cached entry for orders.
        kpath = knowledge_path(conn_name)
        kpath.parent.mkdir(parents=True, exist_ok=True)
        raw = sqlite3.connect(kpath)
        try:
            raw.execute(
                "CREATE TABLE schema_cache ("
                " table_fqn TEXT NOT NULL, column_name TEXT NOT NULL,"
                " data_type TEXT, is_nullable TEXT, max_length INTEGER,"
                " cached_at TEXT, PRIMARY KEY (table_fqn, column_name))"
            )
            raw.execute(
                "INSERT INTO schema_cache "
                "(table_fqn, column_name, data_type, is_nullable, max_length, cached_at) "
                "VALUES ('orders', 'id', 'INTEGER', 'NO', NULL, '2026-12-18T00:00:00Z'),"
                "       ('orders', 'customer_id', 'INTEGER', 'NO', NULL, '2026-12-18T00:00:00Z')"
            )
            raw.commit()
        finally:
            raw.close()

        try:
            # First open migrates schema_cache and creates schema_index_cache.
            store = KnowledgeStore(conn_name)
            cols = {
                r["name"]
                for r in store._conn.execute("PRAGMA table_info(schema_cache)").fetchall()
            }
            assert "pk_position" in cols
            assert "is_indexed" in cols
            idx_tbl = store._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='schema_index_cache'"
            ).fetchone()
            assert idx_tbl is not None

            # Legacy read preserves exact 4-key column shape and reports None (unknown).
            assert store.get_cached_schema("orders") == [
                {"column_name": "id", "data_type": "INTEGER", "is_nullable": "NO", "max_length": None},
                {"column_name": "customer_id", "data_type": "INTEGER", "is_nullable": "NO", "max_length": None},
            ]
            cached_cols, pk, idxs, stamp = store.get_cached_schema_full("orders")
            assert len(cached_cols) == 2
            assert pk is None
            assert idxs is None
            assert stamp == "2026-12-18T00:00:00Z"
            store.close()

            # Re-opening is idempotent.
            store2 = KnowledgeStore(conn_name)
            store2.close()

            # db_get_schema on the migrated legacy cache omits primary_key/indexes
            # rather than falsely claiming they are [].
            legacy_res = db_get_schema("orders", connection=conn_name)
            assert legacy_res["cached"] is True
            assert "primary_key" not in legacy_res
            assert "indexes" not in legacy_res
            assert len(legacy_res["columns"]) == 2

            # force_refresh=True upgrades the cached entry with real PKs and indexes.
            refreshed = db_get_schema("orders", connection=conn_name, force_refresh=True)
            assert refreshed["cached"] is False
            assert refreshed["primary_key"] == ["id"]
            assert refreshed["indexes"] == [
                {"name": "idx_orders_customer", "columns": ["customer_id"], "unique": False}
            ]
            assert _col_by_name(refreshed, "id")["is_primary_key"] is True
            assert _col_by_name(refreshed, "customer_id")["is_indexed"] is True
        finally:
            clear_engine_cache()
            close_store(conn_name)
            invalidate_config_cache()

    @pytest.mark.parametrize("driver", ["postgres", "postgresql", "mysql", "mssql"])
    def test_non_sqlite_drivers_return_none_for_indexes(self, driver: str) -> None:
        conn_cfg = ConnectionConfig(
            name=f"test_{driver}",
            driver=driver,
            database="mydb",
        )
        assert _fetch_indexes_from_db("orders", conn_cfg) is None

    def test_save_cached_schema_without_indexes_keeps_metadata_unknown(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Existing callers invoking save_cached_schema(fqn, columns) stay compatible."""
        monkeypatch.setenv("AMNESIC_HOME", str(tmp_path))
        store = KnowledgeStore("compat_conn")
        try:
            cols = [
                {"column_name": "id", "data_type": "int", "is_nullable": "NO", "max_length": None}
            ]
            stamp = store.save_cached_schema("dbo.orders", cols)
            assert stamp is not None

            # Existing 2-tuple helper still works identically.
            read_cols, read_stamp = store.get_cached_schema_with_stamp("dbo.orders")
            assert read_cols == cols
            assert read_stamp == stamp

            # Full reader reports unknown (None), NOT confirmed empty ([]).
            full_cols, pk, idxs, full_stamp = store.get_cached_schema_full("dbo.orders")
            assert full_cols == cols
            assert pk is None
            assert idxs is None
            assert full_stamp == stamp
        finally:
            store.close()
