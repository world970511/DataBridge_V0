"""
개인정보 열람 화면 구성 요소.

    - render_table_privacy(): 데이터 관리 페이지의 테이블별 요청/열람/컬럼 설정
    - render_access_request(): 승인 관리 페이지의 열람 요청 승인/거부
    - render_active_grants(): 승인 관리 페이지의 유효한 열람 권한 목록과 회수
"""

import json
import logging

import streamlit as st

from approval.approval_manager import deny_request
from auth.session import get_current_user, is_admin
from catalog.catalog import get_table_info
from privacy.access import (
    MAX_ROWS,
    AccessDenied,
    approve_access,
    list_active_grants,
    request_access,
    revoke_access,
    view_original,
)
from privacy.detector import KINDS
from privacy.store import set_column_kind

logger = logging.getLogger(__name__)

_DURATIONS = {"1시간": 1, "4시간": 4, "하루": 24, "3일": 72, "7일": 168}


def _run(action, *args, **kwargs):
    """사용자에게 보여줄 수 있는 오류는 그대로, 그 외에는 일반 메시지로 표시. (성공 여부, 결과) 반환."""
    try:
        return True, action(*args, **kwargs)
    except (AccessDenied, ValueError) as e:
        st.error(str(e))
    except Exception:
        logger.exception("Privacy action failed")
        st.error("처리하지 못했습니다. 관리자에게 문의하세요.")
    return False, None


def render_table_privacy(table_name: str, columns: dict[str, str], grants: dict[str, dict]):
    """
    Args:
        columns: 이 테이블의 {컬럼명: 개인정보 종류}. 없으면 빈 딕셔너리.
        grants: 현재 사용자의 {테이블명: 유효한 열람 권한}.
    """
    user = get_current_user()
    if columns:
        labels = ", ".join(f"{name}({KINDS[kind]})" for name, kind in columns.items())
        st.caption(f"🔒 가림 처리된 컬럼: {labels}")
        with st.expander("개인정보 원본 확인"):
            if is_admin():
                _render_viewer(table_name, user["username"], needs_reason=True)
            elif table_name in grants:
                expires = grants[table_name]["expires_at"].astimezone().strftime("%m-%d %H:%M")
                st.caption(f"{expires}까지 열람할 수 있습니다.")
                _render_viewer(table_name, user["username"], needs_reason=False)
            else:
                _render_request_form(table_name, user["username"])
    if is_admin():
        _render_column_settings(table_name, columns, user["username"])


def _render_request_form(table_name: str, username: str):
    with st.form(f"pii_request_{table_name}"):
        reason = st.text_input("열람 사유", placeholder="예: 환불 처리를 위한 연락처 확인")
        submitted = st.form_submit_button("관리자에게 열람 요청")
    if submitted:
        ok, request_id = _run(request_access, username, table_name, reason)
        if ok:
            st.success(f"열람 요청 #{request_id}이 접수되었습니다. 관리자 승인을 기다려주세요.")


def _render_viewer(table_name: str, username: str, needs_reason: bool):
    with st.form(f"pii_view_{table_name}"):
        reason = st.text_input("열람 사유") if needs_reason else ""
        search = st.text_input("검색어 (비우면 앞부분 표시)")
        submitted = st.form_submit_button("원본 보기")
    st.caption(f"최대 {MAX_ROWS}행까지 표시하며, 누가 언제 무엇을 봤는지 감사 로그에 남습니다.")
    if submitted:
        ok, rows = _run(view_original, username, table_name, search=search, reason=reason)
        if ok and rows:
            # st.dataframe은 CSV 다운로드 버튼을 제공하므로 원본 표시에는 사용하지 않음
            st.table(rows)
        elif ok:
            st.info("일치하는 데이터가 없습니다.")


def _render_column_settings(table_name: str, columns: dict[str, str], admin: str):
    """자동 탐지 결과를 관리자가 바로잡는 설정."""
    with st.expander("개인정보 컬럼 설정"):
        info = get_table_info(table_name) or {}
        columns_json = info.get("columns_json") or []
        if isinstance(columns_json, str):
            columns_json = json.loads(columns_json)
        names = [column["name"] for column in columns_json]
        if not names:
            st.caption("컬럼 정보가 없습니다.")
            return
        with st.form(f"pii_columns_{table_name}"):
            column = st.selectbox(
                "컬럼", names,
                format_func=lambda n: f"{n} — {KINDS[columns[n]] if n in columns else '가리지 않음'}",
            )
            choice = st.selectbox(
                "처리 방법", [None, "none", *KINDS],
                format_func=lambda k: {None: "자동 탐지", "none": "가리지 않음"}.get(k) or KINDS[k],
            )
            submitted = st.form_submit_button("적용")
        if submitted:
            ok, _ = _run(set_column_kind, table_name, column, choice, admin)
            if ok:
                st.rerun()


def render_access_request(req: dict):
    """개인정보 열람 요청을 관리자에게 표시."""
    metadata = req.get("metadata") or {}
    if isinstance(metadata, str):
        metadata = json.loads(metadata)
    request_id = req["id"]
    admin = get_current_user()["username"]

    st.markdown(f"**#{request_id}** 🔒 {req.get('title', '')}")
    st.markdown(f"- **요청자**: {req.get('requested_by', 'unknown')}")
    st.markdown(f"- **대상 컬럼**: {', '.join(metadata.get('columns', []))}")
    # 사유는 사용자가 입력한 값이므로 마크다운으로 해석하지 않음
    st.text(f"사유: {metadata.get('reason', '')}")
    st.caption(f"요청 시각: {req.get('created_at')}")

    duration = st.selectbox("열람 기간", list(_DURATIONS), index=2, key=f"pii_hours_{request_id}")
    approve_col, deny_col = st.columns(2)
    with approve_col:
        if st.button("✅ 열람 승인", key=f"pii_approve_{request_id}", use_container_width=True):
            ok, _ = _run(approve_access, request_id, admin, _DURATIONS[duration])
            if ok:
                st.rerun()
    with deny_col:
        if st.button("❌ 거부", key=f"pii_deny_{request_id}", use_container_width=True):
            if deny_request(request_id, reviewed_by=admin):
                st.rerun()
            else:
                st.error("거부 처리에 실패했습니다.")


def render_active_grants():
    """유효한 열람 권한 목록과 회수 버튼 (관리자용)."""
    ok, grants = _run(list_active_grants)
    if not ok or not grants:
        return
    st.markdown(f"### 유효한 개인정보 열람 권한 ({len(grants)}건)")
    for grant in grants:
        with st.container(border=True):
            info_col, button_col = st.columns([4, 1])
            with info_col:
                expires = grant["expires_at"].astimezone().strftime("%Y-%m-%d %H:%M")
                st.markdown(f"**{grant['username']}** → `{grant['table_name']}` ({expires}까지)")
                st.text(f"사유: {grant['reason']}")
            with button_col:
                if st.button("회수", key=f"pii_revoke_{grant['id']}", use_container_width=True):
                    revoked, _ = _run(
                        revoke_access, grant["id"], get_current_user()["username"]
                    )
                    if revoked:
                        st.rerun()
