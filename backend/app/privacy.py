"""외부 AI(Gemini·Claude)로 보내기 전에 사용자가 쓴 글에서 개인정보를 가린다 (12-22).

가리는 대상: 사용자가 직접 쓴 것과 사용자가 올린 자료
  - 질문, 앞 대화(최근 3번), 영어 질문 번역·이어지는 질문 재작성에 보내는 글
  - 사용자가 올린 PDF에서 뽑은 조각과 그 파일 이름
가리지 않는 것: 학교 공식 자료 (학사팀 전화번호 같은 공개 연락처가 답에 필요함)

DB의 질문 기록(chat_logs)은 원문 그대로 둔다. 서버 밖으로 나가지 않고, 대시보드에서는 따로 가려서 보여 준다.
검색도 원문으로 한다 (가린 글로 검색하면 결과가 나빠짐). 가리는 것은 '밖으로 나가는 글'뿐이다.
"""

from __future__ import annotations

import re
from dataclasses import replace

# 순서가 중요하다: 긴 패턴(주민번호)을 먼저 가려야 짧은 패턴(학번)이 그 일부를 먼저 가져가지 않는다.
_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+"), "[이메일]"),
    # 주민등록번호·외국인등록번호: 900101-1234567 (뒷자리 첫 숫자 1~8)
    (re.compile(r"(?<!\d)\d{6}\s?-\s?[1-8]\d{6}(?!\d)"), "[주민번호]"),
    # 휴대전화: 010-1234-5678, 010 1234 5678, 01012345678
    (re.compile(r"(?<!\d)01[016789][\s.-]?\d{3,4}[\s.-]?\d{4}(?!\d)"), "[전화번호]"),
    # 카드번호: 4자리 × 4묶음
    (re.compile(r"(?<!\d)\d{4}[\s-]\d{4}[\s-]\d{4}[\s-]\d{4}(?!\d)"), "[카드번호]"),
    # 학번·계좌번호 등 붙어 있는 8자리 이상 숫자 (연도 2026, 학점 130 같은 짧은 숫자는 그대로)
    (re.compile(r"(?<!\d)\d{8,}(?!\d)"), "[숫자 가림]"),
)


def redact(text: str | None) -> str:
    """개인정보로 보이는 부분을 [이메일]·[전화번호]처럼 바꾼 글을 돌려준다."""
    out = text or ""
    for pattern, label in _RULES:
        out = pattern.sub(label, out)
    return out


def count_redactions(original: str | None, redacted: str) -> int:
    """로그용: 몇 군데를 가렸는지 (가린 내용은 로그에 남기지 않는다)."""
    return sum(redacted.count(label) for _, label in _RULES) - sum(
        (original or "").count(label) for _, label in _RULES)


def redact_turns(turns: list[dict]) -> list[dict]:
    """앞 대화 [{"q": 질문, "a": 답변}]의 질문과 답변을 모두 가린다."""
    return [{**t, "q": redact(t.get("q")), "a": redact(t.get("a"))} for t in turns]


def redact_user_hits(hits: list, user_document_ids: set[str]) -> list:
    """검색 결과 중 사용자가 올린 자료 조각만 본문·파일 이름을 가린 복사본으로 바꾼다 (학교 자료는 그대로)."""
    out = []
    for h in hits:
        if h.chunk.document_id in user_document_ids:
            chunk = replace(h.chunk, text=redact(h.chunk.text), filename=redact(h.chunk.filename))
            h = replace(h, chunk=chunk)
        out.append(h)
    return out
