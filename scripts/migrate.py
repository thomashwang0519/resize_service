#!/usr/bin/env python3
"""migrations/*.sql 파일을 버전 순으로 멱등 적용하는 경량 마이그레이션 러너."""

from __future__ import annotations

import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

import psycopg

from app.config import load_settings


def run_migrations() -> None:
    settings = load_settings()
    migrations_dir = BASE_DIR / "migrations"
    sql_files = sorted(migrations_dir.glob("*.sql"))
    if not sql_files:
        print("적용할 마이그레이션 파일이 없습니다.")
        return

    with psycopg.connect(**settings.db_connect_kwargs()) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(77319042);")
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version    VARCHAR(64) PRIMARY KEY,
                    applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
                """
            )
            cur.execute("SELECT version FROM schema_migrations;")
            applied = {row[0] for row in cur.fetchall()}

            for path in sql_files:
                version = path.name
                if version in applied:
                    print(f"[SKIP] {version}")
                    continue
                sql = path.read_text(encoding="utf-8")
                cur.execute(sql)
                cur.execute(
                    "INSERT INTO schema_migrations (version) VALUES (%s) ON CONFLICT DO NOTHING;",
                    (version,),
                )
                print(f"[APPLY] {version}")
        conn.commit()
    print("마이그레이션 완료.")


if __name__ == "__main__":
    run_migrations()
