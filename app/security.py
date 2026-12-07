from __future__ import annotations

import hashlib
import hmac
import ipaddress
import re
import secrets
import time
from collections import deque
from datetime import date
from threading import Lock

from fastapi import HTTPException, Request

ALLOWED_IMAGE_EXTS = frozenset({"png", "jpg", "jpeg", "heic"})
ALLOWED_PDF_EXTS = frozenset({"pdf"})
ALLOWED_EXTS = ALLOWED_IMAGE_EXTS | ALLOWED_PDF_EXTS

HEIF_BRANDS = frozenset({b"heic", b"heix", b"hevc", b"hevx", b"mif1", b"msf1"})
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{32,128}$")
_UUID_RE = re.compile(r"^[0-9a-f]{32}$")


class FileValidationError(ValueError):
    """업로드 파일 확장자/매직바이트/구조 검증 실패."""


def generate_session_token() -> str:
    return secrets.token_urlsafe(32)


def is_valid_token_format(token: str | None) -> bool:
    return bool(token and _TOKEN_RE.match(token))


def hash_session_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def is_valid_file_id(file_id: str) -> bool:
    return bool(_UUID_RE.match(file_id))


def extract_and_validate_extension(filename: str | None) -> str:
    if not filename or "." not in filename:
        raise FileValidationError("파일 확장자가 없습니다. (허용: png, jpg, jpeg, heic, pdf)")
    ext = filename.rsplit(".", 1)[-1].strip().lower()
    if ext not in ALLOWED_EXTS:
        raise FileValidationError("지원하지 않는 파일 형식입니다. (허용: png, jpg, jpeg, heic, pdf)")
    return ext


def validate_magic_bytes(head: bytes, ext: str) -> str:
    """실제 파일 시그니처(매직 바이트)가 선언된 확장자와 일치하는지 검증합니다."""
    if len(head) < 12:
        raise FileValidationError("파일이 비어 있거나 손상되었습니다.")

    if ext == "png":
        if not head.startswith(b"\x89PNG\r\n\x1a\n"):
            raise FileValidationError("PNG 파일 시그니처가 일치하지 않습니다.")
        return "image"

    if ext in {"jpg", "jpeg"}:
        if not head.startswith(b"\xff\xd8\xff"):
            raise FileValidationError("JPEG 파일 시그니처가 일치하지 않습니다.")
        return "image"

    if ext == "heic":
        # ISO BMFF box: [4-byte size]['ftyp'][4-byte major brand]
        if head[4:8] != b"ftyp" or head[8:12] not in HEIF_BRANDS:
            raise FileValidationError("HEIC 파일 시그니처가 일치하지 않습니다.")
        return "image"

    if ext == "pdf":
        if not head.startswith(b"%PDF-"):
            raise FileValidationError("PDF 파일 시그니처가 일치하지 않습니다.")
        return "pdf"

    raise FileValidationError("지원하지 않는 파일 형식입니다.")


def _is_trusted_proxy_peer(peer: str) -> bool:
    if peer == "testclient":
        return True
    try:
        addr = ipaddress.ip_address(peer)
        return addr.is_loopback or addr.is_private
    except ValueError:
        return False


def extract_client_ip(request: Request, trust_proxy: bool = False) -> str:
    """로컬/내부 프록시 소켓에서 전달되고 유효한 IP 형식인 X-Real-IP만 신뢰합니다."""
    peer = request.client.host if request.client else ""
    if trust_proxy and _is_trusted_proxy_peer(peer):
        real_ip = request.headers.get("x-real-ip", "").strip()
        if real_ip and len(real_ip) <= 64:
            try:
                return str(ipaddress.ip_address(real_ip))
            except ValueError:
                pass
    return peer or "unknown"


class SlidingWindowRateLimiter:
    """원문 IP를 저장하지 않고 일일 랜덤 Salt로 해싱하여 메모리에서만 요청 횟수를 제한합니다."""

    # shortcut: 단일 프로세스 메모리 카운터; 다중 워커/다중 노드 확장 시 Redis로 교체
    def __init__(
        self, max_requests: int, window_seconds: int = 60, max_keys: int = 10_000
    ) -> None:
        self._max_requests = max(1, max_requests)
        self._window_seconds = window_seconds
        self._max_keys = max(64, max_keys)
        self._lock = Lock()
        self._salt_day = date.today()
        self._salt = secrets.token_bytes(32)
        self._hits: dict[str, deque[float]] = {}
        self._last_sweep = time.monotonic()

    def _hash_ip(self, raw_ip: str) -> str:
        today = date.today()
        if today != self._salt_day:
            self._salt_day = today
            self._salt = secrets.token_bytes(32)
            self._hits.clear()
        return hmac.new(self._salt, raw_ip.encode("utf-8"), hashlib.sha256).hexdigest()

    def _sweep_locked(self, now: float, cutoff: float) -> None:
        expired = [k for k, q in self._hits.items() if not q or q[-1] <= cutoff]
        for k in expired:
            del self._hits[k]
        while len(self._hits) >= self._max_keys:
            self._hits.pop(next(iter(self._hits)))
        self._last_sweep = now

    def check(self, raw_ip: str) -> tuple[bool, int]:
        now = time.monotonic()
        cutoff = now - self._window_seconds
        with self._lock:
            key = self._hash_ip(raw_ip)
            if (
                key not in self._hits
                and (
                    len(self._hits) >= self._max_keys
                    or now - self._last_sweep >= self._window_seconds
                )
            ):
                self._sweep_locked(now, cutoff)

            bucket = self._hits.get(key)
            if bucket is None:
                bucket = deque()
                self._hits[key] = bucket
            else:
                while bucket and bucket[0] <= cutoff:
                    bucket.popleft()

            if len(bucket) >= self._max_requests:
                retry_after = max(1, int(self._window_seconds - (now - bucket[0])) + 1)
                return False, retry_after
            bucket.append(now)
            return True, 0


def verify_admin_token(authorization: str | None, expected_token: str) -> None:
    """관리자 프리셋 API 보호 (토큰 미설정·예시값·32자 미만 시 Fail-Closed)."""
    if (
        not expected_token
        or len(expected_token) < 32
        or "change_me" in expected_token.lower()
    ):
        raise HTTPException(status_code=503, detail="관리자 API 토큰이 안전하게 설정되지 않았습니다.")
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="관리자 인증 토큰이 필요합니다.")
    provided = authorization.removeprefix("Bearer ").strip()
    if not hmac.compare_digest(provided, expected_token):
        raise HTTPException(status_code=401, detail="유효하지 않은 관리자 토큰입니다.")
