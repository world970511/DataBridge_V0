"""
기존 배포에도 필요한 테이블을 기동 시 자동 생성하는 모듈.

db/init.sql은 PostgreSQL 볼륨이 비어 있을 때만 실행되므로, 이미 운영 중인 배포에
새로 추가된 테이블과 컬럼은 이 모듈이 만듭니다.
"""

import logging

from db.connection import get_cursor
from privacy.store import ensure_privacy_schema

logger = logging.getLogger(__name__)

# UI와 worker가 동시에 기동해도 DDL이 겹치지 않도록 하는 advisory lock 키 (임의의 고정값)
_LOCK_KEY = 720511

_DDL = """
CREATE TABLE IF NOT EXISTS file_load_state (
    file_path    TEXT PRIMARY KEY,
    content_hash CHAR(64) NOT NULL,
    table_names  TEXT[] NOT NULL,
    loaded_at    TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS scheduler_state (
    id           INTEGER PRIMARY KEY CHECK (id = 1),
    enabled      BOOLEAN NOT NULL DEFAULT TRUE,
    heartbeat_at TIMESTAMPTZ
);
INSERT INTO scheduler_state (id) VALUES (1) ON CONFLICT (id) DO NOTHING;

CREATE TABLE IF NOT EXISTS chat_sessions (
    id          SERIAL PRIMARY KEY,
    user_id     VARCHAR(100) NOT NULL,
    title       VARCHAR(200),
    created_at  TIMESTAMPTZ DEFAULT NOW(),
    updated_at  TIMESTAMPTZ DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_chat_sessions_user ON chat_sessions(user_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS chat_messages (
    id          BIGSERIAL PRIMARY KEY,
    session_id  INTEGER NOT NULL REFERENCES chat_sessions(id) ON DELETE CASCADE,
    role        VARCHAR(20) NOT NULL,       -- 'user', 'assistant'
    content     TEXT,
    payload     JSONB,                      -- sql, intent, tables, data(최대 200행) 등
    created_at  TIMESTAMPTZ DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_chat_messages_session ON chat_messages(session_id, id);

-- 기본값이 loaded이므로 이미 적재된 기존 테이블은 다시 적재하지 않음
ALTER TABLE catalog_tables ADD COLUMN IF NOT EXISTS load_status VARCHAR(20) NOT NULL DEFAULT 'loaded';

ALTER TABLE batch_jobs ADD COLUMN IF NOT EXISTS job_type VARCHAR(50) NOT NULL DEFAULT 'sql';
ALTER TABLE batch_jobs ADD COLUMN IF NOT EXISTS params JSONB NOT NULL DEFAULT '{}';
"""


def ensure_runtime_schema():
    """누락된 테이블과 개인정보 보호용 계정을 생성. 여러 번 호출하거나 여러 프로세스가 동시에 호출해도 안전합니다."""
    with get_cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(%s)", (_LOCK_KEY,))
        cur.execute(_DDL)
        ensure_privacy_schema(cur)
    logger.info("Runtime schema ensured")
