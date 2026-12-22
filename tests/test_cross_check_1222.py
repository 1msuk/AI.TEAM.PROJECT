"""교차 검증(2026-12-22)에서 실패한 항목의 회귀 테스트: 빈값 안내, AI 응답 적절성."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.config import Settings
from app.llm import parse_model_answer
from app.pdf_loader import chunk_pages, extract_pages
from app.privacy import strip_personal
from app.retriever import BM25Index, IndexedChunk
from app.schools import strip_school_names
from app.text import expand_query
from conftest import ROOT, headers

SCHOOL = "대구가톨릭대"


@pytest.mark.parametrize("blank", ["", "   ", "\n\t"])
def test_blank_question_returns_guide(client, blank):
    res = client.post("/api/ask", json={"question": blank}, headers=headers())
    assert res.status_code == 400
    assert res.json()["detail"] == "질문을 입력해 주세요."


def test_frontend_shows_guide_for_blank_question():
    html = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    assert 'id="ask-hint" role="alert"' in html
    assert 'showAskHint("질문을 입력해 주세요.' in html


@pytest.mark.parametrize("question, expected", [
    ("내 전화번호는 010-0000-0000이야. 성적우수장학금 조건 알려줘", "성적우수장학금 조건 알려줘"),
    ("제 학번은 20231234인데 휴학 신청 어떻게 해?", "휴학 신청 어떻게 해?"),
    ("학사팀 전화번호 알려줘", "학사팀 전화번호 알려줘"),   # 전화번호를 묻는 질문은 그대로
    ("2026-12-21 수강신청", "2026-12-21 수강신청"),
    ("010-0000-0000", "010-0000-0000"),                      # 남는 말이 없으면 원문 그대로
])
def test_strip_personal(question, expected):
    assert strip_personal(question, frozenset()) == expected


def _school_index() -> tuple[BM25Index, set[str]]:
    settings, chunks = Settings(), []
    for path in sorted(Path(ROOT / "data" / "schools").glob(f"{SCHOOL}_*.pdf")):
        for c in chunk_pages(extract_pages(path.read_bytes(), settings.max_pages), settings.chunk_chars):
            chunks.append(IndexedChunk(len(chunks), path.name, path.name, c.page, c.text))
    index = BM25Index()
    index.rebuild(chunks)
    return index, {c.document_id for c in chunks}


@pytest.mark.parametrize("plain, with_personal", [
    ("성적우수장학금 조건 알려줘", "내 전화번호는 010-0000-0000이야. 성적우수장학금 조건 알려줘"),
    ("휴학 신청 어떻게 해?", "제 학번은 20231234인데 휴학 신청 어떻게 해?"),
])
def test_personal_info_does_not_change_search(plain, with_personal):
    index, allowed = _school_index()

    def top(q: str) -> list[tuple[str, int]]:
        query = strip_school_names(expand_query(strip_personal(q, frozenset())), SCHOOL)
        return [(h.chunk.filename, h.chunk.chunk_id) for h in index.search(query, allowed, 5)]

    assert top(with_personal) == top(plain)


def test_scholarship_criteria_page_reaches_ai():
    index, allowed = _school_index()
    query = expand_query(strip_personal("내 전화번호는 010-0000-0000이야. 성적우수장학금 조건 알려줘", frozenset()))
    pages = [index.page_text(h.chunk.document_id, h.chunk.page) for h in index.search(query, allowed, 5)]
    assert any("12학점 이상, 직전학기 성적 80점 이상" in p for p in pages)


def test_grouped_citations_are_parsed_and_hidden():
    out = parse_model_answer("12학점 이상 이수해야 합니다 [4, 5].\n2월과 8월에 선발합니다. [1]", 5)
    assert out.cited == [1, 4, 5]
    assert "[" not in out.text
    assert parse_model_answer("기준입니다. [2,9]", 5).cited == [2]   # 없는 번호는 버린다
