-- 001_init.sql: Zero-Log 이미지/PDF 변환 서비스 기본 스키마

CREATE TABLE IF NOT EXISTS schema_migrations (
    version    VARCHAR(64) PRIMARY KEY,
    applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 1) 사진 규격 프리셋
CREATE TABLE IF NOT EXISTS presets (
    id            SERIAL PRIMARY KEY,
    code          VARCHAR(50)  NOT NULL UNIQUE,
    name          VARCHAR(100) NOT NULL,
    category      VARCHAR(30)  NOT NULL DEFAULT 'custom',
    width         INTEGER      NOT NULL CHECK (width > 0 AND width <= 10000),
    height        INTEGER      NOT NULL CHECK (height > 0 AND height <= 10000),
    max_size_kb   INTEGER      CHECK (max_size_kb IS NULL OR max_size_kb > 0),
    fit_mode      VARCHAR(16)  NOT NULL DEFAULT 'cover'
                  CHECK (fit_mode IN ('contain', 'cover', 'exact')),
    output_format VARCHAR(10)  NOT NULL DEFAULT 'jpeg'
                  CHECK (output_format IN ('jpeg', 'png')),
    description   VARCHAR(255) NOT NULL DEFAULT '',
    sort_order    INTEGER      NOT NULL DEFAULT 100,
    is_active     BOOLEAN      NOT NULL DEFAULT TRUE,
    created_at    TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    updated_at    TIMESTAMPTZ  NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_presets_active_order
    ON presets (is_active, sort_order, id);

-- 2) 동적 운영 설정
CREATE TABLE IF NOT EXISTS service_settings (
    key         VARCHAR(64)  PRIMARY KEY,
    value       JSONB        NOT NULL,
    description VARCHAR(255) NOT NULL DEFAULT '',
    updated_at  TIMESTAMPTZ  NOT NULL DEFAULT NOW()
);

-- 3) 휘발성 세션 제어 (파일명·IP 없음, 페이지 이탈/TTL 만료 시 즉시 HARD DELETE)
CREATE TABLE IF NOT EXISTS ephemeral_sessions (
    token_hash  CHAR(64)    PRIMARY KEY,
    file_count  SMALLINT    NOT NULL DEFAULT 0 CHECK (file_count >= 0),
    total_bytes BIGINT      NOT NULL DEFAULT 0 CHECK (total_bytes >= 0),
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at  TIMESTAMPTZ NOT NULL
) WITH (
    autovacuum_vacuum_scale_factor = 0.05,
    autovacuum_analyze_scale_factor = 0.05
);

CREATE INDEX IF NOT EXISTS idx_ephemeral_sessions_expires
    ON ephemeral_sessions (expires_at);

-- 4) 일별 익명 집계 통계 (개인·파일 식별 정보 0%)
CREATE TABLE IF NOT EXISTS daily_stats (
    stat_date           DATE        NOT NULL,
    operation           VARCHAR(32) NOT NULL
                        CHECK (operation IN ('image_resize', 'pdf_merge', 'pdf_split', 'pdf_compress')),
    success_count       INTEGER     NOT NULL DEFAULT 0,
    error_count         INTEGER     NOT NULL DEFAULT 0,
    total_input_bytes   BIGINT      NOT NULL DEFAULT 0,
    total_output_bytes  BIGINT      NOT NULL DEFAULT 0,
    total_processing_ms BIGINT      NOT NULL DEFAULT 0,
    PRIMARY KEY (stat_date, operation)
);
