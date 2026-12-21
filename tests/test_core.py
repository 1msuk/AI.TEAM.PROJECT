"""PDF 처리, 검색, 답변 생성, 검증 단위 테스트."""

from __future__ import annotations

import httpx
import pytest

from app.llm import AnthropicGenerator, ExtractiveGenerator, GenerationError, parse_model_answer
from app.pdf_loader import PdfError, chunk_pages, extract_pages
from app.retriever import BM25Index, IndexedChunk
from app.text import normalize, split_sentences, strip_suffix, tokenize
from app.verifier import verify

from conftest import SAMPLE_DIR


def test_extract_pages_keeps_page_numbers():
    pages = extract_pages((SAMPLE_DIR / "2027-1학기_수강신청_안내.pdf").read_bytes(), max_pages=30)
    assert [p.number for p in pages] == [1, 2, 3]
    assert "수강 정정 기간" in pages[2].text


def test_chunks_never_cross_pages():
    pages = extract_pages((SAMPLE_DIR / "2027-1학기_수강신청_안내.pdf").read_bytes(), max_pages=30)
    chunks = chunk_pages(pages, max_chars=120)
    assert len(chunks) > len(pages)  # 작은 크기로 나누면 한 쪽이 여러 조각이 된다
    for chunk in chunks:
        assert all(line in pages[chunk.page - 1].text for line in chunk.text.split("\n"))


@pytest.mark.parametrize("data, message", [
    (b"not a pdf", "PDF 파일만"),
    (b"%PDF-1.4 broken", "읽을 수 없습니다"),
])
def test_extract_rejects_bad_files(data, message):
    with pytest.raises(PdfError, match=message):
        extract_pages(data, max_pages=30)


def test_extract_rejects_too_many_pages():
    with pytest.raises(PdfError, match="1쪽 이하"):
        extract_pages((SAMPLE_DIR / "2027-1학기_수강신청_안내.pdf").read_bytes(), max_pages=1)


def test_sentence_split_keeps_dates_intact():
    text = "수강 정정 기간은 2027. 3. 4.(목)부터 2027. 3. 8.(월)까지입니다. 문의는 학사지원팀입니다."
    assert split_sentences(text) == [
        "수강 정정 기간은 2027. 3. 4.(목)부터 2027. 3. 8.(월)까지입니다.",
        "문의는 학사지원팀입니다.",
    ]


def test_normalize_joins_wrapped_lines_but_keeps_headings():
    raw = "1. 일반휴학\n일반휴학은 학기 개시일 전까지 학교 포털에서 신청하고 학과장 승인을\n받아야 합니다."
    assert normalize(raw) == "1. 일반휴학\n일반휴학은 학기 개시일 전까지 학교 포털에서 신청하고 학과장 승인을 받아야 합니다."


@pytest.mark.parametrize("word, expected", [("휴학하려면", "휴학"), ("서류는", "서류"), ("언제까지야", "언제"), ("PDF", "PDF")])
def test_strip_suffix(word, expected):
    assert strip_suffix(word) == expected


def test_tokenize_drops_question_words():
    assert "언제" not in tokenize("수강 정정 기간 언제야?", drop_stopwords=True)
    assert "정정" in tokenize("수강 정정 기간 언제야?", drop_stopwords=True)


def _index() -> BM25Index:
    index = BM25Index()
    index.rebuild([
        IndexedChunk(1, "d1", "a.pdf", 1, "수강신청 기간은 2월 15일부터입니다."),
        IndexedChunk(2, "d1", "a.pdf", 2, "수강 정정 기간은 3월 4일부터 3월 8일까지입니다."),
        IndexedChunk(3, "d2", "b.pdf", 1, "성적우수장학금은 평점평균 3.0 이상에게 지급합니다."),
    ])
    return index


def test_search_ranks_relevant_chunk_first():
    hits = _index().search("수강 정정 언제야", {"d1", "d2"}, top_k=2)
    assert hits[0].chunk.page == 2 and hits[0].coverage == pytest.approx(1.0)


def test_search_respects_allowed_documents():
    hits = _index().search("장학금 평점", {"d1"}, top_k=3)
    assert all(h.chunk.document_id == "d1" for h in hits)


def test_search_returns_nothing_for_unrelated_question():
    assert _index().search("기숙사 통금", {"d1", "d2"}) == []


def test_extractive_generator_quotes_source_sentence():
    hits = _index().search("수강 정정 기간", {"d1", "d2"}, top_k=2)
    out = ExtractiveGenerator().generate("수강 정정 기간", hits)
    assert out.found and "3월 4일부터 3월 8일까지" in out.text and out.cited == [1]


def test_verifier_flags_changed_numbers():
    source = ["수강 정정 기간은 3월 4일부터 3월 8일까지입니다."]
    assert verify("수강 정정 기간은 3월 4일부터 3월 8일까지입니다.", source).passed
    result = verify("수강 정정 기간은 3월 5일부터 3월 9일까지입니다.", source)
    assert not result.passed and result.unsupported


def test_parse_model_answer():
    assert parse_model_answer("NOT_FOUND", 2).found is False
    out = parse_model_answer("정정 기간은 3월 4일부터입니다. [2] [9]", 2)
    assert out.found and out.cited == [2] and "[" not in out.text


def _anthropic(handler) -> AnthropicGenerator:
    client = httpx.Client(transport=httpx.MockTransport(handler))
    return AnthropicGenerator("test-key", "test-model", "system", client=client)


def test_anthropic_generator_sends_context_and_parses_reply():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["headers"] = request.headers
        seen["body"] = request.read().decode()
        return httpx.Response(200, json={"content": [{"type": "text", "text": "3월 4일부터입니다. [1]"}]})

    hits = _index().search("수강 정정", {"d1"}, top_k=1)
    out = _anthropic(handler).generate("수강 정정 언제야", hits)
    assert out.found and out.cited == [1]
    assert seen["headers"]["x-api-key"] == "test-key"
    assert "[참고 자료]" in seen["body"] and "a.pdf" in seen["body"]


def test_anthropic_generator_raises_on_http_error():
    gen = _anthropic(lambda request: httpx.Response(529, json={"error": "overloaded"}))
    with pytest.raises(GenerationError, match="529"):
        gen.generate("질문", _index().search("수강", {"d1"}))


# ---------- 학교별 자료 (data/schools) ----------
def test_school_of_reads_filename_prefix():
    from app.service import school_of

    assert school_of("대구가톨릭대_휴학복학_안내.pdf") == "대구가톨릭대"
    assert school_of("휴학안내.pdf") == ""


def test_school_filter_keeps_answers_inside_selected_school(settings, tmp_path):
    from dataclasses import replace

    from conftest import ROOT
    from app.llm import build_generator
    from app.retriever import BM25Index
    from app.service import QAService
    from app.store import Store

    real = replace(settings, school_data_dir=ROOT / "data" / "schools", db_path=tmp_path / "real.db")
    svc = QAService(real, Store(real.db_path), BM25Index(), build_generator(real))
    svc.ingest_school_dir(real.school_data_dir)
    assert "대구가톨릭대" in svc.schools()

    result = svc.ask("u", "2학기 기말고사 언제야?", "school", "경북대")
    assert result["found"]
    assert all(src["file"].startswith("경북대_") for src in result["sources"])


def test_school_source_files_are_well_formed():
    import importlib.util
    import sys

    from conftest import ROOT

    spec = importlib.util.spec_from_file_location("make_school_pdfs", ROOT / "tools" / "make_school_pdfs.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclass가 모듈을 찾을 수 있게 등록
    spec.loader.exec_module(module)
    docs = [module.parse(p) for p in sorted(module.SRC_DIR.glob("*.txt"))]
    assert docs, "원문 파일이 없습니다"
    for doc in docs:
        # 출처는 공식 URL 또는 학교·기관 배포 문서명(PDF/HWP) 중 하나가 있어야 한다.
        source = doc.meta["출처"]
        assert "http" in source or "PDF" in source or "HWP" in source or "공지" in source, f"{doc.name}: 출처 필요"


def test_synonyms_link_school_specific_terms():
    from app.text import tokenize

    # 학교마다 다르게 부르는 말(입영휴학, 제대)도 표준어 토큰(군휴학, 전역)을 함께 만든다.
    assert "군휴학" in tokenize("입영휴학은 3년 이내이다")
    assert "전역" in tokenize("제대하고 언제 복학해?", drop_stopwords=True)
    assert "군휴학" not in tokenize("일반휴학 기간")


def test_synonyms_link_career_and_bus_terms():
    """학생 표현(취업, 셔틀)과 자료 표현(진로, 통학버스)이 같은 검색어로 이어진다 (2026-12-21 자료 추가)."""
    from app.text import tokenize
    assert "진로" in tokenize("공대 나오면 어디로 취업해?")
    assert "통학버스" in tokenize("셔틀 몇 시에 있어?")


def test_synonyms_link_campus_life_terms():
    """기숙사·교환학생·분납·계절수업 등 학생 표현이 학교 자료의 말로 이어진다 (2026-12-21 생활 자료 추가)."""
    from app.text import tokenize
    assert "기숙사" in tokenize("생활관 신청 언제야?")
    assert "해외연수" in tokenize("교환학생 가려면?")
    assert "분할납부" in tokenize("등록금 분납 돼?")
    assert "계절학기" in tokenize("계절수업 수강료 얼마?")
    assert "심리상담" in tokenize("상담센터 어떻게 가?")
