# Zero-Log Photo Resize & PDF Toolkit (`resize_service`)

비로그인 공개 환경에서 **사진 해상도·용량 맞춤 리사이징**과 **PDF 병합·분할·압축**을 제공하는 Zero-Log 웹 서비스입니다.

## 핵심 특징

* **허용 포맷 엄격 제한**: `png`, `jpg`, `jpeg`, `heic`, `pdf` (암호화된 PDF는 업로드 단계에서 즉시 거부)
* **완전 무흔적(Zero-Log) 데이터 관리**
  * 모든 임시 파일은 Docker **`tmpfs`(RAM 디스크)**에만 UUID 이름으로 저장 (원본 파일명 미저장)
  * 사진 EXIF(GPS·기기 정보)·XMP 및 PDF 작성자/생성기 메타데이터 변환 시 자동 제거
  * 페이지 이탈(`pagehide` → `navigator.sendBeacon`) 즉시 파일 삭제 + DB `ephemeral_sessions` **HARD DELETE**
  * 비정상 종료 대비 **15분 TTL** + 1분 주기 만료/고아 폴더 자동 정리
  * DB `daily_stats`에는 일별·기능별 익명 집계 카운트만 기록
* **다계층 보안**
  * 5단계 파일 검증(확장자 → 스트리밍 크기 상한 → 매직 바이트 → 파서 무결성/Decompression Bomb → 암호화 PDF/페이지 상한)
  * Ghostscript `-dSAFER` + 타임아웃 + Linux `rlimit` + 동시 실행 세마포어
  * 비루트(`10001`), 읽기 전용 루트(`read_only: true`), `cap_drop: [ALL]`, `noexec` `tmpfs` Docker 하드닝
  * Nginx(`X-Real-IP` 덮어쓰기) + 앱 이중 Rate Limit (앱은 일일 랜덤 Salt IP 해시만 메모리에 유지)

## 빠른 시작 (DB 초기화 & Docker 배포)

### 1. PostgreSQL 스키마 및 최소권한 계정 구성

관리자(`postgres`) 계정으로 최초 1회 실행합니다:

```bash
# 1) 스키마 및 한국 실무 프리셋 시드 적용
DB_HOST=your-db-host.example.com DB_PORT=5432 DB_NAME=your_db_name DB_USER=postgres DB_PASSWORD='...' DB_SSLMODE=require \
  python3 scripts/migrate.py

# 2) 런타임 전용 최소권한 계정(resize_app) 생성 (<DB_NAME>·비밀번호 교체 후 실행)
psql "host=your-db-host.example.com port=5432 dbname=your_db_name user=postgres sslmode=require" \
  -f scripts/setup_db_role.sql
```

DB 서버의 `pg_hba.conf`에서 앱 서버 IP만 TLS 접속을 허용하도록 제한하세요:

```text
hostssl <DB_NAME> resize_app <APP_SERVER_IP>/32 scram-sha-256
```

> **TLS 인증서 검증 강화**: DB 서버에 CA 인증서가 배치되어 있다면 `.env`에 `DB_SSLMODE=verify-full`을 설정하고 CA 인증서를 마운트하는 것을 권장합니다.

### 2. 환경 변수 준비 및 Docker 실행

```bash
cp .env.example .env
chmod 600 .env
# .env에 실제 DB 정보(resize_app 계정)와 랜덤 ADMIN_API_TOKEN 입력

cd deploy
docker compose up -d --build
```

### 3. Nginx 리버스 프록시 & 일일 백업

* `deploy/nginx.conf.example`을 참고해 HTTPS, `client_max_body_size 25m`, Rate Limit, `/api/admin/` IP 제한을 적용하세요.
* `scripts/backup_db.sh`를 `cron`에 등록해 영구 테이블(`presets`, `service_settings`, `daily_stats`)을 매일 백업하세요.

## API 요약

| 메서드 | 경로 | 설명 |
| --- | --- | --- |
| `GET` | `/` | 웹 UI |
| `GET` | `/api/health` | 서비스 상태 확인 (`ok` / `degraded`) |
| `GET` | `/api/presets` | 활성 사진 규격 프리셋 조회 |
| `POST/PUT/DELETE` | `/api/admin/presets` | 관리자 토큰(`Bearer`) 보호 프리셋 CRUD |
| `POST` | `/api/sessions/upload` | 파일 검증 및 단기 임시 세션 업로드 |
| `GET` | `/api/sessions/files` | 현재 세션 파일 메타 조회 |
| `DELETE` | `/api/sessions/files/{id}` | 단일 파일 즉시 삭제 |
| `POST` | `/api/sessions/cleanup` | `sendBeacon` 즉시 전체 삭제 + DB HARD DELETE |
| `POST` | `/api/images/resize` | 프리셋/커스텀 해상도·목표 KB 리사이징 (EXIF 제거) |
| `POST` | `/api/pdfs/merge` | PDF 순서 지정 병합 |
| `POST` | `/api/pdfs/split` | PDF 범위/단면/N페이지 분할 (다중 시 ZIP) |
| `POST` | `/api/pdfs/compress` | PDF 압축 (Ghostscript `-dSAFER`) |
