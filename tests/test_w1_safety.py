"""W1 안전장치 (2026-12-21).

1. 공개 대시보드(/api/logs)에 사용자가 올린 자료로 만든 질문·답변이 보이지 않는다.
2. AI가 출처 번호를 빠뜨려도 엉뚱한 첫 번째 자료를 출처로 붙이지 않는다.
3. 일반 대화 답변이 학교마다 다른 학사 숫자(학점·날짜·금액)를 지어내면 버린다.
4. 하루 질문 제한: 사용자·IP·전체. 상담 안내는 한도와 상관없이 나간다.
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from app.llm import GENERAL, GROUNDED, NOT_FOUND
from app.pdf_loader import Chunk
from app.service import PRIVATE_ANSWER, PRIVATE_QUESTION, QAService, RateLimitError, sources_by_overlap
from app.store import open_store
from app.retriever import BM25Index

from conftest import SAMPLE_DIR, USER_A, USER_B, headers
from test_general_chat import FakeLLM


def _service(settings, llm) -> QAService:
    svc = QAService(settings, open_store(settings), BM25Index(), llm)
    svc.ingest_school_dir(SAMPLE_DIR)
    return svc


def _upload_secret(svc: QAService) -> None:
    svc.store.add_document(USER_A, "user", "내_상담기록.pdf", 1, "h-secret", [
        Chunk(1, 0, "홍길동 학생 비밀 상담 기록: 가정 형편으로 휴학을 고민하고 있음. 연락처 메모"),
    ])
    svc.reindex()


# ---------- 1. 공개 대시보드 ----------

def test_dashboard_hides_answers_from_uploaded_documents(settings):
    svc = _service(settings, FakeLLM("홍길동 학생은 가정 형편으로 휴학을 고민하고 있습니다. [1]"))
    _upload_secret(svc)
    r = svc.ask(USER_A, "상담 기록 내용 알려줘", "mine")
    assert r["mode"] == GROUNDED
    item = svc.recent_logs(5)[0]
    assert item["question"] == PRIVATE_QUESTION and item["answer"] == PRIVATE_ANSWER
    assert item["sources"] == [] and "홍길동" not in str(item)


def test_dashboard_hides_private_answer_even_in_all_scope(settings):
    """전체 범위로 물었어도 근거가 내 자료면 가린다."""
    svc = _service(settings, FakeLLM("홍길동 학생 상담 기록에 휴학 고민이 적혀 있습니다. [1]"))
    _upload_secret(svc)
    r = svc.ask(USER_A, "홍길동 상담 기록", "all")
    assert r["mode"] == GROUNDED and r["sources"][0]["file"] == "내_상담기록.pdf"
    item = svc.recent_logs(5)[0]
    assert item["answer"] == PRIVATE_ANSWER and "홍길동" not in str(item)


def test_dashboard_keeps_school_answers_and_drops_internal_fields(settings):
    svc = _service(settings, FakeLLM("휴학은 학기 개시일 전까지 신청합니다. [1]"))
    svc.ask(USER_A, "휴학 신청 기간", "all")
    item = svc.recent_logs(5)[0]
    assert item["question"] == "휴학 신청 기간" and item["sources"]
    assert "scope" not in item and all("document_id" not in s for s in item["sources"])


def test_api_logs_hide_private(staff, sample_pdf):
    client = staff   # 대시보드는 관리자만 본다
    client.post("/api/documents", headers=headers(), files={"file": ("내것.pdf", sample_pdf, "application/pdf")})
    client.post("/api/ask", headers=headers(), json={"question": "휴학 신청은 언제", "scope": "mine"})
    item = client.get("/api/admin/logs").json()["items"][0]
    assert item["question"] == PRIVATE_QUESTION and item["answer"] == PRIVATE_ANSWER


# ---------- 2. 출처 ----------

def test_missing_citation_does_not_attach_unrelated_first_source(settings):
    svc = _service(settings, FakeLLM("동아리 가입은 3월 첫 주 동아리 박람회에서 합니다."))
    r = svc.ask(USER_A, "휴학 신청 기간", "all")
    assert r["mode"] == NOT_FOUND and r["sources"] == []


def test_missing_citation_uses_overlapping_source(settings):
    svc = _service(settings, FakeLLM("x"))
    ids = {d.id for d in svc.store.list_documents(USER_A)}
    hits = svc.index.search("휴학 신청", ids, 5)
    assert hits
    answer = hits[0].chunk.text[:80]
    assert sources_by_overlap(answer, hits)[0] is hits[0]


# ---------- 3. 일반 대화 숫자 ----------

def test_general_answer_with_invented_credits_is_dropped(settings):
    svc = _service(settings, FakeLLM("[일반] 보통 졸업하려면 130학점이 필요해요."))
    r = svc.ask(USER_A, "졸업하려면 몇 학점 필요해?", "all")
    assert r["mode"] == NOT_FOUND and "130" not in r["answer"]


def test_general_chat_without_numbers_still_works(settings):
    svc = _service(settings, FakeLLM("[일반] 안녕하세요! 학사 질문을 해 보세요."))
    assert svc.ask(USER_A, "안녕", "all")["mode"] == GENERAL


# ---------- 4. 하루 질문 제한 ----------

def _limited(settings, **limits):
    return _service(replace(settings, **limits), FakeLLM("[일반] 안녕하세요."))


def test_daily_user_limit(settings):
    svc = _limited(settings, daily_question_limit=2)
    svc.ask(USER_A, "안녕", "all", limit=True)
    svc.ask(USER_A, "안녕2", "all", limit=True)
    with pytest.raises(RateLimitError):
        svc.ask(USER_A, "안녕3", "all", limit=True)
    svc.ask(USER_B, "안녕", "all", limit=True)       # 다른 사용자는 영향 없음
    svc.ask(USER_A, "안녕4", "all")                  # 평가 도구처럼 limit=False면 제한 없음


def test_crisis_reply_ignores_limit(settings):
    svc = _limited(settings, daily_question_limit=1)
    svc.ask(USER_A, "안녕", "all", limit=True)
    r = svc.ask(USER_A, "너무 힘들어서 죽고 싶어", "all", limit=True)
    assert "109" in r["answer"]


def test_daily_ip_and_total_limit(settings):
    svc = _limited(settings, daily_ip_limit=2)
    svc.ask(USER_A, "안녕", "all", limit=True, client_ip="1.2.3.4")
    svc.ask(USER_B, "안녕", "all", limit=True, client_ip="1.2.3.4")
    with pytest.raises(RateLimitError):
        svc.ask("33333333-3333-4333-8333-333333333333", "안녕", "all", limit=True, client_ip="1.2.3.4")
    total = _limited(settings, daily_total_limit=1)
    with pytest.raises(RateLimitError):   # 위에서 이미 같은 DB에 2개가 쌓였다
        total.ask(USER_A, "안녕", "all", limit=True)


def test_api_returns_429(settings):
    from fastapi.testclient import TestClient
    from app.main import create_app

    with TestClient(create_app(replace(settings, daily_question_limit=1))) as c:
        assert c.post("/api/ask", headers=headers(), json={"question": "휴학 신청"}).status_code == 200
        r = c.post("/api/ask", headers=headers(), json={"question": "휴학 신청"})
        assert r.status_code == 429 and "하루 1개" in r.json()["detail"]
