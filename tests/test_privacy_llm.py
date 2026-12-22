"""외부 AI로 보내기 전 개인정보 가리기 (2026-12-22, privacy.py).

질문·앞 대화·사용자가 올린 자료에 든 이메일·휴대전화·주민번호·학번 같은 긴 숫자는 가려서 보내고,
학교 공식 자료(학사팀 전화번호 등)와 짧은 숫자(연도·학점)는 그대로 둔다. 검색과 DB 기록은 원문으로 한다.
"""

from __future__ import annotations

import pytest

from app.llm import parse_model_answer
from app.privacy import count_redactions, redact, redact_turns, redact_user_hits
from app.retriever import BM25Index, IndexedChunk, SearchHit
from app.service import QAService
from app.store import open_store

from conftest import SAMPLE_DIR, USER_A


@pytest.mark.parametrize("text, hidden, label", [
    ("제 이메일은 hong.gildong@example.ac.kr 이에요", "hong.gildong@example.ac.kr", "[이메일]"),
    ("연락처 010-1234-5678로 주세요", "010-1234-5678", "[전화번호]"),
    ("01012345678 번호로", "01012345678", "[전화번호]"),
    ("010 1234 5678", "010 1234 5678", "[전화번호]"),
    ("주민번호 900101-1234567", "900101-1234567", "[주민번호]"),
    ("학번 20231234 인데 휴학 돼?", "20231234", "[숫자 가림]"),
    ("카드 1234-5678-9012-3456", "1234-5678-9012-3456", "[카드번호]"),
])
def test_redact_hides_personal_info(text, hidden, label):
    out = redact(text)
    assert hidden not in out and label in out


@pytest.mark.parametrize("text", [
    "2026학년도 1학기 휴학 신청 기간 알려줘",
    "졸업하려면 130학점 필요해?",
    "학사팀 053-850-3574로 전화하면 돼?",      # 학교 대표번호(지역번호)는 휴대전화가 아니므로 그대로
    "3월 2일부터 3월 6일까지",
    "",
])
def test_redact_keeps_ordinary_text(text):
    assert redact(text) == text


def test_count_and_turns():
    q = "제 번호 010-1111-2222, 메일 a@b.com"
    assert count_redactions(q, redact(q)) == 2
    turns = redact_turns([{"q": "학번 20231234", "a": "학번 20231234 확인했어요"}])
    assert turns == [{"q": "학번 [숫자 가림]", "a": "학번 [숫자 가림] 확인했어요"}]


def test_only_user_document_chunks_are_redacted():
    school = SearchHit(IndexedChunk(1, "school-doc", "학칙.pdf", 1, "문의: 010-9999-8888"), 1.0, 1.0)
    mine = SearchHit(IndexedChunk(2, "my-doc", "홍길동_20231234.pdf", 3, "연락처 010-1234-5678, a@b.com"), 1.0, 1.0)
    out = redact_user_hits([school, mine], {"my-doc"})
    assert out[0] is school                                   # 학교 자료는 손대지 않음
    assert out[1].chunk.text == "연락처 [전화번호], [이메일]"
    assert out[1].chunk.filename == "홍길동_[숫자 가림].pdf"
    assert out[1].chunk.page == 3 and out[1].coverage == 1.0  # 나머지 정보는 그대로
    assert mine.chunk.text.startswith("연락처 010")            # 원본 조각은 바뀌지 않음 (검색 색인 보호)


class RecordingLLM:
    """AI에게 실제로 넘어간 글을 기록하는 가짜 생성기."""
    name = "fake-llm"

    def __init__(self):
        self.sent: list[str] = []

    def rewrite_query(self, question, history):
        self.sent.append(question + " " + " ".join(f"{t['q']} {t['a']}" for t in history))
        return "휴학 신청 기간은 언제야?"

    def translate_query(self, question):
        self.sent.append(question)
        return "휴학 신청"

    def generate(self, question, hits):
        self.sent.append(question + "\n" + "\n".join(h.chunk.text for h in hits))
        return parse_model_answer("NOT_FOUND", len(hits))


def _service(settings, llm):
    svc = QAService(settings, open_store(settings), BM25Index(), llm)
    svc.ingest_school_dir(SAMPLE_DIR)
    return svc


def test_question_and_history_are_redacted_before_ai(settings):
    llm = RecordingLLM()
    svc = _service(settings, llm)
    history = [{"q": "제 학번 20231234이고 메일은 me@school.ac.kr 이에요", "a": "네, 학번 20231234 확인했어요."}]
    r = svc.ask(USER_A, "그럼 010-1234-5678로 연락 줄 수 있어? 휴학은?", "all", history=history)
    sent = "\n".join(llm.sent)
    assert llm.sent, "AI가 한 번도 불리지 않음"
    for secret in ("20231234", "me@school.ac.kr", "010-1234-5678"):
        assert secret not in sent
    assert "[전화번호]" in sent and "[숫자 가림]" in sent
    # DB 질문 기록은 원문 그대로 (서버 밖으로 나가지 않음)
    assert r["log_id"]


def test_english_question_is_redacted_before_translation(settings):
    llm = RecordingLLM()
    svc = _service(settings, llm)
    svc.ask(USER_A, "My student ID is 20231234, how do I take a leave of absence?", "all")
    assert llm.sent and all("20231234" not in s for s in llm.sent)


# ---------- 검색: 학교 이름이 핵심 낱말보다 무겁게 계산되던 문제 (12-22) ----------
def test_strip_school_names():
    from app.schools import strip_school_names
    assert strip_school_names("대구가톨릭대 휴학 신청 기간 알려줘", "대구가톨릭대") == "휴학 신청 기간 알려줘"
    assert strip_school_names("대가대 휴학", "대구가톨릭대") == "휴학"
    assert strip_school_names("경북대 휴학", "대구가톨릭대") == "경북대 휴학"     # 다른 학교 이름은 그대로
    assert strip_school_names("휴학 신청", None) == "휴학 신청"
    assert strip_school_names("대구가톨릭대", "대구가톨릭대") == "대구가톨릭대"   # 다 빠지면 원문
