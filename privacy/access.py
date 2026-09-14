"""
개인정보 원본 열람 승인 모듈.

    사용자: 테이블과 사유를 적어 요청 → 관리자가 기간을 정해 승인 → 기간 동안 열람
    관리자: 사유를 적고 바로 열람

원본은 데이터 관리 화면에서만 보여주며 AI에는 전달하지 않습니다.
열람 기록을 남기지 못하면 데이터도 반환하지 않습니다.
"""

import json
import logging
from typing import Optional

from db.connection import execute_query, get_cursor
from privacy.detector import mask_text
from privacy.store import _quote, get_pii_columns

logger = logging.getLogger(__name__)

REQUEST_TYPE = "pii_access"
MAX_HOURS = 24 * 7
MAX_ROWS = 100
_MIN_REASON = 5


class AccessDenied(Exception):
    """권한이 없거나 승인이 만료된 경우."""


def write_audit(cur, action_type: str, user_id: str, metadata: dict):
    """현재 트랜잭션 안에서 감사 로그를 기록. 실패하면 예외가 발생해 전체가 취소됩니다."""
    cur.execute(
        "INSERT INTO audit_log (action_type, user_id, status, metadata) "
        "VALUES (%s, %s, 'success', %s)",
        (action_type, user_id, json.dumps(metadata, ensure_ascii=False)),
    )


def _get_role(cur, username: str) -> Optional[str]:
    """세션이 아니라 DB에서 현재 역할을 확인. 비활성 계정은 None."""
    cur.execute("SELECT role FROM users WHERE username = %s AND is_active", (username,))
    row = cur.fetchone()
    return row["role"] if row else None


def require_admin(cur, username: str):
    if _get_role(cur, username) != "admin":
        raise AccessDenied("관리자만 처리할 수 있습니다.")


def _check_reason(reason: str) -> str:
    reason = (reason or "").strip()
    if len(reason) < _MIN_REASON:
        raise ValueError(f"열람 사유를 {_MIN_REASON}자 이상 입력해 주세요.")
    return reason


def request_access(username: str, table_name: str, reason: str) -> int:
    """원본 열람을 요청하고 요청 ID를 반환. 같은 테이블의 대기 중인 요청이 있으면 그 ID를 반환."""
    from approval.approval_manager import create_request

    reason = _check_reason(reason)
    columns = get_pii_columns(table_name).get(table_name)
    if not columns:
        raise ValueError("개인정보 컬럼이 없는 테이블입니다.")
    pending = execute_query(
        "SELECT id FROM approval_requests WHERE request_type = %s AND status = 'pending' "
        "AND requested_by = %s AND metadata->>'table_name' = %s",
        (REQUEST_TYPE, username, table_name),
    )
    if pending:
        return pending[0]["id"]
    request_id = create_request(
        sql=f"개인정보 원본 열람: {table_name}",
        title=f"개인정보 열람: {table_name}",
        requested_by=username,
        sql_category="PII_ACCESS",
        request_type=REQUEST_TYPE,
        metadata={"table_name": table_name, "reason": reason, "columns": sorted(columns)},
    )
    if not request_id:
        raise RuntimeError("열람 요청을 저장하지 못했습니다.")
    return request_id


def approve_access(request_id: int, admin: str, hours: int):
    """요청을 승인하고 지금부터 hours시간 동안 유효한 열람 권한을 생성."""
    if not 1 <= hours <= MAX_HOURS:
        raise ValueError(f"열람 기간은 1~{MAX_HOURS}시간이어야 합니다.")
    with get_cursor(dict_cursor=True) as cur:
        require_admin(cur, admin)
        cur.execute(
            """
            UPDATE approval_requests
            SET status = 'approved', reviewed_by = %s, reviewed_at = NOW(), result_summary = %s
            WHERE id = %s AND status = 'pending' AND request_type = %s
            RETURNING requested_by, metadata
            """,
            (admin, f"{hours}시간 동안 열람 가능", request_id, REQUEST_TYPE),
        )
        request = cur.fetchone()
        if not request:
            raise ValueError("이미 처리되었거나 없는 요청입니다.")
        metadata = request["metadata"]
        cur.execute(
            """
            INSERT INTO pii_access_grants
                (request_id, username, table_name, reason, granted_by, expires_at)
            VALUES (%s, %s, %s, %s, %s, NOW() + make_interval(hours => %s))
            """,
            (request_id, request["requested_by"], metadata["table_name"],
             metadata["reason"], admin, hours),
        )
        write_audit(cur, "pii_access_granted", admin, {
            "request_id": request_id, "username": request["requested_by"],
            "table": metadata["table_name"], "hours": hours,
        })
    try:
        from notifications.dispatcher import emit_event
        emit_event("approval.resolved", {"id": request_id, "status": "approved", "by": admin})
    except Exception:
        logger.exception("Failed to send approval notification")


def list_active_grants(username: Optional[str] = None) -> list[dict]:
    """유효한 열람 권한 목록. username이 없으면 전체."""
    return [dict(row) for row in execute_query(
        """
        SELECT id, username, table_name, reason, granted_by, granted_at, expires_at
        FROM pii_access_grants
        WHERE revoked_at IS NULL AND expires_at > NOW() AND (%s::text IS NULL OR username = %s)
        ORDER BY expires_at
        """,
        (username, username),
    )]


def revoke_access(grant_id: int, admin: str):
    """승인한 열람 권한을 만료 전에 회수."""
    with get_cursor(dict_cursor=True) as cur:
        require_admin(cur, admin)
        cur.execute(
            "UPDATE pii_access_grants SET revoked_at = NOW() "
            "WHERE id = %s AND revoked_at IS NULL RETURNING username, table_name",
            (grant_id,),
        )
        grant = cur.fetchone()
        if not grant:
            raise ValueError("이미 회수되었거나 없는 권한입니다.")
        write_audit(cur, "pii_access_revoked", admin, {
            "grant_id": grant_id, "username": grant["username"], "table": grant["table_name"],
        })


def view_original(username: str, table_name: str, search: str = "", reason: str = "") -> list[dict]:
    """
    원본을 최대 MAX_ROWS행 조회하고 열람 기록을 남김.

    일반 사용자는 유효한 승인이, 관리자는 사유가 있어야 합니다.
    """
    with get_cursor(dict_cursor=True) as cur:
        role = _get_role(cur, username)
        grant_id = None
        if role == "admin":
            reason = _check_reason(reason)
        else:
            cur.execute(
                """
                SELECT id, reason FROM pii_access_grants
                WHERE username = %s AND table_name = %s
                  AND revoked_at IS NULL AND expires_at > NOW()
                ORDER BY expires_at DESC LIMIT 1
                """,
                (username, table_name),
            )
            grant = cur.fetchone() if role else None
            if not grant:
                raise AccessDenied("열람 승인이 없거나 만료되었습니다.")
            grant_id, reason = grant["id"], grant["reason"]

        # 시스템 테이블은 pii_columns에 없으므로 여기서 걸러짐
        cur.execute(
            "SELECT 1 FROM pii_columns WHERE table_name = %s AND kind <> 'none' LIMIT 1",
            (table_name,),
        )
        if not cur.fetchone():
            raise AccessDenied("개인정보 열람 대상 테이블이 아닙니다.")

        from watcher.loader.on_demand_loader import ensure_loaded
        ensure_loaded(f"SELECT 1 FROM {_quote(table_name)}")

        sql = f"SELECT * FROM public.{_quote(table_name)} AS t"
        params: tuple = ()
        if search.strip():
            escaped = search.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            sql += " WHERE t::text ILIKE %s"
            params = (f"%{escaped}%",)
        cur.execute(f"{sql} LIMIT {MAX_ROWS}", params)
        rows = [dict(row) for row in cur.fetchall()]
        write_audit(cur, "pii_view", username, {
            "table": table_name, "rows": len(rows), "reason": reason,
            "grant_id": grant_id, "search": mask_text(search.strip()) or None,
        })
    return rows
