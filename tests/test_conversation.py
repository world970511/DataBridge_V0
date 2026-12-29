"""
대화 맥락 모듈 테스트.

agent/conversation.py의 컨텍스트 추출·후속 질의 판단·재작성과,
orchestrator.process_query(history=...)의 재작성 반영 흐름을 mock 기반으로 검증합니다.

agent/chat_store.py와 채팅 화면의 저장·복원은 실제 DB로 검증합니다.

실행:
    pytest tests/test_conversation.py -v -m unit
    pytest tests/test_conversation.py -v -m integration
"""

import uuid
from decimal import Decimal
from unittest.mock import patch

import pytest

from agent.conversation import (
    build_context,
    is_followup,
    contextualize_question,
    format_sql_context,
    _clean_rewrite,
)
from agent.orchestrator import process_query


@pytest.fixture
def sales_history():
    return [
        {"role": "user", "content": "sales 테이블에서 지역별 매출 보여줘"},
        {
            "role": "assistant",
            "content": "서울이 가장 높습니다.",
            "intent": "data",
            "sql": "SELECT region, SUM(amount) AS total FROM sales GROUP BY region",
            "tables": ["sales"],
            "data": [{"region": "서울", "total": 100}],
        },
    ]


@pytest.mark.unit
class TestBuildContext:

    def test_empty_history(self):
        ctx = build_context(None)
        assert ctx["turns"] == []
        assert ctx["last_sql"] is None

    def test_extracts_last_query_state(self, sales_history):
        ctx = build_context(sales_history)
        assert ctx["last_question"] == "sales 테이블에서 지역별 매출 보여줘"
        assert ctx["last_intent"] == "data"
        assert ctx["last_sql"].startswith("SELECT region")
        assert ctx["last_tables"] == ["sales"]
        assert ctx["last_columns"] == ["region", "total"]
        assert len(ctx["turns"]) == 2

    def test_prefers_resolved_question(self, sales_history):
        history = sales_history + [
            {"role": "user", "content": "그중 서울만", "resolved_question": "sales 테이블에서 서울 매출 보여줘"},
            {"role": "assistant", "content": "100원", "intent": "data"},
        ]
        ctx = build_context(history)
        assert ctx["last_question"] == "sales 테이블에서 서울 매출 보여줘"
        assert ctx["turns"][2]["content"] == "sales 테이블에서 서울 매출 보여줘"

    @pytest.mark.parametrize("message", [
        {"sql": "INSERT INTO sales VALUES (1)", "success": True},
        {"sql": "SELECT broken FROM sales", "success": False},
    ])
    def test_only_successful_select_is_reused(self, sales_history, message):
        """INSERT를 직전 SQL로 넘기면 후속 질의가 승인 없이 다시 실행할 수 있습니다."""
        ctx = build_context(sales_history + [{"role": "assistant", "content": "", **message}])
        assert ctx["last_sql"].startswith("SELECT region")

    def test_truncates_turns_and_content(self):
        history = [{"role": "user", "content": "x" * 1000} for _ in range(20)]
        ctx = build_context(history)
        assert len(ctx["turns"]) == 6
        assert len(ctx["turns"][0]["content"]) <= 401


@pytest.mark.unit
class TestIsFollowup:

    def test_no_history_is_never_followup(self):
        assert is_followup("그중 서울만", build_context([])) is False

    def test_reference_marker(self, sales_history):
        assert is_followup("그중에서 매출 상위 3개 지역만 알려줘", build_context(sales_history))

    def test_short_question(self, sales_history):
        assert is_followup("월별로", build_context(sales_history))

    def test_standalone_question(self, sales_history):
        assert not is_followup("products 테이블의 카테고리 목록 조회해줘", build_context(sales_history))


@pytest.mark.unit
class TestContextualize:

    @patch("agent.conversation.generate", return_value="sales 테이블에서 서울 지역 매출만 보여줘")
    def test_rewrite(self, mock_gen, sales_history):
        out = contextualize_question("그중 서울만", build_context(sales_history))
        assert out == "sales 테이블에서 서울 지역 매출만 보여줘"
        prompt = mock_gen.call_args.kwargs["prompt"]
        assert "그중 서울만" in prompt and "FROM sales" in prompt
        assert mock_gen.call_args.kwargs["purpose"] == "agent"

    @patch("agent.conversation.generate", return_value="")
    def test_llm_failure_returns_original(self, mock_gen, sales_history):
        assert contextualize_question("그중 서울만", build_context(sales_history)) == "그중 서울만"

    def test_clean_rewrite(self):
        assert _clean_rewrite('<think>hmm</think>\nStandalone question: "서울 매출"\n설명') == "서울 매출"
        assert _clean_rewrite("   ") == ""

    def test_format_sql_context(self, sales_history):
        text = format_sql_context(build_context(sales_history))
        assert "FROM sales" in text and "region, total" in text
        assert format_sql_context(build_context([])) == ""


@pytest.mark.unit
class TestProcessQueryWithHistory:

    @patch("agent.orchestrator.detect_language", return_value="en")
    @patch("agent.orchestrator.log_action")
    @patch("agent.orchestrator.classify_intent", return_value="data")
    @patch("agent.orchestrator.sql_agent.process")
    @patch("agent.conversation.generate", return_value="sales 테이블에서 서울 지역 매출만 보여줘")
    def test_followup_is_rewritten_and_context_passed(
        self, mock_gen, mock_sql, mock_classify, mock_log, mock_lang, sales_history
    ):
        mock_sql.return_value = {"success": True, "answer": "100"}

        result = process_query("그중 서울만", user_id="kim", history=sales_history)

        assert result["resolved_question"] == "sales 테이블에서 서울 지역 매출만 보여줘"
        mock_classify.assert_called_once_with("sales 테이블에서 서울 지역 매출만 보여줘")
        args, kwargs = mock_sql.call_args
        assert args[0] == "sales 테이블에서 서울 지역 매출만 보여줘"
        assert kwargs["context"]["last_sql"].startswith("SELECT region")

    @patch("agent.orchestrator.detect_language", return_value="en")
    @patch("agent.orchestrator.log_action")
    @patch("agent.orchestrator.classify_intent", return_value="data")
    @patch("agent.orchestrator.sql_agent.process")
    @patch("agent.conversation.generate")
    def test_no_history_skips_rewrite(self, mock_gen, mock_sql, mock_classify, mock_log, mock_lang):
        mock_sql.return_value = {"success": True, "answer": "100"}

        result = process_query("sales 테이블에서 지역별 매출 보여줘", user_id="kim")

        assert result["resolved_question"] is None
        mock_gen.assert_not_called()
        assert mock_sql.call_args.kwargs["context"] is None

    @patch("agent.orchestrator.detect_language", return_value="ko")
    @patch("agent.orchestrator.log_action")
    @patch("agent.orchestrator._route_query", return_value={"success": True, "answer": ""})
    @patch("agent.conversation.generate")
    def test_job_request_is_not_rewritten(self, mock_gen, mock_route, mock_log, mock_lang, sales_history):
        """URL이나 실행 주기를 LLM이 바꾸지 않도록 예약 요청은 그대로 전달합니다."""
        question = "매일 9시에 https://example.com/a.csv 다시 수집하도록 예약해줘"
        process_query(question, user_id="kim", history=sales_history)
        mock_gen.assert_not_called()
        assert mock_route.call_args.args[0] == question

    @patch("agent.orchestrator.detect_language", return_value="en")
    @patch("agent.orchestrator.log_action")
    @patch("agent.orchestrator.classify_intent", return_value="data")
    @patch("agent.orchestrator.sql_agent.process", return_value={"success": True, "answer": ""})
    @patch("agent.conversation.generate", return_value="sales 테이블에서 서울 매출")
    def test_original_question_is_audited(
        self, mock_gen, mock_sql, mock_classify, mock_log, mock_lang, sales_history
    ):
        process_query("그중 서울만", user_id="kim", history=sales_history)
        assert any(
            (call.kwargs.get("metadata") or {}).get("original_question") == "그중 서울만"
            for call in mock_log.call_args_list
        )


@pytest.fixture
def user():
    from auth.user_manager import create_user, delete_user
    from db.runtime_schema import ensure_runtime_schema
    ensure_runtime_schema()
    name = f"chat_{uuid.uuid4().hex[:8]}"
    create_user(name, "pw-for-test", "user")
    yield name
    delete_user(name, hard_delete=True)


def _save(user, **answer):
    from agent import chat_store
    session = chat_store.create_session(user, "질문")
    chat_store.add_turn(
        session, {"role": "user", "content": "질문"}, {"role": "assistant", "content": "답변", **answer}
    )
    return session


@pytest.mark.integration
class TestChatStore:

    def test_values_keep_their_types(self, user):
        import numpy as np
        from agent.chat_store import get_messages
        session = _save(user, sql="SELECT 1", groups={np.int64(0): ["a.jpg"]}, data=[
            {"a": Decimal("10"), "b": Decimal("1.5"), "c": float("nan"), "d": np.int64(3), "e": None},
        ])
        question, answer = get_messages(session, user)
        assert question == {"role": "user", "content": "질문"}
        assert answer["data"] == [{"a": 10, "b": 1.5, "c": None, "d": 3, "e": None}]
        assert answer["groups"] == {0: ["a.jpg"]}
        assert "masked" not in answer

    def test_numbers_in_text_are_masked(self, user):
        """감사 로그와 같은 기준으로 가려서 저장합니다."""
        from agent.chat_store import add_turn, create_session, get_messages, list_sessions
        text = "010-1234-5678 고객 찾아줘"
        session = create_session(user, text)
        add_turn(
            session, {"role": "user", "content": text, "resolved_question": text},
            {"role": "assistant", "content": text, "sql": "SELECT 1 WHERE '010-1234-5678' = ''"},
        )
        assert "1234" not in str(get_messages(session, user)) + str(list_sessions(user))

    def test_rows_are_limited(self, user):
        from agent.chat_store import get_messages
        session = _save(user, data=[{"a": i} for i in range(500)])
        assert len(get_messages(session, user)[1]["data"]) == 200

    def test_other_user_cannot_read(self, user):
        from agent.chat_store import get_messages
        assert get_messages(_save(user), "someone_else") == []

    def test_deleted_with_user(self, user):
        from agent.chat_store import list_sessions
        from auth.user_manager import delete_user
        _save(user)
        delete_user(user, hard_delete=True)
        assert list_sessions(user) == []

    def test_answer_is_hidden_when_masking_is_added(self, user):
        """가림 대상이 아니던 때의 결과에는 원본이 있으므로, 가림 대상이 되면 보여주지 않습니다."""
        from agent.chat_store import get_messages
        from db.connection import execute_command
        table = f"t_{user}"
        session = _save(user, sql=f"SELECT nick FROM {table}", data=[{"nick": "김민수"}])
        assert get_messages(session, user)[1]["data"]
        execute_command(
            "INSERT INTO pii_columns (table_name, column_name, kind) VALUES (%s, 'nick', 'name')", (table,)
        )
        try:
            hidden = get_messages(session, user)[1]
            assert "김민수" not in str(hidden) and "sql" not in hidden
            # 이미 가린 상태에서 저장한 결과는 그대로 표시
            assert get_messages(_save(user, sql=f"SELECT nick FROM {table}"), user)[1]["content"] == "답변"
        finally:
            execute_command("DELETE FROM pii_columns WHERE table_name = %s", (table,))

    def test_file_cannot_replace_chat_tables(self):
        from privacy.store import is_system_table
        assert is_system_table("chat_sessions") and is_system_table("chat_messages")


def _chat_app(username):
    from unittest.mock import patch
    with patch("ui.chat.get_current_user", return_value={"username": username}):
        from ui.chat import render_chat_page
        render_chat_page()


@pytest.mark.integration
class TestChatPage:

    def _open(self, user):
        from streamlit.testing.v1 import AppTest
        return AppTest.from_function(_chat_app, args=(user,), default_timeout=20).run()

    def test_restored_after_refresh(self, user):
        results = [
            {"success": True, "answer": "총 100원", "intent": "data", "sql": "SELECT 1 AS a",
             "tables": [], "data": [{"a": 1}]},
            {"success": True, "answer": "테이블 1개", "intent": "list_data", "tables": [{"table_name": "sales"}]},
        ]
        with patch("ui.chat.process_query", side_effect=results) as query:
            page = self._open(user)
            page.chat_input[0].set_value("매출 보여줘").run()
            page.chat_input[0].set_value("테이블 목록").run()
            assert not page.exception
            assert len(query.call_args.kwargs["history"]) == 2

        page = self._open(user)  # 새로고침
        history = page.session_state["chat_history"]
        assert [m["content"] for m in history] == ["매출 보여줘", "총 100원", "테이블 목록", "테이블 1개"]

        session = page.session_state["chat_session_id"]
        page.button[0].click().run()  # 새 대화
        assert page.session_state["chat_history"] == [] and not page.exception
        page.selectbox[0].set_value(session).run()
        assert len(page.session_state["chat_history"]) == 4
