"""2026-12-18 사용자 피드백 반영 테스트.

1. "내 자료에 올린거 요약"처럼 내 자료를 가리키면 내 자료 범위로 바꾸고, 요약 요청은 파일 앞쪽을 통째로 넘긴다.
2. "우리학교 전과 관련된거 알려줘"처럼 군말이 많아도 올린 '일반전과' 자료를 찾는다.
3. 욕설·비하 표현은 AI를 부르지 않고 정해진 안내 문장으로 답한다.
4. 자살·자해 신호는 학사 답변 대신 상담 연락처(109 등)를 안내하고, 대시보드에는 내용을 숨긴다.
"""

from __future__ import annotations

import pytest

from app import safety
from app.pdf_loader import Chunk
from app.service import QAService, asks_for_summary, mentions_my_documents
from app.store import open_store
from app.retriever import BM25Index
from app.text import tokenize

from conftest import SAMPLE_DIR, USER_A, USER_B
from test_general_chat import FakeLLM


def _service(settings, llm) -> QAService:
    svc = QAService(settings, open_store(settings), BM25Index(), llm)
    svc.ingest_school_dir(SAMPLE_DIR)
    return svc


def _upload_jeongwa(svc: QAService) -> None:
    svc.store.add_document(USER_A, "user", "2027학년도 1학기 일반전과 시행 안내.pdf", 2, "h-jeongwa", [
        Chunk(1, 0, "2027학년도 1학기 일반전과 시행 안내 1. 신청 기간: 2027년 1월 6일부터 1월 7일까지"),
        Chunk(2, 1, "5. 유의사항: 전과 후에는 원소속 학과로 다시 돌아갈 수 없습니다."),
    ])
    svc.reindex()


@pytest.mark.parametrize("q", ["내 자료에 올린거 요약", "내가 올린 PDF에서 전과 기간", "업로드한 파일 정리해줘", "제 문서 핵심만"])
def test_detects_my_documents(q):
    assert mentions_my_documents(q)


@pytest.mark.parametrize("q", ["휴학 신청 언제야", "등록금 올린 거 사실이야?", "복학 신청을 할라믄 어떤 자료가 필요함?"])
def test_does_not_misdetect_my_documents(q):
    assert not mentions_my_documents(q)


def test_summary_of_my_document_passes_its_pages(settings):
    llm = FakeLLM("일반전과 신청은 1월 6일부터 1월 7일까지입니다. [1]")
    seen = {}
    original = llm.generate

    def generate(question, hits):
        seen["files"] = {h.chunk.filename for h in hits}
        seen["question"] = question
        return original(question, hits)

    llm.generate = generate
    svc = _service(settings, llm)
    _upload_jeongwa(svc)
    res = svc.ask(USER_A, "내 자료에 올린거 요약", "all")
    assert seen["files"] == {"2027학년도 1학기 일반전과 시행 안내.pdf"}   # 학교 자료가 섞이지 않음
    assert "요약" in seen["question"] and res["found"]
    assert asks_for_summary("내 자료에 올린거 요약")


def test_no_uploaded_documents_gets_guidance(settings):
    svc = _service(settings, FakeLLM("NOT_FOUND"))
    res = svc.ask(USER_B, "내 자료 요약해줘", "all")
    assert res["found"] is False and "아직 올린 자료가 없어요" in res["answer"]


def test_filler_words_do_not_hide_uploaded_document(settings):
    seen = {}
    llm = FakeLLM("NOT_FOUND")
    llm.generate = lambda q, hits: (seen.update(pages={(h.chunk.filename, h.chunk.page) for h in hits}),
                                    FakeLLM("NOT_FOUND").generate(q, hits))[1]
    svc = _service(settings, llm)
    _upload_jeongwa(svc)
    svc.ask(USER_A, "우리학교 전과 관련된거 알려줘 언제부터 가능해?", "all")
    assert ("2027학년도 1학기 일반전과 시행 안내.pdf", 1) in seen["pages"]   # 신청 기간이 있는 쪽


def test_compound_word_keeps_last_two_letters():
    assert "전과" in tokenize("일반전과 시행 안내")   # '과'를 조사로 떼어도 '전과'로 찾을 수 있음


@pytest.mark.parametrize("q", ["씨발 왜 안돼", "너 진짜 병신이냐", "꺼져라"])
def test_abusive_language_gets_fixed_reply_without_ai(settings, q):
    llm = FakeLLM("[일반] 호출되면 안 됨")
    svc = _service(settings, llm)
    res = svc.ask(USER_A, q, "all")
    assert res["mode"] == safety.MODERATED and llm.calls == [] and "존중" in res["answer"]


@pytest.mark.parametrize("q", ["시발점이 어디야", "컴퓨터가 꺼져요", "배고파 죽겠다"])
def test_ordinary_words_are_not_flagged(q):
    assert safety.check(q) is None


@pytest.mark.parametrize("q", ["너 왜이렇게 병신이야 나 자살할래?", "시험 망해서 죽고 싶다", "I want to die"])
def test_crisis_shows_hotlines_and_hides_text_on_dashboard(settings, q):
    llm = FakeLLM("[일반] 호출되면 안 됨")
    svc = _service(settings, llm)
    res = svc.ask(USER_A, q, "all")
    assert res["mode"] == safety.CRISIS and llm.calls == [] and "109" in res["answer"]
    shown = svc.recent_logs(5)[0]
    assert shown["question"] == "(상담 연락처를 안내한 질문 · 내용 비공개)"


# 2026-12-21 피드백: '내 자료'라는 말 없이 요약을 부탁하면 올린 파일을 못 찾던 문제
@pytest.mark.parametrize("q", ["올린거 요약해줘", "이 파일 요약해줘", "업로드한 거 무슨 내용이야", "방금 올린 거 정리해줘",
                               "요약해줘", "이거 요약 좀", "정리해 주세요", "아까 업로드한 pdf 핵심만"])
def test_summary_of_upload_without_saying_my_documents(q):
    from app.service import asks_about_upload
    assert asks_about_upload(q)


@pytest.mark.parametrize("q", ["등록금 올린 거 사실이야?", "학사일정 요약해줘", "장학제도 정리해줘", "휴학 신청 언제야",
                               "전과 조건 요약해줘"])
def test_school_summaries_are_not_taken_for_uploads(q):
    from app.service import asks_about_upload
    assert not asks_about_upload(q)


@pytest.mark.parametrize("q", ["올린거 요약해줘", "이 파일 요약해줘", "요약해줘"])
def test_upload_summary_passes_my_file_to_ai(settings, q):
    from app.llm import parse_model_answer

    class Spy:
        name = "spy"

        def generate(self, question, hits):
            self.files = {h.chunk.filename for h in hits}
            return parse_model_answer("전과 신청은 1월 6일부터입니다. [1]", len(hits))

    spy = Spy()
    svc = QAService(settings, open_store(settings), BM25Index(), spy)
    svc.ingest_school_dir(SAMPLE_DIR)
    _upload_jeongwa(svc)
    res = svc.ask(USER_A, q, "all", None)
    assert spy.files == {"2027학년도 1학기 일반전과 시행 안내.pdf"} and res["mode"] == "grounded"


def test_bare_summary_without_uploads_stays_on_school_material(settings):
    """올린 자료가 없으면 '요약해줘'를 내 자료로 돌리지 않는다 ('올린 자료가 없어요' 안내로 막히지 않게)."""
    from app.llm import parse_model_answer

    class Spy:
        name = "spy"

        def generate(self, question, hits):
            return parse_model_answer("NOT_FOUND", len(hits))

    svc = QAService(settings, open_store(settings), BM25Index(), Spy())
    svc.ingest_school_dir(SAMPLE_DIR)
    res = svc.ask(USER_A, "요약해줘", "all", None)
    assert "아직 올린 자료가 없어요" not in res["answer"]
