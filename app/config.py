from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent.parent


def _parse_config_file(path: Path) -> dict[str, str]:
    raw: dict[str, str] = {}
    if not path.exists():
        return raw
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or (stripped.startswith("[") and stripped.endswith("]")):
            continue
        if "=" in stripped:
            key, value = stripped.split("=", 1)
            raw[key.strip().lower()] = value.strip()
    return raw


def _env_int(name: str, default: int) -> int:
    val = os.environ.get(name)
    return int(val) if val else default


def _env_bool(name: str, default: bool) -> bool:
    val = os.environ.get(name)
    if val is None:
        return default
    return val.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    db_host: str
    db_port: int
    db_name: str
    db_user: str
    db_password: str
    db_sslmode: str
    workspace_dir: Path
    admin_api_token: str
    max_file_size_mb: int = 20
    max_session_size_mb: int = 50
    max_workspace_size_mb: int = 200
    max_session_files: int = 10
    max_pdf_pages: int = 100
    max_image_pixels: int = 40_000_000
    session_ttl_minutes: int = 15
    rate_limit_per_minute: int = 30
    max_new_sessions_per_minute: int = 5
    heavy_job_concurrency: int = 2
    gs_timeout_seconds: int = 45
    trust_proxy_headers: bool = False

    @property
    def max_file_bytes(self) -> int:
        return self.max_file_size_mb * 1024 * 1024

    @property
    def max_session_bytes(self) -> int:
        return self.max_session_size_mb * 1024 * 1024

    @property
    def max_workspace_bytes(self) -> int:
        return self.max_workspace_size_mb * 1024 * 1024

    def db_connect_kwargs(self) -> dict[str, Any]:
        return {
            "host": self.db_host,
            "port": self.db_port,
            "dbname": self.db_name,
            "user": self.db_user,
            "password": self.db_password,
            "sslmode": self.db_sslmode,
            "connect_timeout": 5,
            "options": "-c statement_timeout=5000",
        }


def load_settings(config_path: Path | str | None = None) -> Settings:
    """환경변수를 최우선으로 로드하며, 명시된 CONFIG_PATH 또는 현재 폴더의 config.txt만 참조합니다."""
    candidate_paths: list[Path] = []
    if config_path:
        candidate_paths.append(Path(config_path))
    elif os.environ.get("CONFIG_PATH"):
        candidate_paths.append(Path(os.environ["CONFIG_PATH"]))
    else:
        candidate_paths.append(BASE_DIR / "config.txt")

    file_cfg: dict[str, str] = {}
    for p in candidate_paths:
        if p.exists():
            file_cfg = _parse_config_file(p)
            break

    db_host = os.environ.get("DB_HOST") or file_cfg.get("host", "localhost")
    db_port = int(os.environ.get("DB_PORT") or file_cfg.get("port", "5432"))
    db_name = os.environ.get("DB_NAME") or file_cfg.get("db", "resize_db")
    db_user = os.environ.get("DB_USER") or file_cfg.get("user", "resize_app")
    db_password = os.environ.get("DB_PASSWORD") or file_cfg.get("password", "")
    db_sslmode = os.environ.get("DB_SSLMODE") or file_cfg.get("sslmode", "verify-full")

    workspace = Path(os.environ.get("WORKSPACE_DIR", "/tmp/resize_service_workspace"))

    return Settings(
        db_host=db_host,
        db_port=db_port,
        db_name=db_name,
        db_user=db_user,
        db_password=db_password,
        db_sslmode=db_sslmode,
        workspace_dir=workspace,
        admin_api_token=os.environ.get("ADMIN_API_TOKEN", "").strip(),
        max_file_size_mb=_env_int("MAX_FILE_SIZE_MB", 20),
        max_session_size_mb=_env_int("MAX_SESSION_SIZE_MB", 50),
        max_workspace_size_mb=_env_int("MAX_WORKSPACE_SIZE_MB", 200),
        max_session_files=_env_int("MAX_SESSION_FILES", 10),
        max_pdf_pages=_env_int("MAX_PDF_PAGES", 100),
        max_image_pixels=_env_int("MAX_IMAGE_PIXELS", 40_000_000),
        session_ttl_minutes=_env_int("SESSION_TTL_MINUTES", 15),
        rate_limit_per_minute=_env_int("RATE_LIMIT_PER_MINUTE", 30),
        max_new_sessions_per_minute=_env_int("MAX_NEW_SESSIONS_PER_MINUTE", 5),
        heavy_job_concurrency=_env_int("HEAVY_JOB_CONCURRENCY", 2),
        gs_timeout_seconds=_env_int("GS_TIMEOUT_SECONDS", 45),
        trust_proxy_headers=_env_bool("TRUST_PROXY_HEADERS", False),
    )
