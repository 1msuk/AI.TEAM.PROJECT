"""외부 AI(Gemini·Claude)로 보내기 전에 사용자가 쓴 글에서 개인정보를 가린다 (12-22).

가리는 대상: 사용자가 직접 쓴 것과 사용자가 올린 자료
  - 질문, 앞 대화(최근 3번), 영어 질문 번역·이어지는 질문 재작성에 보내는 글
  - 사용자가 올린 PDF에서 뽑은 조각과 그 파일 이름
가리지 않는 것: 학교 공식 자료 (학사팀 전화번호 같은 공개 연락처가 답에 필요함)

DB의 질문 기록(chat_logs)은 원문 그대로 둔다. 서버 밖으로 나가지 않고, 대시보드에서는 따로 가려서 보여 준다.
검색어에서는 개인정보와 그 이름표("내 전화번호는 …이야")를 뺀다 (strip_personal). 남겨 두면 '전화번호'가 학사문의처
자료와 맞아 정작 물어본 자료가 상위 결과에서 밀려난다 (12-22 교차 검증).

한계: "옆자리 민수가 휴학했대"처럼 문장에 섞인 이름은 알아내지 못한다. "성명 홍길동"처럼 이름표가 붙은 것만 가린다.
그래서 화면에도 이름을 적지 말라고 안내한다.
"""

from __future__ import annotations

import re
from dataclasses import replace

_MOBILE = r"(?:\+82[- .]?|0)1[016789][- .]?\d{3,4}[- .]?\d{4}"
_LANDLINE = r"0(?:2|[3-6]\d|70)\)?[- .]\d{3,4}[- .]\d{4}"
_DATE = r"\d{2,4}\s*[.\-/년]\s*\d{1,2}\s*[.\-/월]\s*\d{1,2}\s*일?|\d{8}|\d{6}"
# '이름' 뒤에 와도 사람 이름이 아닌 말 (표 머리글)
_NOT_NAME = r"(?!학번|학과|학년|전공|소속|생년|주소|연락|전화|성별|날짜|서명|이메일)"

# (종류, 정규식, 남길 앞부분 그룹이 있는지). 위에서부터 차례로 적용하므로 긴 형식을 먼저 둔다.
_RULES: tuple[tuple[str, re.Pattern[str], bool], ...] = (
    ("이메일", re.compile(r"[\w.+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+"), False),
    ("주민번호", re.compile(r"(?<!\d)\d{6}\s?-\s?[1-8]\d{6}(?!\d)|(?<!\d)\d{6}[1-8]\d{6}(?!\d)"), False),
    ("카드번호", re.compile(r"(?<!\d)\d{4}([- ])\d{4}\1\d{4}\1\d{4}(?!\d)"), False),
    ("전화번호", re.compile(rf"(?<!\d)(?<!\d-)(?:{_MOBILE}|{_LANDLINE})(?!\d|-\d)"), False),
    ("생년월일", re.compile(rf"(생년월일\s*(?:은|는)?\s*[:：]?\s*)(?:{_DATE})"), True),
    ("학번", re.compile(r"(학번\s*(?:은|는|이)?\s*[:：]?\s*)\d{5,10}(?!\d)"), True),
    # 이름표 없는 8자리 이상 숫자도 학번으로 본다. 금액·인원(12345678원)은 뺀다.
    ("학번", re.compile(r"(?<!\d)(?<!\d[.,-])\d{8,}(?!\d|[.,-]\d|\s*(?:원|명|건|개))"), False),
    # 하이픈으로 이은 10자리 이상 번호 (2026-12-21 같은 날짜는 8자리라 걸리지 않는다)
    ("계좌번호", re.compile(r"(?<!\d)(?<!\d-)(?=(?:\d-?){10,16}(?!\d))\d{2,6}(?:-\d{2,7}){1,3}(?!\d|-\d)"), False),
    ("이름", re.compile(rf"((?:이름|성\s?명|학생명|성함)\s*[:：]\s*){_NOT_NAME}[가-힣]{{2,4}}"), True),
    ("이름", re.compile(rf"((?:성\s?명|학생명)[ \t]+){_NOT_NAME}[가-힣]{{2,4}}(?=\s|$)"), True),
    ("이름", re.compile(r"((?:제|내|저의|나의)\s*(?:이름|성함)\s*(?:은|는)\s*)[가-힣]{2,4}?"
                      r"(?=\s*(?:이고|이며|입니다|이에요|예요|이야|야|인데|라고|이라고|[,.!]|$))"), True),
    ("주소", re.compile(r"((?:집\s*)?주소\s*[:：][ \t]*)(?!\s*https?:)[^\n]{4,80}"), True),
)


# 글에 남기는 표시. 번호가 학번인지 확실하지 않으므로 '숫자 가림'이라고 쓴다. 나머지는 [종류] 그대로
_TOKENS = {"학번": "[숫자 가림]"}
_PUBLIC_KINDS = ("이메일", "전화번호", "계좌번호")   # 학교 공개 연락처와 같은 값이면 가리지 않는 종류


def _token(kind: str) -> str:
    return _TOKENS.get(kind, f"[{kind}]")


def public_contacts(texts) -> frozenset[str]:
    """학교 공개 자료에 나오는 전화번호·이메일 모음 (가리지 않을 값)."""
    found: set[str] = set()
    for text in texts:
        for kind, pattern, _ in _RULES:
            if kind in ("이메일", "전화번호"):
                found.update(_key(m.group(0)) for m in pattern.finditer(text or ""))
    return frozenset(found)


def mask(text: str | None, keep: frozenset[str] | None = None) -> tuple[str, set[str]]:
    """가린 글과 가린 종류(예: {"학번"})를 돌려준다.

    keep: 학교 공개 연락처 (public_contacts). 주지 않으면 지역번호 전화(053-…)는 학교 번호일 수 있어 그대로 둔다.
    """
    out, kinds = text or "", set()
    for kind, pattern, has_prefix in _RULES:
        def _sub(m: re.Match[str], kind: str = kind, has_prefix: bool = has_prefix) -> str:
            value = m.group(0)
            if kind in _PUBLIC_KINDS:
                if keep is None and re.fullmatch(_LANDLINE, value):
                    return value
                if keep and _key(value) in keep:
                    return value
            kinds.add(kind)
            return (m.group(1) if has_prefix else "") + _token(kind)
        out = pattern.sub(_sub, out)
    return out, kinds


def redact(text: str | None, keep: frozenset[str] | None = None) -> str:
    """개인정보로 보이는 부분을 [이메일]·[전화번호]처럼 바꾼 글을 돌려준다."""
    return mask(text, keep)[0]


_ANY_TOKEN = "|".join(re.escape(_token(kind)) for kind in dict.fromkeys(kind for kind, _, _ in _RULES))
# "내 전화번호는 [전화번호]이야." 처럼 자기 정보를 알리는 부분 (앞의 이름표와 뒤의 어미까지)
_SELF_INFO_RE = re.compile(
    r"(?:(?:내|제|저의|나의)\s*)?(?:(?:휴대)?전화\s*번호|휴대폰(?:\s*번호)?|연락처|학번|이메일|주민번호|계좌번호|생년월일|이름|주소)?"
    rf"\s*(?:은|는|이|가)?\s*[:：]?\s*(?:{_ANY_TOKEN})\s*(?:입니다|이에요|예요|이야|야|이고|인데)?[.,!]?")


def strip_personal(text: str, keep: frozenset[str] | None = None) -> str:
    """검색어에서 개인정보와 그 이름표를 뺀다. 개인정보가 없거나 빼고 남는 말이 없으면 원문 그대로."""
    masked, kinds = mask(text, keep)
    if not kinds:
        return text
    return re.sub(r"\s{2,}", " ", _SELF_INFO_RE.sub(" ", masked)).strip() or text


def count_redactions(original: str | None, redacted: str) -> int:
    """로그용: 몇 군데를 가렸는지 (가린 내용은 로그에 남기지 않는다)."""
    tokens = {_token(kind) for kind, _, _ in _RULES}
    return sum(redacted.count(t) - (original or "").count(t) for t in tokens)


def redact_turns(turns: list[dict], keep: frozenset[str] | None = None) -> list[dict]:
    """앞 대화 [{"q": 질문, "a": 답변}]의 질문과 답변을 모두 가린다."""
    return [{**t, "q": redact(t.get("q"), keep), "a": redact(t.get("a"), keep)} for t in turns]


def redact_user_hits(hits: list, user_document_ids: set[str], keep: frozenset[str] | None = None,
                     names: dict[str, str] | None = None) -> list:
    """검색 결과 중 사용자가 올린 자료 조각만 본문·파일 이름을 가린 복사본으로 바꾼다 (학교 자료는 그대로).

    names: {문서 ID: 대신 쓸 파일 이름}. 개인 문서의 파일 이름에는 사람 이름이 들어 있을 수 있어 별명으로 바꾼다.
    """
    out = []
    for h in hits:
        if h.chunk.document_id in user_document_ids:
            name = (names or {}).get(h.chunk.document_id) or redact(h.chunk.filename, keep)
            h = replace(h, chunk=replace(h.chunk, text=redact(h.chunk.text, keep), filename=name))
        out.append(h)
    return out


def _key(value: str) -> str:
    """053-850-3574, 053) 850-3574, 053 850 3574를 같은 번호로 본다."""
    return value.lower() if "@" in value else re.sub(r"\D", "", value)
