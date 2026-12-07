-- 002_seed_presets.sql: 한국 실무 사진 규격 프리셋 및 기본 운영 설정 시드

INSERT INTO presets (code, name, category, width, height, max_size_kb, fit_mode, output_format, description, sort_order)
VALUES
    ('passport_kr',      '한국 여권사진 (3.5×4.5cm)',   'id_photo',   413,  531,  500,  'cover',   'jpeg', '외교부 온라인 여권 신청 규격 (413×531px, 500KB 이하)', 10),
    ('id_photo_35x45',   '증명사진 / 주민등록·운전면허', 'id_photo',   413,  531,  500,  'cover',   'jpeg', '정부24·도로교통공단 온라인 제출용 (3.5×4.5cm, 300DPI)', 20),
    ('half_card_30x40',  '반명함 사진 (3×4cm)',         'id_photo',   354,  472,  300,  'cover',   'jpeg', '이력서·자격증 원서 접수용 반명함 규격 (354×472px)', 30),
    ('job_portal_small', '채용사이트 소용량 증명',       'government', 300,  400,  100,  'cover',   'jpeg', '100KB 제한 채용·공공기관 포털 제출용', 40),
    ('gov_doc_attach',   '관공서 첨부 이미지 (가로 1200)', 'government', 1200, 1200, 500, 'contain', 'jpeg', '비율 유지 최대 1200px, 500KB 이하 경량화', 50),
    ('smartstore_thumb', '스마트스토어 대표이미지',      'sns',        1000, 1000, 1000, 'cover',   'jpeg', '정사각형 1000×1000px 상품 썸네일', 60),
    ('insta_square',     '인스타그램 정사각형',          'sns',        1080, 1080, 1000, 'cover',   'jpeg', '1:1 피드용 1080×1080px', 70),
    ('blog_web_hd',      '블로그·웹 본문 (가로 1280)',   'sns',        1280, 1280, 300,  'contain', 'jpeg', '웹 로딩 최적화 300KB 이하', 80)
ON CONFLICT (code) DO NOTHING;

INSERT INTO service_settings (key, value, description)
VALUES
    ('max_file_size_mb',    '20'::jsonb,    '단일 파일 업로드 최대 용량 (MB)'),
    ('max_session_size_mb', '50'::jsonb,    '세션당 누적 업로드 최대 용량 (MB)'),
    ('max_session_files',   '10'::jsonb,    '세션당 최대 파일 개수'),
    ('max_pdf_pages',       '100'::jsonb,   '단일 PDF 허용 최대 페이지 수'),
    ('session_ttl_minutes', '15'::jsonb,    '비활성 임시 세션 자동 만료 시간 (분)'),
    ('maintenance_mode',    'false'::jsonb, '서비스 점검 모드 활성화 여부')
ON CONFLICT (key) DO NOTHING;
