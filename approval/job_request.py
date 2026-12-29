"""
채팅에서 만든 배치 작업 초안의 승인 처리.

초안은 approval_requests에 request_type='create_job'으로 저장하고, 관리자가 내용을 고쳐
등록하면 그때 batch_jobs에 추가합니다. SQL 승인과 달리 요청 내용을 바로 실행하지 않습니다.
"""

import json
import logging
from typing import Optional

from approval.approval_manager import create_request
from db.connection import execute_command, execute_query

logger = logging.getLogger(__name__)

REQUEST_TYPE = "create_job"
_FIELDS = ("job_name", "description", "job_type", "params", "cron_expr")


def create_job_request(job: dict, requested_by: str) -> Optional[int]:
    """초안을 승인 대기 상태로 저장. Returns: 요청 ID."""
    params = job["params"]
    content = params.get("sql") or "\n".join(f"{name}: {value}" for name, value in params.items())
    return create_request(
        sql=content,
        title=f"배치 등록: {job['description']}"[:200],
        requested_by=requested_by,
        request_type=REQUEST_TYPE,
        metadata={name: job[name] for name in _FIELDS},
    )


def register_job_request(request_id: int, job: dict, reviewed_by: str) -> int:
    """
    관리자가 확인한 내용으로 작업을 등록.

    Args:
        job: 관리자가 고친 job_name, description, job_type, params, cron_expr.

    Returns: 등록된 작업 ID.
    Raises: ValueError — 내용이 잘못되었거나 이미 처리된 요청. 요청은 대기 상태로 남습니다.
    """
    from agent._audit import log_action
    from agent.tools.manage_jobs import check_job, create_job
    from notifications.dispatcher import emit_event

    job = {name: job[name] for name in _FIELDS}
    job["params"] = check_job(job["job_name"], job["cron_expr"], job["job_type"], params=job["params"])

    # 두 관리자가 동시에 눌러도 한 번만 등록되도록 먼저 상태를 바꿈
    claimed = execute_query(
        "UPDATE approval_requests SET status = 'executed', reviewed_by = %s, reviewed_at = NOW() "
        "WHERE id = %s AND status = 'pending' AND request_type = %s RETURNING requested_by",
        (reviewed_by, request_id, REQUEST_TYPE),
    )
    if not claimed:
        raise ValueError("이미 처리된 요청입니다.")
    requested_by = claimed[0]["requested_by"]

    job_id = create_job(sql_text="", created_by=requested_by, **job)
    if not job_id:
        execute_command(
            "UPDATE approval_requests SET status = 'pending', reviewed_by = NULL, reviewed_at = NULL WHERE id = %s",
            (request_id,),
        )
        raise ValueError("작업을 등록하지 못했습니다. 로그를 확인해 주세요.")

    summary = f"배치 작업 등록: {job['job_name']} (ID: {job_id}, cron: {job['cron_expr']})"
    execute_command(
        "UPDATE approval_requests SET result_summary = %s, metadata = %s WHERE id = %s",
        (summary, json.dumps(job, ensure_ascii=False), request_id),
    )
    log_action(
        action_type="approval_granted", result_summary=summary, status="success", user_id=reviewed_by,
        metadata={"request_id": request_id, "job_id": job_id},
    )
    emit_event("approval.resolved", {"id": request_id, "status": "approved", "by": reviewed_by})
    return job_id
