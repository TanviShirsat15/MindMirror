"""
Safe one-time data migration script: Local MySQL -> Neon PostgreSQL.

Usage:
  Dry-run (preflight + counts only, no writes):
    python scripts/migrate_mysql_to_neon.py --dry-run

  Execute migration:
    python scripts/migrate_mysql_to_neon.py --execute
"""

import argparse
import os
import sys
from pathlib import Path

from sqlalchemy import MetaData, create_engine, func, select, text

# Ensure backend/ is on sys.path so `app.config` can be imported
BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.config import Settings  # noqa: E402

TABLES_IN_ORDER = [
    "users",
    "journals",
    "journal_analysis",
    "habits",
    "habit_logs",
    "insights",
    "wellbeing_scores",
    "insight_snapshots",
]

BOOLEAN_COLUMNS = {"is_active", "is_completed"}
BATCH_SIZE = 500


def _normalize_pg_url(raw_url: str) -> str:
    url = raw_url.strip()
    if url.startswith("postgres://"):
        return "postgresql+psycopg://" + url[len("postgres://"):]
    if url.startswith("postgresql://"):
        return "postgresql+psycopg://" + url[len("postgresql://"):]
    return url


def _get_mysql_url() -> str:
    # Force DATABASE_URL="" so Settings builds the local MySQL URL from backend/.env
    mysql_settings = Settings(DATABASE_URL="")
    url = mysql_settings.database_url
    if not url.startswith("mysql+pymysql://"):
        raise RuntimeError("Local configuration did not resolve to a MySQL URL.")
    return url


def _get_postgres_url() -> str:
    raw = os.getenv("DATABASE_URL", "").strip()
    if not raw:
        raise RuntimeError("DATABASE_URL environment variable is not set.")
    url = _normalize_pg_url(raw)
    if not url.startswith("postgresql+psycopg://"):
        raise RuntimeError("DATABASE_URL must be a PostgreSQL connection string.")
    return url


def _count_rows(conn, table) -> int:
    return int(conn.execute(select(func.count()).select_from(table)).scalar_one())


def _convert_row(row_mapping, table_columns) -> dict:
    record = {}
    for col_name in table_columns:
        val = row_mapping[col_name]
        if col_name in BOOLEAN_COLUMNS and val is not None:
            val = bool(val)
        record[col_name] = val
    return record


def _verify_foreign_keys(pg_conn) -> list[str]:
    checks = [
        ("journals.user_id", "SELECT COUNT(*) FROM journals j LEFT JOIN users u ON j.user_id = u.id WHERE u.id IS NULL"),
        ("journal_analysis.journal_id", "SELECT COUNT(*) FROM journal_analysis ja LEFT JOIN journals j ON ja.journal_id = j.id WHERE j.id IS NULL"),
        ("habits.user_id", "SELECT COUNT(*) FROM habits h LEFT JOIN users u ON h.user_id = u.id WHERE u.id IS NULL"),
        ("habit_logs.habit_id", "SELECT COUNT(*) FROM habit_logs hl LEFT JOIN habits h ON hl.habit_id = h.id WHERE h.id IS NULL"),
        ("habit_logs.user_id", "SELECT COUNT(*) FROM habit_logs hl LEFT JOIN users u ON hl.user_id = u.id WHERE u.id IS NULL"),
        ("insights.user_id", "SELECT COUNT(*) FROM insights i LEFT JOIN users u ON i.user_id = u.id WHERE u.id IS NULL"),
        ("wellbeing_scores.user_id", "SELECT COUNT(*) FROM wellbeing_scores w LEFT JOIN users u ON w.user_id = u.id WHERE u.id IS NULL"),
        ("insight_snapshots.user_id", "SELECT COUNT(*) FROM insight_snapshots s LEFT JOIN users u ON s.user_id = u.id WHERE u.id IS NULL"),
    ]
    orphans = []
    for label, sql in checks:
        count = int(pg_conn.execute(text(sql)).scalar_one())
        if count > 0:
            orphans.append(f"{label}: {count} orphan(s)")
    return orphans


def run_migration(execute: bool) -> int:
    mysql_engine = create_engine(_get_mysql_url(), pool_pre_ping=True)
    pg_engine = create_engine(_get_postgres_url(), pool_pre_ping=True)

    mysql_meta = MetaData()
    pg_meta = MetaData()

    with mysql_engine.connect() as mysql_conn, pg_engine.connect() as pg_conn:
        mysql_conn.execute(text("SELECT 1"))
        pg_conn.execute(text("SELECT 1"))

        mysql_meta.reflect(bind=mysql_conn, only=TABLES_IN_ORDER)
        pg_meta.reflect(bind=pg_conn, only=TABLES_IN_ORDER)

        missing_mysql = [t for t in TABLES_IN_ORDER if t not in mysql_meta.tables]
        missing_pg = [t for t in TABLES_IN_ORDER if t not in pg_meta.tables]
        if missing_mysql:
            raise RuntimeError(f"Missing tables in MySQL: {missing_mysql}")
        if missing_pg:
            raise RuntimeError(f"Missing tables in PostgreSQL (run alembic upgrade head first): {missing_pg}")

        # Strict column-set matching across all 8 tables
        for name in TABLES_IN_ORDER:
            src_cols = set(mysql_meta.tables[name].columns.keys())
            dst_cols = set(pg_meta.tables[name].columns.keys())
            if src_cols != dst_cols:
                only_src = sorted(src_cols - dst_cols)
                only_dst = sorted(dst_cols - src_cols)
                raise RuntimeError(
                    f"Column mismatch in '{name}': only_in_mysql={only_src}, only_in_postgres={only_dst}"
                )

        print("Preflight table counts (MySQL -> PostgreSQL):")
        source_counts = {}
        non_empty_dest = []
        for name in TABLES_IN_ORDER:
            src_count = _count_rows(mysql_conn, mysql_meta.tables[name])
            dst_count = _count_rows(pg_conn, pg_meta.tables[name])
            source_counts[name] = src_count
            print(f"  {name:20s} | source={src_count:6d} | dest={dst_count:6d}")
            if dst_count > 0:
                non_empty_dest.append(f"{name} ({dst_count} rows)")

        if non_empty_dest:
            print(f"ABORTED: Destination tables are not empty: {', '.join(non_empty_dest)}")
            return 1

        if not execute:
            print("Dry-run complete. No data was inserted or modified.")
            return 0

    # Execute transfer inside a single PostgreSQL transaction
    with mysql_engine.connect() as mysql_conn, pg_engine.begin() as pg_tx:
        # Transactional destination recheck before inserting any records
        for name in TABLES_IN_ORDER:
            dst_count = _count_rows(pg_tx, pg_meta.tables[name])
            if dst_count > 0:
                raise RuntimeError(
                    f"ABORTED inside transaction: destination table '{name}' is not empty ({dst_count} rows)."
                )

        for name in TABLES_IN_ORDER:
            src_table = mysql_meta.tables[name]
            dst_table = pg_meta.tables[name]
            col_names = [c.name for c in src_table.columns]

            rows = mysql_conn.execute(select(src_table).order_by(src_table.c.id)).mappings()
            batch = []
            inserted = 0
            for row in rows:
                batch.append(_convert_row(row, col_names))
                if len(batch) >= BATCH_SIZE:
                    pg_tx.execute(dst_table.insert(), batch)
                    inserted += len(batch)
                    batch.clear()
            if batch:
                pg_tx.execute(dst_table.insert(), batch)
                inserted += len(batch)

            # Reset PostgreSQL sequence for `id`
            if "id" in dst_table.columns:
                pg_tx.execute(
                    text(
                        f"SELECT setval(pg_get_serial_sequence(:tbl, 'id'), "
                        f"COALESCE((SELECT MAX(id) FROM {name}), 1), "
                        f"(SELECT COUNT(*) > 0 FROM {name}))"
                    ),
                    {"tbl": name},
                )
            print(f"  Transferred {name}: {inserted} row(s)")

        # Post-import verification inside the same transaction before commit
        print("Post-import verification:")
        for name in TABLES_IN_ORDER:
            dst_count = _count_rows(pg_tx, pg_meta.tables[name])
            if dst_count != source_counts[name]:
                raise RuntimeError(
                    f"Count mismatch for {name}: source={source_counts[name]}, dest={dst_count}"
                )
            print(f"  {name:20s} | verified={dst_count:6d}")

        orphans = _verify_foreign_keys(pg_tx)
        if orphans:
            raise RuntimeError(f"Foreign-key integrity check failed: {', '.join(orphans)}")

    print("Migration committed and verified successfully.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Migrate MindMirror data from MySQL to Neon PostgreSQL.")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--dry-run", action="store_true", help="Run preflight checks and report counts only.")
    group.add_argument("--execute", action="store_true", help="Execute the data migration inside a transaction.")
    args = parser.parse_args()

    try:
        return run_migration(execute=args.execute)
    except Exception as exc:
        print(f"ERROR ({type(exc).__name__}): {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
