-- setup_db_role.sql
-- 관리자(postgres) 계정으로 대상 DB(<DB_NAME>)에 접속해 1회 실행하여
-- 앱 런타임용 최소권한 계정(resize_app)을 생성합니다.
-- 실행 전 <DB_NAME>과 비밀번호를 반드시 실제 값으로 교체하세요.

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'resize_app') THEN
        CREATE ROLE resize_app
            LOGIN
            NOSUPERUSER
            NOCREATEDB
            NOCREATEROLE
            NOINHERIT
            NOREPLICATION
            CONNECTION LIMIT 20
            PASSWORD 'CHANGE_ME_STRONG_PASSWORD';
    END IF;
END
$$;

REVOKE ALL ON DATABASE <DB_NAME> FROM PUBLIC;
GRANT CONNECT ON DATABASE <DB_NAME> TO resize_app;

REVOKE ALL ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO resize_app;

-- 테이블별 최소 권한 부여 (DDL/DROP/TRUNCATE 불가)
GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE presets TO resize_app;
GRANT USAGE, SELECT ON SEQUENCE presets_id_seq TO resize_app;

-- service_settings는 앱 런타임 읽기 전용
GRANT SELECT ON TABLE service_settings TO resize_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE ephemeral_sessions TO resize_app;
GRANT SELECT, INSERT, UPDATE ON TABLE daily_stats TO resize_app;
GRANT SELECT ON TABLE schema_migrations TO resize_app;

-- pg_hba.conf 권장 설정 (앱 서버 IP 및 DB명으로 교체):
-- hostssl <DB_NAME> resize_app <APP_SERVER_IP>/32 scram-sha-256
