"""개인정보 탐지와 가림 처리 테스트 (DB 불필요)."""

from unittest.mock import patch

import pandas as pd
import pytest

from privacy.detector import detect_column, detect_columns, kind_from_name, mask_text, mask_value

KEY = b"test-key"


@pytest.mark.unit
class TestDetect:
    @pytest.mark.parametrize("values,kind", [
        (["900101-1234567", "8512312345678"], "rrn"),
        (["010-1234-5678", "01098765432"], "phone"),
        (["+82 10-1234-5678"], "phone"),
        (["a@example.com", None], "email"),
        (["4111-1111-1111-1111"], "card"),
        (["환불 요청, 010-1234-5678로 연락", "특이사항 없음"], "text"),
    ])
    def test_by_value(self, values, kind):
        assert detect_column("비고", values) == kind

    @pytest.mark.parametrize("values", [
        [1234567890123, 45200000], ["2026-12-29"], ["1234-5678-1234-5678"],
        ["A상품", "B상품"], [None, float("nan")], [],
    ])
    def test_not_personal(self, values):
        assert detect_column("비고", values) is None

    @pytest.mark.parametrize("name,kind", [
        ("고객명", "name"), ("담당자", "name"), ("customer_name", "name"),
        ("연락처", "phone"), ("집_주소", "address"), ("생년월일", "birth"),
        ("제품명", None), ("product_name", None), ("파일명", None),
        ("ip_address", None), ("매출", None), ("이메일_주소", "email"),
    ])
    def test_by_name(self, name, kind):
        assert kind_from_name(name) == kind

    def test_masked_values_are_not_detected_again(self):
        assert detect_column("고객명", [mask_value("name", "김민수", KEY)]) is None


@pytest.mark.unit
class TestMask:
    def test_same_number_in_other_formats_gets_same_token(self):
        # 1012345678.0: 엑셀이 앞자리 0을 지우고 실수로 읽은 번호
        forms = ["010-1234-5678", "01012345678", "+82 10 1234 5678", 1012345678, 1012345678.0]
        assert len({mask_value("phone", v, KEY) for v in forms}) == 1

    def test_different_values_get_different_tokens(self):
        assert mask_value("name", "김민수", KEY) != mask_value("name", "김민지", KEY)

    def test_token_depends_on_key(self):
        assert mask_value("name", "김민수", KEY) != mask_value("name", "김민수", b"other")

    def test_text_keeps_surrounding_words(self):
        masked = mask_text("홍길동 900101-1234567, 010-1234-5678, a@b.co.kr, 주문번호 20261229001")
        assert masked == "홍길동 [주민등록번호], [전화번호], [이메일], 주문번호 20261229001"

    def test_detect_columns_from_rows(self):
        rows = [{"고객명": "김민수", "금액": 1000, "tel": "010-1234-5678"}]
        assert detect_columns(rows) == {"고객명": "name", "tel": "phone"}


@pytest.mark.unit
def test_llm_prompt_and_samples_have_no_personal_data():
    from watcher.metadata_generator import _build_llm_prompt, _mask_dataframe

    df = pd.DataFrame({"고객명": ["김민수", None], "휴대폰": ["010-1234-5678", None], "금액": [1000, 2000], "지역": ["서울", None]})
    with patch("privacy.store.get_pii_columns", return_value={"고객": {"지역": "address"}}):
        prompt = _build_llm_prompt(_mask_dataframe(df, "고객"), "고객", "고객.xlsx")
    assert "김민수" not in prompt and "1234" not in prompt and "서울" not in prompt
    assert "금액=1000" in prompt
    assert df.loc[0, "고객명"] == "김민수"


@pytest.mark.unit
class TestLookalikes:
    """개인정보와 모양이 비슷한 값과, 형식이 깨진 개인정보를 구분합니다."""

    # 유효한 EAN-13. 880(한국) 바코드는 생년월일 자리까지 주민등록번호와 겹칩니다.
    BARCODES = ["8801043014809", "8801043014816", "8801062001231", "8801056002343", "8809123004564"]

    def _valid(self, code):
        total = sum(int(c) * (3 if i % 2 else 1) for i, c in enumerate(code[:12]))
        return code[:12] + str(-total % 10)

    def test_barcodes_are_not_personal_data(self):
        codes = [self._valid(code) for code in self.BARCODES]
        assert detect_column("코드", codes) is None
        assert detect_column("코드", [int(code) for code in codes]) is None
        assert detect_column("바코드", codes[:1]) is None

    def test_few_or_mixed_numbers_stay_masked(self):
        codes = [self._valid(code) for code in self.BARCODES]
        assert detect_column("코드", codes[:2]) == "rrn"
        assert detect_column("코드", codes + ["9001011234567"]) == "rrn"
        assert detect_column("주민번호", codes) == "rrn"

    def test_hash_and_uuid_are_not_personal_data(self):
        assert detect_column("키", [
            "936824c0191953647ec609b4f49bc964", "dd03de08bfdff4d8ab01117276564cc7",
            "a1b2c3d4-0101-4234-8567-010123456789",
        ]) is None

    def test_number_inside_words_is_detected(self):
        assert detect_column("비고", ["TEL01012345678", "전화010-1234-5678로"]) == "text"

    def test_numbers_without_leading_zero(self):
        assert detect_column("번호", [1012345678, 1098765432]) == "phone"
        assert detect_column("번호", [501013234567, 9001011234567]) == "rrn"
        assert mask_value("rrn", 501013234567, KEY) == mask_value("rrn", "050101-3234567", KEY)

    def test_amounts_are_not_phone_numbers(self):
        assert detect_column("금액", [1012345678, 35000, 1200000]) is None
        assert detect_column("일련번호", [1000000001, 1000000002]) is None
