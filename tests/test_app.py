from __future__ import annotations

import io
import json
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from pypdf import PdfReader, PdfWriter

from app.config import Settings
from app.main import create_app


class InMemoryRepository:
    """테스트 전용 인메모리 DB 리포지토리 (실제 PostgreSQL 스키마 계약과 동일)."""

    def __init__(self) -> None:
        self.presets: dict[int, dict[str, Any]] = {
            1: {
                "id": 1,
                "code": "passport_kr",
                "name": "한국 여권사진",
                "category": "id_photo",
                "width": 413,
                "height": 531,
                "max_size_kb": 40,
                "fit_mode": "cover",
                "output_format": "jpeg",
                "description": "테스트 여권 규격",
                "sort_order": 10,
                "is_active": True,
            }
        }
        self._next_preset_id = 2
        self.sessions: dict[str, dict[str, Any]] = {}
        self.daily_stats: dict[str, dict[str, int]] = {}

    def open(self) -> None:
        pass

    def close(self) -> None:
        pass

    def health_check(self) -> bool:
        return True

    def list_presets(self, active_only: bool = True) -> list[dict[str, Any]]:
        rows = [p for p in self.presets.values() if (not active_only or p["is_active"])]
        return sorted(rows, key=lambda r: (r["sort_order"], r["id"]))

    def get_preset_by_code(self, code: str) -> dict[str, Any] | None:
        for p in self.presets.values():
            if p["code"] == code and p["is_active"]:
                return p
        return None

    def create_preset(self, data: dict[str, Any]) -> dict[str, Any]:
        if any(p["code"] == data["code"] for p in self.presets.values()):
            raise ValueError("duplicate key value violates unique constraint")
        row = {"id": self._next_preset_id, **data}
        self.presets[self._next_preset_id] = row
        self._next_preset_id += 1
        return row

    def update_preset(self, preset_id: int, data: dict[str, Any]) -> dict[str, Any] | None:
        existing = self.presets.get(preset_id)
        if not existing:
            return None
        updated = {**existing, **data, "id": preset_id, "code": existing["code"]}
        self.presets[preset_id] = updated
        return updated

    def delete_preset(self, preset_id: int) -> bool:
        return self.presets.pop(preset_id, None) is not None

    def create_session(self, token_hash: str, ttl_minutes: int) -> dict[str, Any]:
        now = datetime.now(timezone.utc)
        row = {
            "token_hash": token_hash,
            "file_count": 0,
            "total_bytes": 0,
            "created_at": now,
            "expires_at": now + timedelta(minutes=ttl_minutes),
        }
        self.sessions[token_hash] = row
        return row

    def get_active_session(self, token_hash: str) -> dict[str, Any] | None:
        row = self.sessions.get(token_hash)
        if not row or row["expires_at"] <= datetime.now(timezone.utc):
            return None
        return row

    def update_session_usage(
        self, token_hash: str, file_count: int, total_bytes: int, ttl_minutes: int
    ) -> dict[str, Any] | None:
        row = self.get_active_session(token_hash)
        if not row:
            return None
        row["file_count"] = file_count
        row["total_bytes"] = total_bytes
        row["expires_at"] = datetime.now(timezone.utc) + timedelta(minutes=ttl_minutes)
        return row

    def delete_session(self, token_hash: str) -> bool:
        return self.sessions.pop(token_hash, None) is not None

    def delete_expired_sessions(self) -> list[str]:
        now = datetime.now(timezone.utc)
        expired = [k for k, v in self.sessions.items() if v["expires_at"] <= now]
        for k in expired:
            del self.sessions[k]
        return expired

    def list_active_session_hashes(self) -> set[str]:
        now = datetime.now(timezone.utc)
        return {k for k, v in self.sessions.items() if v["expires_at"] > now}

    def record_daily_stat(
        self, operation: str, success: bool, input_bytes: int, output_bytes: int, processing_ms: int
    ) -> None:
        cur = self.daily_stats.setdefault(
            operation,
            {"success": 0, "error": 0, "in": 0, "out": 0, "ms": 0},
        )
        cur["success" if success else "error"] += 1
        cur["in"] += input_bytes
        cur["out"] += output_bytes
        cur["ms"] += processing_ms


def _make_jpeg_with_exif(width: int = 1200, height: int = 900) -> bytes:
    img = Image.effect_noise((width, height), 80).convert("RGB")
    exif = Image.Exif()
    exif[0x010F] = "SecretCameraMake"
    exif[0x0110] = "SecretPhoneModel"
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=95, exif=exif.tobytes())
    return buf.getvalue()


def _make_pdf(pages: int = 2, *, author: str = "홍길동", encrypt: bool = False) -> bytes:
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=595, height=842)
    writer.add_metadata({"/Author": author, "/Title": "민감문서"})
    if encrypt:
        writer.encrypt("secret123")
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _build_client(
    tmp_path: Path,
    *,
    admin_token: str = "s3cr3t-admin-t0k3n-with-at-least-32-chars!!",
    rate_limit: int = 100,
    max_session_files: int = 10,
    max_workspace_size_mb: int = 50,
    max_new_sessions_per_minute: int = 20,
    max_image_pixels: int = 40_000_000,
    trust_proxy_headers: bool = False,
) -> tuple[TestClient, InMemoryRepository, Path]:
    ws = tmp_path / "workspace"
    cfg = Settings(
        db_host="localhost",
        db_port=5432,
        db_name="test_db",
        db_user="resize_app",
        db_password="",
        db_sslmode="verify-full",
        workspace_dir=ws,
        admin_api_token=admin_token,
        max_file_size_mb=5,
        max_session_size_mb=10,
        max_workspace_size_mb=max_workspace_size_mb,
        max_session_files=max_session_files,
        max_pdf_pages=10,
        max_image_pixels=max_image_pixels,
        rate_limit_per_minute=rate_limit,
        max_new_sessions_per_minute=max_new_sessions_per_minute,
        trust_proxy_headers=trust_proxy_headers,
    )
    repo = InMemoryRepository()
    app = create_app(settings=cfg, repo=repo, enable_cleanup_loop=False)
    return TestClient(app), repo, ws


def test_security_headers_and_index(tmp_path: Path) -> None:
    client, _, _ = _build_client(tmp_path)
    res = client.get("/")
    assert res.status_code == 200
    assert res.headers["x-content-type-options"] == "nosniff"
    assert res.headers["x-frame-options"] == "DENY"
    assert res.headers["referrer-policy"] == "no-referrer"
    assert "script-src 'self'" in res.headers["content-security-policy"]


def test_file_format_and_magic_byte_validation(tmp_path: Path) -> None:
    client, repo, ws = _build_client(tmp_path)

    # 1) 비허용 확장자 거부
    res = client.post("/api/sessions/upload", files=[("files", ("evil.svg", b"<svg></svg>", "image/svg+xml"))])
    assert res.status_code == 400

    # 2) 확장자 위조 (.jpg로 위장한 HTML) 거부
    res = client.post("/api/sessions/upload", files=[("files", ("fake.jpg", b"<html><script>alert(1)</script></html>", "image/jpeg"))])
    assert res.status_code == 400
    assert "시그니처" in res.json()["detail"]

    # 3) 확장자 위조 (.heic 위장) 거부
    res = client.post("/api/sessions/upload", files=[("files", ("fake.heic", b"not-a-heic-file-at-all", "image/heic"))])
    assert res.status_code == 400

    # 4) 암호화 PDF 업로드 즉시 거부
    encrypted = _make_pdf(pages=2, encrypt=True)
    res = client.post("/api/sessions/upload", files=[("files", ("locked.pdf", encrypted, "application/pdf"))])
    assert res.status_code == 400
    assert "암호화" in res.json()["detail"]

    # 실패한 업로드로 생성된 잔여 세션/폴더가 없어야 함
    assert len(repo.sessions) == 0
    assert list(ws.iterdir()) == []


def test_image_resize_target_kb_exif_strip_and_zero_log(tmp_path: Path) -> None:
    client, repo, ws = _build_client(tmp_path)
    raw_jpg = _make_jpeg_with_exif(1200, 900)
    assert len(raw_jpg) > 40 * 1024

    # 민감한 원본 파일명으로 업로드
    up = client.post(
        "/api/sessions/upload",
        files=[("files", ("홍길동_주민등록증_원본.jpg", raw_jpg, "image/jpeg"))],
    )
    assert up.status_code == 200
    body = up.json()
    token = body["session_token"]
    file_id = body["files"][0]["file_id"]

    # Zero-Log 검증: 서버 tmpfs 메타데이터에 원본 파일명이 전혀 저장되지 않아야 함
    meta_files = list(ws.rglob("meta.json"))
    assert len(meta_files) == 1
    meta_text = meta_files[0].read_text(encoding="utf-8")
    assert "홍길동" not in meta_text
    assert "주민등록증" not in meta_text

    # 여권 프리셋(413x531, cover, <=40KB)으로 리사이징
    res = client.post(
        "/api/images/resize",
        headers={"X-Session-Token": token},
        json={"file_id": file_id, "preset_code": "passport_kr"},
    )
    assert res.status_code == 200
    assert res.headers["content-security-policy"] == "sandbox"
    assert res.headers["content-disposition"].startswith("attachment;")
    assert len(res.content) <= 40 * 1024

    out_img = Image.open(io.BytesIO(res.content))
    assert out_img.size == (413, 531)
    # EXIF 메타데이터가 완전히 제거되었는지 확인
    assert len(out_img.getexif()) == 0
    assert repo.daily_stats["image_resize"]["success"] == 1


def test_pdf_merge_split_compress_and_metadata_scrub(tmp_path: Path) -> None:
    client, repo, _ = _build_client(tmp_path)
    pdf1 = _make_pdf(pages=2, author="SecretAuthor1")
    pdf2 = _make_pdf(pages=3, author="SecretAuthor2")

    up = client.post(
        "/api/sessions/upload",
        files=[
            ("files", ("a.pdf", pdf1, "application/pdf")),
            ("files", ("b.pdf", pdf2, "application/pdf")),
        ],
    )
    assert up.status_code == 200
    token = up.json()["session_token"]
    fid1, fid2 = up.json()["files"][0]["file_id"], up.json()["files"][1]["file_id"]

    # 1) 병합 (2p + 3p = 5p) + 메타데이터 제거 확인
    merged_res = client.post(
        "/api/pdfs/merge",
        headers={"X-Session-Token": token},
        json={"file_ids": [fid1, fid2]},
    )
    assert merged_res.status_code == 200
    merged_reader = PdfReader(io.BytesIO(merged_res.content))
    assert len(merged_reader.pages) == 5
    assert not (merged_reader.metadata and merged_reader.metadata.get("/Author"))

    # 2) 분할 - 단일 범위(1-2) -> PDF 반환
    split_one = client.post(
        "/api/pdfs/split",
        headers={"X-Session-Token": token},
        json={"file_id": fid2, "mode": "ranges", "ranges": "1-2"},
    )
    assert split_one.status_code == 200
    assert split_one.headers["content-type"] == "application/pdf"
    assert len(PdfReader(io.BytesIO(split_one.content)).pages) == 2

    # 3) 분할 - 1페이지씩 -> ZIP 반환
    split_zip = client.post(
        "/api/pdfs/split",
        headers={"X-Session-Token": token},
        json={"file_id": fid2, "mode": "every_page"},
    )
    assert split_zip.status_code == 200
    assert split_zip.headers["content-type"] == "application/zip"
    with zipfile.ZipFile(io.BytesIO(split_zip.content)) as zf:
        assert len(zf.namelist()) == 3

    # 4) 압축 + 메타데이터 제거
    comp = client.post(
        "/api/pdfs/compress",
        headers={"X-Session-Token": token},
        json={"file_id": fid2, "level": "balanced"},
    )
    assert comp.status_code == 200
    comp_reader = PdfReader(io.BytesIO(comp.content))
    assert len(comp_reader.pages) == 3
    assert not (comp_reader.metadata and comp_reader.metadata.get("/Author"))

    assert repo.daily_stats["pdf_merge"]["success"] == 1
    assert repo.daily_stats["pdf_split"]["success"] == 2
    assert repo.daily_stats["pdf_compress"]["success"] == 1


def test_session_isolation_and_sendbeacon_cleanup(tmp_path: Path) -> None:
    client, repo, ws = _build_client(tmp_path)
    pdf = _make_pdf(pages=1)

    up_a = client.post("/api/sessions/upload", files=[("files", ("a.pdf", pdf, "application/pdf"))])
    up_b = client.post("/api/sessions/upload", files=[("files", ("b.pdf", pdf, "application/pdf"))])
    token_a, fid_a = up_a.json()["session_token"], up_a.json()["files"][0]["file_id"]
    token_b = up_b.json()["session_token"]

    # IDOR 방어: 세션 B가 세션 A의 file_id 접근 시 404
    idor = client.post(
        "/api/pdfs/compress",
        headers={"X-Session-Token": token_b},
        json={"file_id": fid_a, "level": "balanced"},
    )
    assert idor.status_code == 404

    # sendBeacon 시뮬레이션: 커스텀 헤더 없이 JSON body로 cleanup 호출
    clean = client.post(
        "/api/sessions/cleanup",
        content=json.dumps({"token": token_a}),
        headers={"Content-Type": "application/json"},
    )
    assert clean.status_code == 204
    assert len(repo.sessions) == 1  # 세션 A는 HARD DELETE, 세션 B만 잔존

    # 삭제된 세션 A 재조회 시 404
    after = client.get("/api/sessions/files", headers={"X-Session-Token": token_a})
    assert after.status_code == 404

    # 세션 B도 정리하면 tmpfs 완전 비어있음
    client.post("/api/sessions/cleanup", headers={"X-Session-Token": token_b})
    assert len(repo.sessions) == 0
    assert list(ws.iterdir()) == []


def test_admin_preset_auth_and_rate_limit(tmp_path: Path) -> None:
    # 토큰 미설정·짧은 토큰·CHANGE_ME 예시값 유지 시 모두 Fail-Closed (503)
    for weak_token in ("", "short-token", "CHANGE_ME_LONG_RANDOM_TOKEN_WITH_32_CHARS"):
        client_no_admin, _, _ = _build_client(tmp_path / f"weak_{len(weak_token)}", admin_token=weak_token)
        res = client_no_admin.post(
            "/api/admin/presets",
            headers={"Authorization": f"Bearer {weak_token}"},
            json={"code": "test_p", "name": "테스트", "width": 500, "height": 500},
        )
        assert res.status_code == 503

    # 관리자 CRUD + Rate Limit 테스트 (cleanup은 전용 별도 버킷 사용)
    strong_token = "adm1n-strong-random-secret-token-32chars!!"
    client, _, _ = _build_client(tmp_path / "b", admin_token=strong_token, rate_limit=3)
    bad = client.post(
        "/api/admin/presets",
        headers={"Authorization": "Bearer wrong"},
        json={"code": "test_p", "name": "테스트", "width": 500, "height": 500},
    )
    assert bad.status_code == 401

    ok = client.post(
        "/api/admin/presets",
        headers={"Authorization": f"Bearer {strong_token}"},
        json={"code": "custom_id", "name": "커스텀", "category": "custom", "width": 600, "height": 800, "max_size_kb": 200},
    )
    assert ok.status_code == 201
    preset_id = ok.json()["preset"]["id"]

    # 3번째 요청 (GET /api/presets) 성공
    assert client.get("/api/presets").status_code == 200
    # 4번째 요청은 Rate Limit 초과 -> 429
    limited = client.get("/api/presets")
    assert limited.status_code == 429
    assert "retry-after" in limited.headers

    # Rate Limit에 걸려도 /api/sessions/cleanup은 항상 허용 (204)
    assert client.post("/api/sessions/cleanup", content=json.dumps({"token": "x" * 40})).status_code == 204
    assert preset_id >= 2


def test_heic_upload_and_convert_to_jpeg(tmp_path: Path) -> None:
    pillow_heif = pytest.importorskip("pillow_heif")
    pillow_heif.register_heif_opener()

    img = Image.new("RGB", (600, 600), color=(40, 120, 210))
    buf = io.BytesIO()
    img.save(buf, format="HEIF")
    heic_bytes = buf.getvalue()

    client, _, _ = _build_client(tmp_path)
    up = client.post(
        "/api/sessions/upload",
        files=[("files", ("iphone_photo.heic", heic_bytes, "image/heic"))],
    )
    assert up.status_code == 200
    token = up.json()["session_token"]
    fid = up.json()["files"][0]["file_id"]

    res = client.post(
        "/api/images/resize",
        headers={"X-Session-Token": token},
        json={"file_id": fid, "width": 300, "height": 300, "fit_mode": "contain", "output_format": "jpeg"},
    )
    assert res.status_code == 200
    assert res.headers["content-type"] == "image/jpeg"
    out = Image.open(io.BytesIO(res.content))
    assert out.size == (300, 300)


def test_hardened_health_xff_spoof_and_atomic_upload(tmp_path: Path) -> None:
    client, repo, ws = _build_client(tmp_path, rate_limit=2, trust_proxy_headers=True)

    # 1) /api/health는 최소 상태만 반환 (내부 스택 비노출)
    health = client.get("/api/health")
    assert health.status_code == 200
    assert health.json() == {"status": "ok"}

    # 2) 다중 파일 업로드 중 2번째 파일이 실패하면 1번째 유효 파일도 저장되지 않음 (원자성)
    good_pdf = _make_pdf(pages=1)
    bad_jpg = b"<html>not-a-jpg</html>"
    up = client.post(
        "/api/sessions/upload",
        files=[
            ("files", ("good.pdf", good_pdf, "application/pdf")),
            ("files", ("bad.jpg", bad_jpg, "image/jpeg")),
        ],
    )
    assert up.status_code == 400
    assert len(repo.sessions) == 0
    assert list(ws.iterdir()) == []

    # 3) trust_proxy_headers=True 환경에서 X-Forwarded-For 위조로 Rate Limit 우회 불가 (유효 X-Real-IP 기준)
    assert client.get("/api/presets", headers={"X-Real-IP": "198.51.100.10", "X-Forwarded-For": "1.1.1.1"}).status_code == 200
    assert client.get("/api/presets", headers={"X-Real-IP": "198.51.100.10", "X-Forwarded-For": "2.2.2.2"}).status_code == 200
    blocked = client.get("/api/presets", headers={"X-Real-IP": "198.51.100.10", "X-Forwarded-For": "3.3.3.3"})
    assert blocked.status_code == 429

    # 4) 기본값(trust_proxy_headers=False)에서는 X-Real-IP 자체를 위조해도 Rate Limit 우회 불가
    direct_client, _, _ = _build_client(tmp_path / "direct", rate_limit=2, trust_proxy_headers=False)
    assert direct_client.get("/api/presets", headers={"X-Real-IP": "203.0.113.1"}).status_code == 200
    assert direct_client.get("/api/presets", headers={"X-Real-IP": "203.0.113.2"}).status_code == 200
    assert direct_client.get("/api/presets", headers={"X-Real-IP": "203.0.113.3"}).status_code == 429


def test_security_amplification_scrub_quotas_and_body_limits(tmp_path: Path) -> None:
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject, TextStringObject

    client, _, ws = _build_client(
        tmp_path,
        max_workspace_size_mb=1,
        max_new_sessions_per_minute=3,
        max_image_pixels=250_000,
    )
    # 1) 워크스페이스 디렉토리 권한 0700 확인
    assert (ws.stat().st_mode & 0o777) == 0o700

    # 2) cleanup 본문 4KB 초과 즉시 차단 (413)
    too_big_cleanup = client.post("/api/sessions/cleanup", content=b"x" * 5000)
    assert too_big_cleanup.status_code == 413

    # 3) 페이지 단위 XMP 메타데이터 + PDF JavaScript 액션이 포함된 PDF 생성 및 완전 제거 검증
    writer = PdfWriter()
    for _ in range(4):
        page = writer.add_blank_page(200, 200)
        xmp = DecodedStreamObject()
        xmp.set_data(b"<x:xmpmeta>HiddenPagePII_778899</x:xmpmeta>")
        page[NameObject("/Metadata")] = writer._add_object(xmp)
        page[NameObject("/AA")] = DictionaryObject(
            {
                NameObject("/O"): DictionaryObject(
                    {
                        NameObject("/S"): NameObject("/JavaScript"),
                        NameObject("/JS"): TextStringObject("app.alert('xss')"),
                    }
                )
            }
        )
    pdf_buf = io.BytesIO()
    writer.write(pdf_buf)
    dirty_pdf = pdf_buf.getvalue()

    up = client.post("/api/sessions/upload", files=[("files", ("dirty.pdf", dirty_pdf, "application/pdf"))])
    assert up.status_code == 200
    token = up.json()["session_token"]
    pdf_id = up.json()["files"][0]["file_id"]

    # 저장된 세션 폴더/파일 권한 검증 (0700 / 0600)
    session_dirs = [p for p in ws.iterdir() if p.is_dir()]
    assert len(session_dirs) == 1
    assert (session_dirs[0].stat().st_mode & 0o777) == 0o700
    for fpath in session_dirs[0].iterdir():
        assert (fpath.stat().st_mode & 0o777) == 0o600

    # 4) 동일 file_id 중복 병합 증폭 차단
    dup_merge = client.post(
        "/api/pdfs/merge",
        headers={"X-Session-Token": token},
        json={"file_ids": [pdf_id, pdf_id]},
    )
    assert dup_merge.status_code == 400
    assert "중복" in dup_merge.json()["detail"]

    # 5) PDF 분할 ranges 중복 증폭 차단 (max_pdf_pages=10 초과)
    amp_split = client.post(
        "/api/pdfs/split",
        headers={"X-Session-Token": token},
        json={"file_id": pdf_id, "mode": "ranges", "ranges": "1-4,1-4,1-4"},
    )
    assert amp_split.status_code == 400

    # 6) 정상 분할 후 페이지 단위 XMP 원문 바이트, JavaScript 액션, Producer Info 모두 0% 잔존 확인
    clean_split = client.post(
        "/api/pdfs/split",
        headers={"X-Session-Token": token},
        json={"file_id": pdf_id, "mode": "ranges", "ranges": "1-2"},
    )
    assert clean_split.status_code == 200
    assert b"HiddenPagePII_778899" not in clean_split.content
    assert b"/JavaScript" not in clean_split.content
    clean_reader = PdfReader(io.BytesIO(clean_split.content))
    assert clean_reader.metadata is None

    # 7) 이미지 픽셀 상한(250,000px): 1.5배 크기(600x600=360,000px) 업로드 선제 차단 및 리사이즈 출력 역증폭 차단
    oversize_buf = io.BytesIO()
    Image.new("RGB", (600, 600)).save(oversize_buf, format="PNG")
    over_up = client.post(
        "/api/sessions/upload",
        headers={"X-Session-Token": token},
        files=[("files", ("over.png", oversize_buf.getvalue(), "image/png"))],
    )
    assert over_up.status_code == 400

    ok_img_buf = io.BytesIO()
    Image.new("RGB", (200, 200)).save(ok_img_buf, format="PNG")
    img_up = client.post(
        "/api/sessions/upload",
        headers={"X-Session-Token": token},
        files=[("files", ("ok.png", ok_img_buf.getvalue(), "image/png"))],
    )
    assert img_up.status_code == 200
    img_id = img_up.json()["files"][0]["file_id"]

    upscale_bomb = client.post(
        "/api/images/resize",
        headers={"X-Session-Token": token},
        json={"file_id": img_id, "width": 1000, "height": 1000, "fit_mode": "exact", "output_format": "png"},
    )
    assert upscale_bomb.status_code == 400

    # 8) 신규 세션 생성 제한(분당 3회) 및 전역 워크스페이스 쿼터(1MB) 초과 시 503 차단 확인
    statuses = []
    for _ in range(4):
        r = client.post(
            "/api/sessions/upload",
            files=[("files", ("small.png", ok_img_buf.getvalue(), "image/png"))],
        )
        statuses.append(r.status_code)
    assert 429 in statuses

    ws_full_client, _, _ = _build_client(tmp_path / "ws_quota", max_workspace_size_mb=1)
    big_img_buf = io.BytesIO()
    Image.effect_noise((1200, 1000), 100).convert("RGB").save(big_img_buf, format="PNG", compress_level=0)
    raw_over_1mb = big_img_buf.getvalue()
    assert len(raw_over_1mb) > 1024 * 1024
    quota_res = ws_full_client.post(
        "/api/sessions/upload",
        files=[("files", ("huge.png", raw_over_1mb, "image/png"))],
    )
    assert quota_res.status_code == 503

    # 9) 관리자 프리셋도 max_image_pixels 초과 해상도(10000x10000) 생성 거부 및 정수 오버플로우 ID 차단
    admin_hdr = {"Authorization": "Bearer s3cr3t-admin-t0k3n-with-at-least-32-chars!!"}
    over_preset = ws_full_client.post(
        "/api/admin/presets",
        headers=admin_hdr,
        json={"code": "huge_preset", "name": "초과", "width": 10000, "height": 10000},
    )
    assert over_preset.status_code == 400
    overflow_id = ws_full_client.delete("/api/admin/presets/99999999999999", headers=admin_hdr)
    assert overflow_id.status_code == 422


def test_favicon_footer_pdf_previews_and_extract_selected(tmp_path: Path) -> None:
    client, _, ws = _build_client(tmp_path)

    # 1) 상단 브랜드 바·파비콘·하단 GitHub 링크 노출 확인
    index = client.get("/")
    assert index.status_code == 200
    assert '/static/favicon.svg' in index.text
    assert 'https://github.com/thomashwang0519' in index.text
    assert 'DocuFrame' in index.text

    fav_svg = client.get("/static/favicon.svg")
    assert fav_svg.status_code == 200
    assert "<svg" in fav_svg.text

    fav_ico = client.get("/favicon.ico")
    assert fav_ico.status_code == 200
    assert "<svg" in fav_ico.text
    assert client.head("/favicon.ico").status_code == 200
    assert "/static/styles.css?v=" in index.text
    assert "/static/app.js?v=" in index.text

    # 2) 4페이지 PDF 업로드 후 페이지별 미리보기 조회 & 타 세션 IDOR 차단
    pdf_4p = _make_pdf(pages=4, author="PreviewAuthor")
    up_a = client.post("/api/sessions/upload", files=[("files", ("doc.pdf", pdf_4p, "application/pdf"))])
    assert up_a.status_code == 200
    token_a = up_a.json()["session_token"]
    fid_a = up_a.json()["files"][0]["file_id"]

    prev = client.get(f"/api/pdfs/{fid_a}/previews?start=1&end=10", headers={"X-Session-Token": token_a})
    assert prev.status_code == 200
    prev_body = prev.json()
    assert prev_body["total_pages"] == 4
    assert len(prev_body["pages"]) == 4
    assert prev_body["pages"][0]["page"] == 1
    assert prev_body["pages"][0]["image"].startswith("data:image/jpeg;base64,")

    # 타 세션 토큰으로 미리보기 조회 시 404 차단
    up_b = client.post("/api/sessions/upload", files=[("files", ("other.pdf", pdf_4p, "application/pdf"))])
    token_b = up_b.json()["session_token"]
    idor_prev = client.get(f"/api/pdfs/{fid_a}/previews?start=1&end=4", headers={"X-Session-Token": token_b})
    assert idor_prev.status_code == 404

    # 3) 선택한 불연속 페이지(1, 3, 4)만 단일 PDF로 합쳐서 추출 (mode='extract') + 메타데이터 제거 확인
    extracted = client.post(
        "/api/pdfs/split",
        headers={"X-Session-Token": token_a},
        json={"file_id": fid_a, "mode": "extract", "ranges": "1, 3-4"},
    )
    assert extracted.status_code == 200
    assert extracted.headers["content-type"] == "application/pdf"
    assert 'filename="selected_pages.pdf"' in extracted.headers["content-disposition"]
    ext_reader = PdfReader(io.BytesIO(extracted.content))
    assert len(ext_reader.pages) == 3
    assert ext_reader.metadata is None

    # 4) 파일 개별 삭제 시 캐시된 썸네일 파일(thumb_<fid>_*.jpg)도 함께 정리되는지 확인
    assert list(ws.rglob(f"thumb_{fid_a}_*.jpg"))
    del_res = client.delete(f"/api/sessions/files/{fid_a}", headers={"X-Session-Token": token_a})
    assert del_res.status_code == 200
    assert list(ws.rglob(f"thumb_{fid_a}_*.jpg")) == []


def test_pdf_scrub_chained_js_and_file_attachments(tmp_path: Path) -> None:
    from pypdf.generic import ArrayObject, DecodedStreamObject, DictionaryObject, NameObject, TextStringObject

    writer = PdfWriter()
    page = writer.add_blank_page(200, 200)
    # 겉은 URI 링크, /Next 체인 안에 JavaScript를 숨긴 주석
    chained_link = DictionaryObject({
        NameObject("/Type"): NameObject("/Annot"),
        NameObject("/Subtype"): NameObject("/Link"),
        NameObject("/Rect"): ArrayObject([]),
        NameObject("/A"): DictionaryObject({
            NameObject("/S"): NameObject("/URI"),
            NameObject("/URI"): TextStringObject("https://example.com"),
            NameObject("/Next"): ArrayObject([DictionaryObject({
                NameObject("/S"): NameObject("/JavaScript"),
                NameObject("/JS"): TextStringObject("app.alert('chained')"),
            })]),
        }),
    })
    # 페이지 첨부파일 주석에 숨긴 데이터
    payload = DecodedStreamObject()
    payload.set_data(b"HIDDEN_ATTACHMENT_PII_4455")
    attachment = DictionaryObject({
        NameObject("/Type"): NameObject("/Annot"),
        NameObject("/Subtype"): NameObject("/FileAttachment"),
        NameObject("/Rect"): ArrayObject([]),
        NameObject("/FS"): DictionaryObject({
            NameObject("/Type"): NameObject("/Filespec"),
            NameObject("/F"): TextStringObject("secret.txt"),
            NameObject("/EF"): DictionaryObject({NameObject("/F"): writer._add_object(payload)}),
        }),
    })
    page[NameObject("/Annots")] = ArrayObject([writer._add_object(chained_link), writer._add_object(attachment)])
    buf = io.BytesIO()
    writer.write(buf)

    client, _, _ = _build_client(tmp_path)
    up = client.post("/api/sessions/upload", files=[("files", ("dirty.pdf", buf.getvalue(), "application/pdf"))])
    assert up.status_code == 200
    res = client.post(
        "/api/pdfs/split",
        headers={"X-Session-Token": up.json()["session_token"]},
        json={"file_id": up.json()["files"][0]["file_id"], "mode": "extract", "ranges": "1"},
    )
    assert res.status_code == 200
    assert b"/JavaScript" not in res.content
    assert b"HIDDEN_ATTACHMENT_PII_4455" not in res.content
    annots = [a.get_object() for a in PdfReader(io.BytesIO(res.content)).pages[0].get("/Annots", [])]
    assert all(a.get("/Subtype") != "/FileAttachment" for a in annots)
    assert all("/A" not in a for a in annots)




