"""자료 목록 질문과 질문 표현 보강 (2026-12-21).

1. "더 최신 파일 있어?" 같은 질문은 AI가 둘러대지 않고 실제 가진 파일 목록으로 답한다.
2. "내 학점 어디서 봐"는 장학금 자료가 아니라 성적조회 자료를 찾는다.
"""

from __future__ import annotations

import pytest

from app.llm import GENERAL
from app.service import QAService, asks_about_catalog, document_title
from app.store import open_store
from app.retriever import BM25Index
from app.text import expand_query

from conftest import SAMPLE_DIR, USER_A
from test_general_chat import FakeLLM


def _service(settings, llm) -> QAService:
    svc = QAService(settings, open_store(settings), BM25Index(), llm)
    svc.ingest_school_dir(SAMPLE_DIR)
    return svc


@pytest.mark.parametrize("q", ["더 최신 파일 있어?", "어떤 자료 있어?", "자료는 언제 기준이야?", "무슨 파일 갖고 있어"])
def test_detects_catalog_question(q):
    assert asks_about_catalog(q)


@pytest.mark.parametrize("q", ["휴학 관련 자료 있어?", "어떤 문서를 제출해야 해?", "어떤 자료 필요해?", "내 자료 요약",
                               "장학금 신청 서류 뭐야"])
def test_topic_or_paperwork_question_is_not_catalog(q):
    assert not asks_about_catalog(q)


def test_catalog_answer_lists_files_without_calling_ai(settings):
    llm = FakeLLM("[일반] 더 최신 파일은 없어요.")
    svc = _service(settings, llm)
    r = svc.ask(USER_A, "더 최신 파일 있어?", "all")
    assert llm.calls == [] and r["mode"] == GENERAL
    assert "4종" in r["answer"] and "교내장학금 안내" in r["answer"]   # 가상 자료 4개 (학교 이름 없음)


def test_document_title():
    assert document_title("계명대_학사업무_세부일정_2026-2.pdf") == "학사업무 세부일정 2026-2"
    assert document_title("휴학_복학_안내.pdf") == "복학 안내"


def test_catalog_for_one_school(settings):
    svc = _service(settings, FakeLLM("x"))
    svc.store.add_document("school", "school", "계명대_학사일정_2026.pdf", 6, "h-k", [])
    assert "계명대 자료는 지금 1종" in svc._catalog_answer("계명대")
    assert "학사일정 2026 (6쪽)" in svc._catalog_answer("계명대")
    assert "아직 등록되어 있지 않아요" in svc._catalog_answer("없는대")


@pytest.mark.parametrize("q,extra", [("내 학점 어디서봐", "성적조회"), ("성적 어디서 확인해?", "성적조회"),
                                     ("등록금 언제 내야 돼?", "납부"), ("졸업하려면 몇 학점?", "졸업학점"),
                                     ("휴학 최대 몇 번까지 돼?", "통산")])
def test_expand_query(q, extra):
    assert extra in expand_query(q)


@pytest.mark.parametrize("q", ["학사경고 기준이 뭐야?", "수강 철회하면 성적표에 나와?", "졸업 요건 알려줘"])
def test_expand_query_leaves_other_questions(q):
    assert expand_query(q) == q   # "성적표에 나와?"는 성적 조회가 아니다 (평가 q06 회귀로 확인)
