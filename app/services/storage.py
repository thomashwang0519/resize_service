from __future__ import annotations

import json
import os
import re
import shutil
import time
import uuid
from pathlib import Path
from threading import Lock
from typing import Any

from app.security import is_valid_file_id

_HASH_RE = re.compile(r"^[0-9a-f]{64}$")


class WorkspaceStorage:
    """tmpfs 기반 휘발성 세션 스토리지. 원본 파일명을 저장하지 않고 UUID만 사용합니다."""

    def __init__(self, root_dir: Path) -> None:
        self._root = root_dir.resolve()
        self._root.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self._root, 0o700)
        self._quota_lock = Lock()
        self._reserved_bytes = 0

    @property
    def root_dir(self) -> Path:
        return self._root

    def total_workspace_bytes(self) -> int:
        """전체 활성 세션이 점유 중인 임시 스토리지 총 바이트 수를 계산합니다."""
        if not self._root.exists():
            return 0
        total = 0
        try:
            for entry in self._root.iterdir():
                if not entry.is_dir():
                    continue
                for child in entry.iterdir():
                    try:
                        if child.is_file():
                            total += child.stat().st_size
                    except OSError:
                        continue
        except OSError:
            return total
        return total

    def try_reserve_bytes(self, delta: int, max_bytes: int) -> bool:
        """동시 다중 세션 업로드의 TOCTOU 쿼터 초과를 막기 위해 저장 전 바이트를 원자적으로 예약합니다."""
        with self._quota_lock:
            if self.total_workspace_bytes() + self._reserved_bytes + delta > max_bytes:
                return False
            self._reserved_bytes += delta
            return True

    def release_reserved_bytes(self, delta: int) -> None:
        with self._quota_lock:
            self._reserved_bytes = max(0, self._reserved_bytes - delta)

    def _session_dir(self, token_hash: str) -> Path:
        if not _HASH_RE.match(token_hash):
            raise ValueError("유효하지 않은 세션 해시입니다.")
        target = (self._root / token_hash).resolve()
        if not target.is_relative_to(self._root):
            raise ValueError("허용되지 않은 경로입니다.")
        return target

    def _meta_path(self, session_dir: Path) -> Path:
        return session_dir / "meta.json"

    def _read_meta(self, session_dir: Path) -> dict[str, dict[str, Any]]:
        meta_file = self._meta_path(session_dir)
        if not meta_file.exists():
            return {}
        try:
            return json.loads(meta_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}

    def _write_meta(self, session_dir: Path, meta: dict[str, dict[str, Any]]) -> None:
        meta_file = self._meta_path(session_dir)
        tmp_file = session_dir / ".meta.json.tmp"
        tmp_file.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        os.chmod(tmp_file, 0o600)
        os.replace(tmp_file, meta_file)

    def ensure_session_dir(self, token_hash: str) -> Path:
        sdir = self._session_dir(token_hash)
        sdir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(sdir, 0o700)
        return sdir

    def save_file(
        self,
        token_hash: str,
        *,
        ext: str,
        kind: str,
        data: bytes,
        width: int | None = None,
        height: int | None = None,
        page_count: int | None = None,
    ) -> dict[str, Any]:
        sdir = self.ensure_session_dir(token_hash)
        file_id = uuid.uuid4().hex
        stored_name = f"{file_id}.{ext}"
        file_path = (sdir / stored_name).resolve()
        if not file_path.is_relative_to(sdir):
            raise ValueError("허용되지 않은 파일 경로입니다.")

        file_path.write_bytes(data)
        os.chmod(file_path, 0o600)

        record: dict[str, Any] = {
            "file_id": file_id,
            "kind": kind,
            "ext": ext,
            "stored_name": stored_name,
            "size_bytes": len(data),
            "width": width,
            "height": height,
            "page_count": page_count,
        }
        meta = self._read_meta(sdir)
        meta[file_id] = record
        self._write_meta(sdir, meta)
        return {k: v for k, v in record.items() if k != "stored_name"}

    def list_files(self, token_hash: str) -> list[dict[str, Any]]:
        sdir = self._session_dir(token_hash)
        if not sdir.exists():
            return []
        meta = self._read_meta(sdir)
        return [{k: v for k, v in item.items() if k != "stored_name"} for item in meta.values()]

    def get_file(self, token_hash: str, file_id: str) -> tuple[Path, dict[str, Any]] | None:
        if not is_valid_file_id(file_id):
            return None
        sdir = self._session_dir(token_hash)
        if not sdir.exists():
            return None
        meta = self._read_meta(sdir)
        record = meta.get(file_id)
        if not record:
            return None
        path = (sdir / record["stored_name"]).resolve()
        if not path.is_relative_to(sdir) or not path.exists():
            return None
        return path, record

    def delete_file(self, token_hash: str, file_id: str) -> tuple[int, int] | None:
        """파일 1개를 삭제하고 남은 (file_count, total_bytes)를 반환합니다."""
        if not is_valid_file_id(file_id):
            return None
        sdir = self._session_dir(token_hash)
        if not sdir.exists():
            return None
        meta = self._read_meta(sdir)
        record = meta.pop(file_id, None)
        if not record:
            return None
        path = (sdir / record["stored_name"]).resolve()
        if path.is_relative_to(sdir) and path.exists():
            path.unlink(missing_ok=True)
        for thumb in sdir.glob(f"thumb_{file_id}_*.jpg"):
            if thumb.resolve().is_relative_to(sdir):
                thumb.unlink(missing_ok=True)
        self._write_meta(sdir, meta)
        remaining_count = len(meta)
        remaining_bytes = sum(int(item["size_bytes"]) for item in meta.values())
        return remaining_count, remaining_bytes

    def delete_session_dir(self, token_hash: str) -> None:
        try:
            sdir = self._session_dir(token_hash)
        except ValueError:
            return
        if sdir.exists():
            shutil.rmtree(sdir, ignore_errors=True)

    def sweep_orphan_dirs(self, active_hashes: set[str], min_age_seconds: int = 30) -> int:
        """DB에 존재하지 않는 고아 세션 폴더를 정리합니다."""
        removed = 0
        now = time.time()
        if not self._root.exists():
            return 0
        for entry in self._root.iterdir():
            if not entry.is_dir():
                continue
            if entry.name in active_hashes:
                continue
            try:
                age = now - entry.stat().st_mtime
                if age >= min_age_seconds:
                    shutil.rmtree(entry, ignore_errors=True)
                    removed += 1
            except OSError:
                continue
        return removed
