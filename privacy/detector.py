"""
개인정보 탐지 및 가림 처리 모듈 (DB 의존 없음).

컬럼은 두 가지 방식으로 가립니다.
    - 전체 가림: 값 전체를 "[전화번호 3f9a1c2b7d04]" 같은 표식으로 바꿉니다. 같은 값은 항상
      같은 표식이 되므로 COUNT, GROUP BY, JOIN 결과가 원본과 같습니다.
    - 부분 가림(text): 메모처럼 문장 안에 개인정보가 섞인 경우 해당 부분만 바꿉니다.

규칙 기반이므로 완벽하지 않습니다. 관리자가 화면에서 컬럼별로 바로잡을 수 있습니다.
"""

import hashlib
import hmac
import re
from typing import Any, Iterable, Optional

# 종류 → 화면 표시 이름. "text"는 문장 속 일부만 가리는 종류입니다.
KINDS = {
    "rrn": "주민등록번호",
    "phone": "전화번호",
    "email": "이메일",
    "card": "카드번호",
    "account": "계좌번호",
    "name": "이름",
    "birth": "생년월일",
    "address": "주소",
    "text": "개인정보 포함 문장",
    "derived": "개인정보 파생값",
}

# 앞뒤에 숫자나 16진수 문자가 붙은 긴 번호, 해시, UUID의 일부를 잘못 잡지 않도록 경계를 둡니다.
_START, _END = r"(?<![0-9A-Fa-f])", r"(?![0-9A-Fa-f])"
_RRN = re.compile(
    _START + r"\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])[-\s]?[1-8]\d{6}" + _END
)
_PHONE = re.compile(
    _START + r"(?:\+82[-\s]?1[016789]|01[016789])[-.\s]?\d{3,4}[-.\s]?\d{4}" + _END
)
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
_CARD = re.compile(_START + r"\d{4}([-\s]?)\d{4}\1\d{4}\1\d{4}" + _END)
# 위 형식이 들어 있을 수 있는 값만 빠르게 골라내는 조건
_CANDIDATE = re.compile(r"@|\d[\d\s.\-]{8}")
_BARCODE_NAME = re.compile(r"바코드|barcode|^(ean|jan|gtin)(13|code|코드)?$")
_MIN_BARCODES = 5
_MASKED = re.compile(r"\[(?:%s)(?: [0-9a-f]{12})?\]" % "|".join(KINDS.values()))

# 컬럼명으로 판단하는 규칙. 공백과 밑줄을 제거한 소문자 이름에 적용합니다.
_NAME_HINTS = [
    ("rrn", re.compile(r"주민(등록)?번호|외국인등록번호|residentno|residentnumber|^rrn$|^ssn$")),
    ("phone", re.compile(r"전화|연락처|휴대폰|핸드폰|휴대전화|phone|mobile|^tel$|telno")),
    ("email", re.compile(r"이메일|email|메일주소")),
    ("card", re.compile(r"카드번호|cardno|cardnumber")),
    ("account", re.compile(r"계좌|accountno|accountnumber|bankaccount")),
    ("birth", re.compile(r"생년월일|생일|birth|^dob$")),
    ("address", re.compile(r"^(?!.*(ip|mac|메일|email)).*(주소|거주지|address)")),
    ("name", re.compile(
        r"^(이름|성명|성함|name|fullname)$"
        r"|(고객|회원|직원|사원|환자|학생|보호자|수령인|수취인|예금주|담당자|신청인|계약자|대표자)(이름|성명|성함|명)$"
        r"|^(담당자|수령인|수취인|예금주|신청인|계약자|대표자)$"
        r"|(customer|member|employee|patient|student|contact|user)name$"
    )),
]


def _luhn(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        n = int(ch)
        if i % 2:
            n = n * 2 - 9 if n > 4 else n * 2
        total += n
    return total % 10 == 0


def _is_card(match: re.Match) -> bool:
    return _luhn(re.sub(r"\D", "", match.group()))


def _is_barcode(digits: str) -> bool:
    """EAN-13 검증 숫자 확인. 국내 바코드(880...)는 주민등록번호와 자릿수와 형식이 겹칩니다."""
    total = sum(int(ch) * (3 if i % 2 else 1) for i, ch in enumerate(digits[:12]))
    return len(digits) == 13 and (10 - total % 10) % 10 == int(digits[12])


def _restored_kind(text: str) -> Optional[str]:
    """
    숫자로 읽히며 앞자리 0이 사라진 전화번호(010...)와 2000년대생 주민등록번호를 추정.

    금액이나 일련번호와 겹칠 수 있으므로 컬럼 값의 과반이 해당할 때만 사용해야 합니다.
    """
    if not (text.isascii() and text.isdigit()):
        return None
    if re.fullmatch(r"10[1-9]\d{7}", text):
        return "phone"
    if 10 <= len(text) <= 12:
        restored = text.zfill(13)
        if _RRN.fullmatch(restored) and restored[6] in "3478":
            return "rrn"
    return None


def to_text(value: Any) -> str:
    """비교와 가림에 쓸 문자열. 엑셀에서 실수로 읽힌 번호의 '.0'은 제거합니다."""
    text = str(value).strip()
    return text[:-2] if isinstance(value, float) and text.endswith(".0") else text


def _match_kind(text: str) -> tuple[Optional[str], bool]:
    """텍스트에서 찾은 (종류, 값 전체가 그 종류인지)를 반환."""
    if not _CANDIDATE.search(text):
        return None, False
    for kind, pattern in (("rrn", _RRN), ("card", _CARD), ("phone", _PHONE), ("email", _EMAIL)):
        for match in pattern.finditer(text):
            if kind == "card" and not _is_card(match):
                continue
            return kind, match.group() == text
    return None, False


def _normalize_name(column: str) -> str:
    return re.sub(r"[\s_]+", "", str(column)).lower()


def kind_from_name(column: str) -> Optional[str]:
    """컬럼명만으로 추정한 개인정보 종류."""
    normalized = _normalize_name(column)
    for kind, pattern in _NAME_HINTS:
        if pattern.search(normalized):
            return kind
    return None


def detect_column(column: str, values: Iterable[Any]) -> Optional[str]:
    """
    컬럼의 개인정보 종류를 판단. 해당 없으면 None.

    값의 과반이 통째로 한 종류의 번호이면 그 종류로, 일부 값에만 섞여 있으면
    "text"로 봅니다. 이미 가려진 값만 있는 컬럼은 다시 가리지 않습니다.
    주민등록번호로 보이는 값이 모두 유효한 바코드이면 바코드 컬럼으로 봅니다.
    """
    total, full, restored, partial = 0, {}, {}, False
    rrn_values: set[str] = set()
    for value in values:
        if value is None or value != value:
            continue
        text = to_text(value)
        if not text or _MASKED.fullmatch(text):
            continue
        total += 1
        kind, is_full = _match_kind(text)
        if kind and is_full:
            full[kind] = full.get(kind, 0) + 1
            if kind == "rrn":
                rrn_values.add(text)
        elif kind:
            partial = True
        else:
            guess = _restored_kind(text)
            if guess:
                restored[guess] = restored.get(guess, 0) + 1

    if not total:
        return None
    hinted = kind_from_name(column)
    if hinted:
        return hinted
    enough = len(rrn_values) >= _MIN_BARCODES or _BARCODE_NAME.search(_normalize_name(column))
    if rrn_values and enough and all(_is_barcode(value) for value in rrn_values):
        del full["rrn"]
        restored.pop("rrn", None)
    counts = {kind: full.get(kind, 0) + restored.get(kind, 0) for kind in {*full, *restored}}
    if counts:
        kind, count = max(counts.items(), key=lambda item: item[1])
        if count * 2 > total:
            return kind
    return "text" if full or partial else None


def detect_columns(rows: list[dict]) -> dict[str, str]:
    """조회 결과 행 목록에서 {컬럼명: 종류}를 반환."""
    if not rows:
        return {}
    found = {c: detect_column(c, (row.get(c) for row in rows)) for c in rows[0]}
    return {c: kind for c, kind in found.items() if kind}


def mask_text(text: Optional[str]) -> Optional[str]:
    """문장 안의 주민번호, 카드번호, 전화번호, 이메일을 표식으로 바꿈."""
    if not text:
        return text
    text = _RRN.sub("[주민등록번호]", text)
    text = _CARD.sub(lambda m: "[카드번호]" if _is_card(m) else m.group(), text)
    text = _PHONE.sub("[전화번호]", text)
    return _EMAIL.sub("[이메일]", text)


def mask_value(kind: str, value: Any, key: Optional[bytes] = None) -> Optional[str]:
    """
    값을 가린 문자열을 반환.

    key가 있으면 같은 값에 같은 12자리 표식을 붙입니다. 번호류는 하이픈 유무가 달라도
    같은 표식이 됩니다. key를 모르면 표식으로 원래 값을 추측해 확인할 수 없습니다.
    """
    if value is None or value != value:
        return None
    text = to_text(value)
    if not text or _MASKED.fullmatch(text):
        return text
    if kind == "text":
        return mask_text(text)
    label = KINDS[kind]
    if key is None:
        return f"[{label}]"
    normalized = text.lower()
    if kind in ("rrn", "phone", "card", "account"):
        normalized = re.sub(r"\D", "", text) or normalized
        if kind == "phone":
            # 엑셀에서 앞자리 0이 사라진 번호와 +82 표기를 같은 번호로 취급
            normalized = re.sub(r"^(82|0)(?=1)", "", normalized)
        elif kind == "rrn":
            normalized = normalized.zfill(13)
    token = hmac.new(key, f"{kind}:{normalized}".encode(), hashlib.sha256).hexdigest()[:12]
    return f"[{label} {token}]"


def mask_rows(rows: list[dict], key: Optional[bytes] = None) -> list[dict]:
    """조회 결과에서 개인정보 컬럼을 탐지해 가린 새 목록을 반환."""
    kinds = detect_columns(rows)
    if not kinds:
        return rows
    return [
        {c: mask_value(kinds[c], v, key) if c in kinds else v for c, v in row.items()}
        for row in rows
    ]
