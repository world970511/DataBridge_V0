"""
대화 이력 저장소 모듈 — 채팅 세션과 메시지를 PostgreSQL에 영속화.

Streamlit session_state는 새로고침·WebSocket 재연결 시 초기화되므로,
대화 맥락(agent.conversation)을 유지하려면 이력을 DB에 저장해야 합니다.
사용자별로 여러 대화 세션을 두고, 세션을 다시 열면 이전 메시지와 맥락이 복원됩니다.

테이블 스키마 (db/runtime_schema.py가 기동 시 생성):
    chat_sessions  (id, user_id, title, created_at, updated_at)
    chat_messages  (id, session_id, role, content, payload JSONB, created_at)

payload에는 UI 복원과 맥락 추출에 필요한 필드(sql, intent, tables, data 일부 등)를 저장합니다.
조회 결과 행은 _MAX_STORED_ROWS까지만 저장합니다.
질문과 답변에 직접 적힌 번호와 이메일은 감사 로그와 같이 가려서 저장합니다.

조회 결과에는 그때 가림 처리된 값이 들어 있습니다. 이후 관리자가 가림 대상 컬럼을 추가하면
이전 결과에는 원본이 남아 있을 수 있으므로, 저장할 때의 가림 컬럼과 비교하여 늘어났으면
그 답변을 반환하지 않습니다.

의존 모듈:
    - db.connection: execute_query(), get_cursor() — PostgreSQL 접근
    - privacy.store: get_pii_columns() — 현재 가림 대상 컬럼
"""

import json
import logging
import math
from decimal import Decimal

from db.connection import execute_query, get_cursor
from db.sql_tables import referenced_tables
from privacy.detector import mask_text
from privacy.store import get_pii_columns

logger = logging.getLogger(__name__)

# 메시지 payload에 저장할 조회 결과 최대 행 수 (UI 재표시용)
_MAX_STORED_ROWS = 200

# 대화 목록에 표시할 제목 길이
_TITLE_CHARS = 50

# payload로 저장할 메시지 필드
_PAYLOAD_KEYS = (
    "data", "sql", "images", "groups", "duplicates", "success", "intent",
    "sql_category", "approval_id", "tables", "resolved_question",
)

_HIDDEN_ANSWER = "🔒 개인정보 가림 설정이 바뀌어 이전 결과를 표시하지 않습니다. 다시 질문해 주세요."


def create_session(user_id: str, title: str) -> int:
    """새 대화 세션을 만들고 id를 반환. title은 첫 질의이며 앞부분만 저장합니다."""
    with get_cursor() as cur:
        cur.execute(
            "INSERT INTO chat_sessions (user_id, title) VALUES (%s, %s) RETURNING id",
            (user_id, mask_text(title)[:_TITLE_CHARS]),
        )
        return cur.fetchone()[0]


def list_sessions(user_id: str, limit: int = 20) -> list[dict]:
    """사용자의 대화 세션을 최근 사용 순으로 조회."""
    return execute_query(
        """
        SELECT id, title, created_at, updated_at
        FROM chat_sessions
        WHERE user_id = %s
        ORDER BY updated_at DESC
        LIMIT %s
        """,
        (user_id, limit),
    )


def get_messages(session_id: int, user_id: str) -> list[dict]:
    """
    세션의 메시지를 시간순으로 조회하여 chat_history 형식으로 반환.

    다른 사용자의 세션이면 빈 리스트를 반환합니다.
    """
    rows = execute_query(
        """
        SELECT m.role, m.content, m.payload
        FROM chat_messages m
        JOIN chat_sessions s ON s.id = m.session_id
        WHERE m.session_id = %s AND s.user_id = %s
        ORDER BY m.id
        """,
        (session_id, user_id),
    )
    pii_columns = get_pii_columns()
    return [_restore(row, pii_columns) for row in rows]


def _restore(row: dict, pii_columns: dict[str, dict[str, str]]) -> dict:
    payload = row["payload"] or {}
    masked = payload.pop("masked", {})
    if any(set(pii_columns.get(table, {})) - set(columns) for table, columns in masked.items()):
        return {"role": row["role"], "content": _HIDDEN_ANSWER}
    if payload.get("groups"):  # JSON을 거치면 문자열이 되는 그룹 번호를 복원
        payload["groups"] = {int(key): names for key, names in payload["groups"].items()}
    return {"role": row["role"], "content": row["content"] or "", **payload}


def add_turn(session_id: int, user_message: dict, assistant_message: dict):
    """질문과 답변을 함께 저장하고 세션의 updated_at을 갱신."""
    with get_cursor() as cur:
        for message in (user_message, assistant_message):
            cur.execute(
                "INSERT INTO chat_messages (session_id, role, content, payload) VALUES (%s, %s, %s, %s)",
                (session_id, message["role"], mask_text(message.get("content", "")), _to_payload(message)),
            )
        cur.execute("UPDATE chat_sessions SET updated_at = NOW() WHERE id = %s", (session_id,))


def _to_payload(message: dict) -> str | None:
    payload = {key: message[key] for key in _PAYLOAD_KEYS if message.get(key) is not None}
    for key in ("sql", "resolved_question"):
        if key in payload:
            payload[key] = mask_text(payload[key])
    if payload.get("data"):
        payload["data"] = payload["data"][:_MAX_STORED_ROWS]
    tables = {*(message.get("tables") or []), *referenced_tables(message.get("sql") or "")}
    if tables:
        pii_columns = get_pii_columns()
        payload["masked"] = {table: sorted(pii_columns.get(table, {})) for table in tables}
    return json.dumps(_to_json(payload), ensure_ascii=False) if payload else None


def _to_json(value):
    """JSONB에 저장할 수 있는 값으로 변환. 숫자는 다시 열었을 때도 숫자로 유지합니다."""
    if isinstance(value, dict):
        return {str(key): _to_json(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_to_json(item) for item in value]
    if hasattr(value, "item"):  # numpy 값
        value = value.item()
    if isinstance(value, Decimal):
        value = int(value) if value.is_finite() and value == value.to_integral_value() else float(value)
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    return str(value)
