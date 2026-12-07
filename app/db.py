from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from app.config import Settings


class DatabaseRepository:
    """PostgreSQL 전용 리포지토리. Zero-Log 원칙상 파일명/IP를 저장하지 않습니다."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._pool: ConnectionPool | None = None

    def open(self) -> None:
        if self._pool is not None:
            return
        self._pool = ConnectionPool(
            kwargs={**self._settings.db_connect_kwargs(), "row_factory": dict_row},
            min_size=1,
            max_size=10,
            open=True,
            timeout=5.0,
        )

    def close(self) -> None:
        if self._pool is not None:
            self._pool.close()
            self._pool = None

    def _get_pool(self) -> ConnectionPool:
        if self._pool is None:
            self.open()
        assert self._pool is not None
        return self._pool

    def health_check(self) -> bool:
        try:
            with self._get_pool().connection() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT 1;")
                    cur.fetchone()
            return True
        except Exception:
            return False

    # --- Presets ---

    def list_presets(self, active_only: bool = True) -> list[dict[str, Any]]:
        sql = """
            SELECT id, code, name, category, width, height, max_size_kb,
                   fit_mode, output_format, description, sort_order, is_active
            FROM presets
        """
        if active_only:
            sql += " WHERE is_active = TRUE"
        sql += " ORDER BY sort_order ASC, id ASC;"
        with self._get_pool().connection() as conn:
            with conn.cursor() as cur:
                cur.execute(sql)
                return list(cur.fetchall())

    def get_preset_by_code(self, code: str) -> dict[str, Any] | None:
        with self._get_pool().connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT id, code, name, category, width, height, max_size_kb,
                           fit_mode, output_format, description, sort_order, is_active
                    FROM presets
                    WHERE code = %s AND is_active = TRUE;
                    """,
                    (code,),
                )
                return cur.fetchone()

    def create_preset(self, data: dict[str, Any]) -> dict[str, Any]:
        with self._get_pool().connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO presets (
                        code, name, category, width, height, max_size_kb,
                        fit_mode, output_format, description, sort_order, is_active
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    RETURNING id, code, name, category, width, height, max_size_kb,
                              fit_mode, output_format, description, sort_order, is_active;
                    """,
                    (
                        data["code"],
                        data["name"],
                        data["category"],
                        data["width"],
                        data["height"],
                        data.get("max_size_kb"),
                        data["fit_mode"],
                        data["output_format"],
                        data.get("description", ""),
                        data.get("sort_order", 100),
                        data.get("is_active", True),
                    ),
                )
                row = cur.fetchone()
            conn.commit()
        assert row is not None
        return row

    def update_preset(self, preset_id: int, data: dict[str, Any]) -> dict[str, Any] | None:
        with self._get_pool().connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE presets
                    SET name = %s,
                        category = %s,
                        width = %s,
                        height = %s,
                        max_size_kb = %s,
                        fit_mode = %s,
                        output_format = %s,
                        description = %s,
                        sort_order = %s,
                        is_active = %s,
                        updated_at = NOW()
                    WHERE id = %s
                    RETURNING id, code, name, category, width, height, max_size_kb,
                              fit_mode, output_format, description, sort_order, is_active;
                    """,
                    (
                        data["name"],
                        data["category"],
                        data["width"],
                        data["height"],
                        data.get("max_size_kb"),
                        data["fit_mode"],
                        data["output_format"],
                        data.get("description", ""),
                        data.get("sort_order", 100),
                        data.get("is_active", True),
                        preset_id,
                    ),
                )
                row = cur.fetchone()
            conn.commit()
        return row

    def delete_preset(self, preset_id: int) -> bool:
        with self._get_pool().connection() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM presets WHERE id = %s;", (preset_id,))
                deleted = cur.rowcount > 0
            conn.commit()
        return deleted

    # --- Service Settings ---

    def get_service_settings(self) -> dict[str, Any]:
        with self._get_pool().connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT key, value FROM service_settings;")
                return {row["key"]: row["value"] for row in cur.fetchall()}

    # --- Ephemeral Sessions (HARD DELETE on leave or expiry) ---

    def create_session(self, token_hash: str, ttl_minutes: int) -> dict[str, Any]:
        expires_at = datetime.now(timezone.utc) + timedelta(minutes=ttl_minutes)
        with self._get_pool().connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO ephemeral_sessions (token_hash, file_count, total_bytes, expires_at)
                    VALUES (%s, 0, 0, %s)
                    RETURNING token_hash, file_count, total_bytes, created_at, expires_at;
                    """,
                    (token_hash, expires_at),
                )
                row = cur.fetchone()
            conn.commit()
        assert row is not None
        return row

    def get_active_session(self, token_hash: str) -> dict[str, Any] | None:
        with self._get_pool().connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT token_hash, file_count, total_bytes, created_at, expires_at
                    FROM ephemeral_sessions
                    WHERE token_hash = %s AND expires_at > NOW();
                    """,
                    (token_hash,),
                )
                return cur.fetchone()

    def update_session_usage(
        self, token_hash: str, file_count: int, total_bytes: int, ttl_minutes: int
    ) -> dict[str, Any] | None:
        expires_at = datetime.now(timezone.utc) + timedelta(minutes=ttl_minutes)
        with self._get_pool().connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE ephemeral_sessions
                    SET file_count = %s,
                        total_bytes = %s,
                        expires_at = %s
                    WHERE token_hash = %s AND expires_at > NOW()
                    RETURNING token_hash, file_count, total_bytes, created_at, expires_at;
                    """,
                    (file_count, total_bytes, expires_at, token_hash),
                )
                row = cur.fetchone()
            conn.commit()
        return row

    def delete_session(self, token_hash: str) -> bool:
        with self._get_pool().connection() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM ephemeral_sessions WHERE token_hash = %s;", (token_hash,))
                deleted = cur.rowcount > 0
            conn.commit()
        return deleted

    def delete_expired_sessions(self) -> list[str]:
        with self._get_pool().connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM ephemeral_sessions WHERE expires_at <= NOW() RETURNING token_hash;"
                )
                rows = cur.fetchall()
            conn.commit()
        return [r["token_hash"] for r in rows]

    def list_active_session_hashes(self) -> set[str]:
        with self._get_pool().connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT token_hash FROM ephemeral_sessions WHERE expires_at > NOW();")
                return {r["token_hash"] for r in cur.fetchall()}

    # --- Daily Anonymized Stats ---

    def record_daily_stat(
        self,
        operation: str,
        success: bool,
        input_bytes: int,
        output_bytes: int,
        processing_ms: int,
    ) -> None:
        with self._get_pool().connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO daily_stats (
                        stat_date, operation, success_count, error_count,
                        total_input_bytes, total_output_bytes, total_processing_ms
                    )
                    VALUES (CURRENT_DATE, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (stat_date, operation) DO UPDATE SET
                        success_count       = daily_stats.success_count + EXCLUDED.success_count,
                        error_count         = daily_stats.error_count + EXCLUDED.error_count,
                        total_input_bytes   = daily_stats.total_input_bytes + EXCLUDED.total_input_bytes,
                        total_output_bytes  = daily_stats.total_output_bytes + EXCLUDED.total_output_bytes,
                        total_processing_ms = daily_stats.total_processing_ms + EXCLUDED.total_processing_ms;
                    """,
                    (
                        operation,
                        1 if success else 0,
                        0 if success else 1,
                        max(0, input_bytes),
                        max(0, output_bytes),
                        max(0, processing_ms),
                    ),
                )
            conn.commit()
