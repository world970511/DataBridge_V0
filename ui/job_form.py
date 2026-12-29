"""
배치 작업의 입력 항목과 미리보기, 채팅에서 만든 초안의 승인 화면.

관리자 화면의 작업 등록과 승인 관리 화면이 함께 사용합니다.
"""

import json
import logging
from datetime import datetime
from typing import Optional

import streamlit as st

logger = logging.getLogger(__name__)


def render_task_params(task, key_suffix: str, values: Optional[dict] = None) -> dict:
    """작업의 설정값 입력 항목을 그리고 입력한 값을 반환. values는 처음에 채워 둘 값입니다."""
    entered = {}
    for param in task.params:
        value = (values or {}).get(param.name, param.default)
        options = {"key": f"param_{param.name}_{key_suffix}", "help": param.help or None}
        if param.choices:
            index = param.choices.index(value) if value in param.choices else 0
            entered[param.name] = st.selectbox(param.label, param.choices, index=index, **options)
        elif isinstance(param.default, bool):
            entered[param.name] = st.checkbox(param.label, value=bool(value), **options)
        elif isinstance(param.default, int):
            entered[param.name] = st.number_input(param.label, value=int(value), step=1, **options)
        elif param.multiline:
            entered[param.name] = st.text_area(param.label, value=value, height=180, **options)
        else:
            entered[param.name] = st.text_input(param.label, value=value, **options)
    return entered


def render_task_preview(task, params: dict):
    """저장하지 않고 결과의 앞부분만 표시."""
    from jobs.tasks import clean_params

    try:
        with st.spinner("가져오는 중..."):
            rows = task.preview(clean_params(task.name, params))
    except ValueError as e:
        st.error(str(e))
    except Exception as e:
        logger.exception("Task preview failed")
        st.error(f"미리보기 실패: {type(e).__name__}")
    else:
        st.caption(f"{len(rows)}행 × {len(rows.columns)}컬럼 중 앞부분 (저장되지 않음)")
        st.dataframe(rows.head(20), use_container_width=True, hide_index=True)


def render_job_request(req: dict):
    """채팅에서 만든 배치 작업 초안을 관리자가 고치고 등록하거나 거부하는 카드."""
    from approval.approval_manager import deny_request
    from approval.job_request import register_job_request
    from auth.session import get_current_user
    from jobs.schedule import next_runs
    from jobs.scheduler import get_timezone
    from jobs.tasks import get_task

    job = req.get("metadata") or {}
    if isinstance(job, str):
        job = json.loads(job)
    request_id = req["id"]
    username = (get_current_user() or {}).get("username", "admin")
    tz = get_timezone()

    st.markdown(f"**#{request_id}** ⏰ 배치 작업 등록 요청")
    st.caption(f"요청자: {req.get('requested_by', 'unknown')}")
    st.markdown(f"> {job.get('description', '')}")
    try:
        task = get_task(job.get("job_type", ""))
    except ValueError as e:
        st.error(str(e))
        if st.button("❌ 거부", key=f"job_deny_{request_id}"):
            deny_request(request_id, reviewed_by=username)
            st.rerun()
        return

    # 처리가 끝나면 카드 내용을 결과로 바꿈
    area = st.empty()
    with area.container():
        with st.form(f"job_request_{request_id}"):
            st.markdown(f"**작업 종류:** {task.label}")
            job_name = st.text_input("작업명", value=job["job_name"], key=f"job_name_{request_id}")
            params = render_task_params(task, f"request_{request_id}", job["params"])
            cron = st.text_input("Cron 표현식", value=job["cron_expr"], key=f"job_cron_{request_id}")
            runs = next_runs(cron, datetime.now(tz), 3)
            st.caption(
                f"다음 실행 ({tz}): " + (", ".join(f"{run:%Y-%m-%d %H:%M}" for run in runs) or "없음 — Cron을 확인하세요")
            )
            columns = st.columns(3)
            with columns[0]:
                register = st.form_submit_button("✅ 등록", use_container_width=True)
            with columns[1]:
                preview = bool(task.preview) and st.form_submit_button("👀 미리보기", use_container_width=True)
            with columns[2]:
                deny = st.form_submit_button("❌ 거부", use_container_width=True)

        if preview:
            render_task_preview(task, params)

    if register:
        try:
            job_id = register_job_request(
                request_id, {**job, "job_name": job_name.strip(), "params": params, "cron_expr": cron.strip()}, username,
            )
        except ValueError as e:
            st.error(str(e))
        else:
            area.success(f"배치 작업을 등록했습니다: {job_name} (ID: {job_id})")
    elif deny:
        if deny_request(request_id, reviewed_by=username):
            area.warning(f"요청 #{request_id}을 거부했습니다.")
        else:
            st.error("이미 처리된 요청입니다.")
