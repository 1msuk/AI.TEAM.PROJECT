"""외부 API 수집(한국장학재단 학자금 지원정보) 연결 (2026-12-29).

수집 자체(Edge Function)는 supabase/functions/collect-scholarships/lib_test.ts(Deno)에서 시험한다.
여기서는 서버가 수집 결과를 읽어 쓰는 부분을 본다.
  1. 모집 중인 장학금을 묻는 질문에만 수집한 장학금을 근거로 덧붙인다
  2. 관리자 대시보드 API: 로그인 필요, SQLite에서는 '사용 안 함', PostgreSQL에서는 수집 현황 집계
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from app import scholarships as sch
from app.service import QAService
from app.store import open_store
from app.retriever import BM25Index

from conftest import SAMPLE_DIR, TEST_DATABASE_URL, USER_A
from test_general_chat import FakeLLM

TODAY = datetime.now(timezone(timedelta(hours=9))).date()   # 서비스와 같은 한국 날짜
MIGRATION = Path(__file__).resolve().parents[1] / "database" / "migrations" / "20261229_scholarship_collector.sql"


def row(i, name, provider="대구광역시", end=TODAY + timedelta(days=10), start=TODAY - timedelta(days=5), **kw):
    return {"id": i, "provider": provider, "name": name, "provider_type": kw.get("provider_type", "지자체"),
            "univ_type": "4년제", "grade_type": None, "major_type": kw.get("major_type"),
            "grade_criteria": None, "income_criteria": None, "support_detail": kw.get("support", "등록금 200만원"),
            "special_qualification": kw.get("special"), "residency": kw.get("residency"),
            "selection_count": "50명", "restriction": None, "documents": "재학증명서",
            "homepage": kw.get("homepage", "https://www.daegu.go.kr/"),
            "apply_start": start, "apply_end": end, "source_file": "20261110"}


ROWS = [
    row(1, "대구 청년 희망 장학금", residency="대구광역시 1년 이상 거주"),
    row(2, "서울 미래 인재 장학금", provider="서울특별시", residency="서울시 거주"),
    row(3, "마감된 장학금", end=TODAY - timedelta(days=1)),
    row(4, "이공계 우수 장학금", provider="OO재단", provider_type="민간장학재단", major_type="이공계", end=TODAY + timedelta(days=3)),
    row(5, "다자녀 가정 장학금", provider="경상북도", residency="경상북도 거주", special="다자녀 가구"),
]


# ---------- 1. 질문 판별과 순위 ----------

@pytest.mark.parametrize("q", ["지금 신청할 수 있는 장학금 있어?", "외부 장학금 추천해줘", "대구 지역 장학금 뭐 있어?",
                               "이공계 장학금 모집하는 거 알려줘", "재단 장학금 찾아줘", "대외 장학금",
                               "민간 장학금", "학교 밖 장학금", "교외장학금"])
def test_detects_open_scholarship_question(q):
    assert sch.asks_open_scholarship(q)


@pytest.mark.parametrize("q", ["계명대 성적장학금 기준이 뭐야?", "장학금 중복 수혜 돼?", "휴학 신청 기간", "국가장학금 소득분위 기준"])
def test_school_scholarship_question_is_not_external(q):
    assert not sch.asks_open_scholarship(q)


def test_rank_drops_closed_and_prefers_local():
    names = [r["name"] for r in sch.rank(ROWS, "지금 신청할 수 있는 장학금 있어?", TODAY, limit=5)]
    assert "마감된 장학금" not in names
    assert names.index("대구 청년 희망 장학금") < names.index("서울 미래 인재 장학금")   # 대구·경북 먼저


def test_gyeongbuk_city_counts_as_local():
    rows = [row(10, "서울 장학금", provider="서울시", residency="서울시 거주"),
            row(11, "SOS 장학금", provider="영천시장학회", residency="1년 이상 영천시에 주소")]
    assert sch.rank(rows, "지역 장학금 추천해줘", TODAY)[0]["name"] == "SOS 장학금"


def test_rank_filters_by_condition_words():
    assert [r["name"] for r in sch.rank(ROWS, "이공계 장학금 모집하는 거 알려줘", TODAY)] == ["이공계 우수 장학금"]
    assert [r["name"] for r in sch.rank(ROWS, "다자녀 장학금 있어?", TODAY)] == ["다자녀 가정 장학금"]


def test_to_hit_text_and_source_url():
    hit = sch.to_hit(ROWS[0])
    assert hit.chunk.document_id == sch.EXTERNAL_DOC_ID and hit.chunk.chunk_id == -1
    assert f"모집기간: {TODAY - timedelta(days=5)} ~ {TODAY + timedelta(days=10)}" in hit.chunk.text and "홈페이지: https://www.daegu.go.kr/" in hit.chunk.text
    src = QAService._source(hit, "대구 청년 희망 장학금")
    assert src["url"] == "https://www.daegu.go.kr/"
    no_home = QAService._source(sch.to_hit({**ROWS[0], "homepage": None}), "")
    assert no_home["url"] == sch.SOURCE_URL


# ---------- 2. 질문 흐름에 붙이기 ----------

class SpyLLM(FakeLLM):
    def generate(self, question, hits):
        self.hits, self.asked = hits, question
        return super().generate(question, hits)


def _service(settings, llm, rows=ROWS):
    store = open_store(settings)
    store.open_scholarships = lambda today: rows   # 수집 표 대신
    svc = QAService(settings, store, BM25Index(), llm)
    svc.ingest_school_dir(SAMPLE_DIR)
    return svc


def test_open_scholarship_question_gets_external_sources(settings):
    llm = SpyLLM("모집 중인 장학금 안내입니다. [1]")
    svc = _service(settings, llm)
    svc.ask(USER_A, "지금 신청할 수 있는 대구 장학금 있어?", "all")
    ext = [h for h in llm.hits if h.chunk.document_id == sch.EXTERNAL_DOC_ID]
    assert ext and "[외부 장학금]" in ext[0].chunk.text and "한국장학재단이 공개한" in llm.asked
    # 대시보드에서 외부 공개 자료 답변은 가리지 않는다
    assert svc.recent_logs(1)[0]["question"] == "지금 신청할 수 있는 대구 장학금 있어?"


def test_school_question_has_no_external_sources(settings):
    llm = SpyLLM("x")
    _service(settings, llm).ask(USER_A, "교내 장학금 중복 수혜 돼?", "all")
    assert all(h.chunk.document_id != sch.EXTERNAL_DOC_ID for h in llm.hits)


def test_school_scope_and_store_errors_skip_external(settings):
    llm = SpyLLM("x")
    svc = _service(settings, llm)
    svc.ask(USER_A, "지금 신청할 수 있는 장학금 있어?", "school")
    assert all(h.chunk.document_id != sch.EXTERNAL_DOC_ID for h in (llm.hits or []))

    def boom(today):
        raise RuntimeError("db down")
    svc.store.open_scholarships = boom
    svc._sch_cache = None
    assert svc.ask(USER_A, "외부 장학금 추천해줘", "all")["mode"] != "error"


# ---------- 3. 관리자 API ----------

def test_collector_api_requires_admin(client):
    assert client.get("/api/admin/collector").status_code == 401
    assert client.post("/api/admin/collector/run").status_code == 401


def test_collector_api_on_sqlite(staff, settings):
    if settings.db_backend != "sqlite":
        pytest.skip("SQLite 전용")
    assert staff.get("/api/admin/collector").json()["enabled"] is False
    assert staff.post("/api/admin/collector/run").status_code == 409


@pytest.fixture
def pg_with_collector():
    if not TEST_DATABASE_URL:
        pytest.skip("TEST_DATABASE_URL 없음")
    import psycopg

    from app.config import Settings
    from app.pg_store import PgStore

    sql = MIGRATION.read_text(encoding="utf-8")
    tables = sql[sql.index("create table if not exists public.scholarships"):sql.index("-- 3) RLS")]
    with psycopg.connect(TEST_DATABASE_URL, autocommit=True) as conn:
        conn.execute("drop table if exists public.scholarships, public.collect_runs")
        conn.execute(tables)
    from conftest import reset_postgres
    reset_postgres(TEST_DATABASE_URL)
    store = PgStore(TEST_DATABASE_URL)
    yield store, psycopg.connect(TEST_DATABASE_URL, autocommit=True)
    store.close()
    with psycopg.connect(TEST_DATABASE_URL, autocommit=True) as conn:
        conn.execute("drop table if exists public.scholarships, public.collect_runs")


def test_pg_collector_status_and_open_scholarships(pg_with_collector):
    store, conn = pg_with_collector
    now = datetime.now(timezone.utc)
    for i, (status, up, err) in enumerate([("failed", 0, "HTTP 500"), ("success", 1900, None), ("partial", 1890, "검증 실패 2줄")]):
        conn.execute("insert into collect_runs (trigger, status, started_at, finished_at, upserted, fetched, error)"
                     " values ('cron', %s, %s, %s, %s, %s, %s)",
                     (status, now - timedelta(hours=3 - i), now - timedelta(hours=3 - i), up, up, err))
    today = datetime.now(timezone.utc).date()
    for key, name, end in [("k1", "모집 중", today + timedelta(days=5)), ("k2", "마감", today - timedelta(days=1)),
                           ("k3", "상시", None)]:
        conn.execute("insert into scholarships (source_key, provider, name, provider_type, apply_end, source_file, raw)"
                     " values (%s, '대구시', %s, '지자체', %s, '20261110', '{}')", (key, name, end))
    s = store.collector_status()
    assert s["enabled"] and s["runs"][0]["status"] == "partial" and s["runs_24h"] == 3
    assert s["success_rate_24h"] == pytest.approx(2 / 3) and s["last_success_count"] == 1890
    assert (s["scholarships_total"], s["scholarships_open"]) == (3, 2)
    assert s["closing_soon"][0]["name"] == "모집 중" and s["open_by_type"] == [{"type": "지자체", "count": 2}]
    assert sorted(r["name"] for r in store.open_scholarships(today)) == ["모집 중", "상시"]
    # upsert: 같은 고유 키는 한 줄로 남는다
    conn.execute("insert into scholarships (source_key, provider, name, source_file, raw) values ('k1','대구시','새 이름','20261210','{}')"
                 " on conflict (source_key) do update set name = excluded.name")
    assert conn.execute("select count(*), max(name) filter (where source_key='k1') from scholarships").fetchone() == (3, "새 이름")


def test_pg_collector_status_without_tables():
    if not TEST_DATABASE_URL:
        pytest.skip("TEST_DATABASE_URL 없음")
    import psycopg

    from app.pg_store import PgStore
    from conftest import reset_postgres

    with psycopg.connect(TEST_DATABASE_URL, autocommit=True) as conn:
        conn.execute("drop table if exists public.scholarships, public.collect_runs")
    reset_postgres(TEST_DATABASE_URL)
    store = PgStore(TEST_DATABASE_URL)
    try:
        assert store.collector_status() == {"enabled": False}
        assert store.open_scholarships(date.today()) == []
    finally:
        store.close()


def test_api_response_keeps_external_source_url(client):
    """응답 형식(AskOut/SourceOut)이 url을 지우면 화면이 PDF를 열려다 실패한다 (2026-12-30 실제 발생)."""
    svc = client.app.state.service
    svc.generator = FakeLLM("모집 중인 장학금 안내입니다. " + "".join(f"[{i}]" for i in range(1, 9)))   # 모든 근거 인용
    svc.store.open_scholarships = lambda today: ROWS
    svc._sch_cache = None
    body = client.post("/api/ask", headers={"X-User-Id": USER_A},
                       json={"question": "지금 신청할 수 있는 대구 장학금 있어?"}).json()
    ext = [s for s in body["sources"] if s["document_id"] == sch.EXTERNAL_DOC_ID]
    assert ext and ext[0]["url"].startswith("https://")
    school = [s for s in body["sources"] if s["document_id"] != sch.EXTERNAL_DOC_ID]
    assert all(s.get("url") is None for s in school)   # 학교 PDF는 지금처럼 파일로 연다


# ---------- 이어서 물어보기: 장학금 이름으로 묻는 질문 (2026-12-30 실제 발생) ----------
# AI가 앞 답변을 보고 만든 추천 질문은 "모집 중인 장학금 있어?" 말투가 아니라 이름을 콕 집어 묻는다.
REAL = [
    row(21, "귀농인 대학생 자녀 장학금", provider="경상북도 영주시청", residency="영주시 농촌지역 이주"),
    row(22, "SOS 장학금", provider="영천시장학회", residency="영천시에 주소"),
    row(23, "제대군인대부지원(나라사랑대출)", provider="국가보훈부", provider_type="정부"),
    row(24, "국가근로장학금", provider="(재)한국장학재단", provider_type="한국장학재단"),
]


@pytest.mark.parametrize("q,name", [
    ("귀농인 자녀 장학금 대상은?", "귀농인 대학생 자녀 장학금"),
    ("SOS 장학금 지원금액은?", "SOS 장학금"),
    ("나라사랑대출 한도는 얼마야?", "제대군인대부지원(나라사랑대출)"),
    ("국가근로장학금 신청 기간 알려줘", "국가근로장학금"),
])
def test_named_scholarship_is_found(q, name):
    assert sch.mentioned(REAL, q)[0]["name"] == name


@pytest.mark.parametrize("q", ["계명대 성적장학금 기준이 뭐야?", "휴학 신청 기간", "장학금 중복 수혜 돼?", "졸업 학점 알려줘"])
def test_unrelated_question_names_nothing(q):
    assert sch.mentioned(REAL, q) == []


def test_follow_up_button_question_gets_external_source(settings):
    llm = SpyLLM("귀농인 대학생 자녀 장학금 안내입니다. [1]")
    svc = _service(settings, llm, rows=REAL)
    svc.ask(USER_A, "귀농인 자녀 장학금 대상은?", "all", school="대구가톨릭대")
    ext = [h for h in llm.hits if h.chunk.document_id == sch.EXTERNAL_DOC_ID]
    assert [h.chunk.text.splitlines()[0] for h in ext] == ["[외부 장학금] 경상북도 영주시청 · 귀농인 대학생 자녀 장학금"]


# ---------- 2026-12-30 로그: '재단 장학금', '다른건' ----------
OPEN11 = [
    row(31, "교통사고 생계지원금", provider="화물복지재단", provider_type="기타", end=TODAY + timedelta(days=2)),
    row(32, "대학생 재능봉사 캠프", provider="(재)한국장학재단", provider_type="한국장학재단", end=TODAY + timedelta(days=2)),
    row(33, "귀농인 대학생 자녀 장학금", provider="경상북도 영주시청", residency="영주시 농촌지역"),
    row(34, "SOS 장학금", provider="영천시장학회", residency="영천시에 주소"),
    row(35, "장학생", provider="박신양FUN장학회", provider_type="기타", residency="해당없음"),
    row(36, "국가근로장학금", provider="(재)한국장학재단", provider_type="한국장학재단", end=TODAY + timedelta(days=60)),
    {**row(37, "제대군인대부지원(나라사랑대출)", provider="국가보훈부", provider_type="정부"), "product_type": "학자금"},
]
for r in OPEN11:
    r.setdefault("product_type", "장학금")


def test_foundation_word_is_not_a_name_filter():
    """'재단에서 주는 장학금'은 '이름에 재단이 든 것'이 아니라 교외 장학금을 뜻한다. '대학장학금말고'도 조건이 아니다."""
    names = [r["name"] for r in sch.rank(OPEN11, "대학장학금말고 재단에서 주는 장학금 정보", TODAY)]
    assert names[:2] == ["귀농인 대학생 자녀 장학금", "SOS 장학금"]   # 대구·경북 먼저
    assert "제대군인대부지원(나라사랑대출)" not in names                   # 대출은 장학금을 물을 때 뒤로


def test_loan_question_prefers_loans():
    assert sch.rank(OPEN11, "학자금 대출 지원 뭐 있어?", TODAY)[0]["name"] == "제대군인대부지원(나라사랑대출)"


@pytest.mark.parametrize("q", ["다른건", "다른 건?", "더 알려줘", "나머지는?"])
def test_more_questions_are_follow_ups(q):
    from app.service import is_follow_up
    assert is_follow_up(q) and sch.asks_more(q)


def test_other_ones_skip_scholarships_already_shown(settings):
    """'다른건' → 앞 답변에 나온 장학금은 빼고 다음 장학금을 보여 준다 (AI 없이 앞 질문과 합쳐 검색하는 경우도)."""
    llm = SpyLLM("다른 장학금 안내입니다. [1]")
    svc = _service(settings, llm, rows=OPEN11)
    prev = ("경상북도 영주시청 귀농인 대학생 자녀 장학금 … 영천시장학회 SOS 장학금 … 박신양FUN장학회 장학생 …")
    r = svc.ask(USER_A, "다른건", "all", school="대구가톨릭대",
                history=[{"q": "장학재단에서 주는 장학금", "a": prev}])
    assert r["mode"] == "grounded" and len(r["sources"]) == 3
    assert not any(n in r["answer"] for n in ("귀농인", "SOS", "박신양"))


@pytest.mark.parametrize("q", ["대외 장학금", "민간 장학금", "학교 밖 장학금"])
def test_outside_school_words_are_not_filters(q):
    """'대외·민간·학교 밖'은 조건이 아니라 교외 장학금이라는 뜻 → 모집 중 장학금이 나와야 한다 (12-30 '대외 장학금' 찾지 못함)."""
    assert sch._words(q) == [] and sch.rank(OPEN11, q, TODAY)


# ---------- 표현 목록 (12-30 정리): 새 표현을 scholarships.py에 넣으면 여기에도 넣는다 ----------
OUTSIDE_SCHOLARSHIP_QUESTIONS = [
    "대외 장학금", "대외장학금 알려줘", "교외장학금", "민간 장학금", "학교 밖 장학금", "장학회 장학금 뭐 있어",
    "재단 장학금 찾아줘", "기업 장학금 있어?", "고향 시청 장학금", "지역인재 장학금", "대구시 장학금 추천",
    "경북 장학금 모집 중인 거", "정부 장학금 종류", "등록금 지원 받을 수 있는 곳", "생활비 지원 뭐 있어?",
    "학자금 대출 어디서 받아?", "이번 달 마감하는 장학금", "지금 신청 가능한 장학금", "새로 올라온 장학금 있어?",
    "방학 중 장학금 공고", "장학금 추천해줘", "나 받을 수 있는 장학금 있을까", "동문회 장학금", "도청 장학금 공모",
    "대학장학금말고 재단에서 주는 장학금 정보", "장학재단에서 주는 장학금",
]
SCHOOL_SCHOLARSHIP_QUESTIONS = [
    "교내 장학금 종류는?", "성적장학금 기준이 뭐야?", "장학금 중복 수혜 돼?", "계명대 성적장학금 기준", "휴학 신청 기간",
    "등록금 납부 기간 언제야?", "장학금 신청 서류 뭐야", "학과 장학금 기준", "국가장학금 소득분위 기준",
    "수강신청 기간 알려줘", "등록금 얼마야?", "어떤 서류가 장학금 신청에 필요해?", "장학금 받으면 휴학 가능해?",
    "교내 근로장학생 모집 언제야?",
]


@pytest.mark.parametrize("q", OUTSIDE_SCHOLARSHIP_QUESTIONS)
def test_outside_scholarship_expressions(q):
    assert sch.asks_open_scholarship(q)
    assert sch.rank(OPEN11, q, TODAY), "조건 낱말 때문에 하나도 못 고르면 안 된다"


@pytest.mark.parametrize("q", SCHOOL_SCHOLARSHIP_QUESTIONS)
def test_school_scholarship_expressions_stay_with_school_pdf(q):
    assert not sch.asks_open_scholarship(q)


# ---------- 12-30 17:13 '다른거' → 찾지 못함: AI가 풀어 쓴 문장에 결과가 갈리던 문제 ----------
class RewriteLLM(SpyLLM):
    """질문을 풀어 쓰면서 이미 본 장학금 이름을 넣는 AI (실제로 '찾지 못함'이 재현된 경우)."""
    calls_made = 0

    def rewrite_query(self, question, history):
        self.calls_made += 1
        return "귀농인 대학생 자녀 장학금, SOS 장학금 외에 신청 가능한 다른 장학금"

    def generate(self, question, hits):
        self.calls_made += 1
        return super().generate(question, hits)


@pytest.mark.parametrize("q,only", [
    ("다른거", True), ("다른건", True), ("다른 장학금 더 있어?", True), ("나머지는?", True), ("더 알려줘", True),
    ("다른 학과로 전과하려면?", False), ("다른 학교는?", False), ("다른 이공계 장학금은?", False), ("더 최신 파일 있어?", False)])
def test_wants_only_more(q, only):
    assert sch.wants_only_more(q) is only


def _ask_and_remember(svc, history, q):
    r = svc.ask(USER_A, q, "all", school="대구가톨릭대", history=history[-6:])
    history.append({"q": q, "a": r["answer"][:800]})
    return r


def test_repeated_more_walks_through_all_without_ai(settings):
    """'다른거'를 계속 눌러도 같은 장학금이 다시 나오지 않고, 다 보여 주면 끝났다고 말한다."""
    llm = RewriteLLM("NOT_FOUND")
    svc = _service(settings, llm, rows=OPEN11)
    first = "영주시청 귀농인 대학생 자녀 장학금 … 영천시장학회 SOS 장학금 … 박신양FUN장학회 장학생 …"
    history = [{"q": "지금 신청할 수 있는 장학금 있어?", "a": first}]
    seen = []
    r = _ask_and_remember(svc, history, "다른거")
    while r["sources"]:
        assert r["mode"] == "grounded" and all(s["url"] for s in r["sources"])
        seen += [row_["name"] for row_ in OPEN11 if sch.shown_in(row_, r["answer"])]
        r = _ask_and_remember(svc, history, "다른거")
    assert len(seen) == len(set(seen)) == len(OPEN11) - 3
    assert "전부" in r["answer"] and llm.calls_made == 0


def test_more_after_other_topic_keeps_normal_flow(settings):
    llm = SpyLLM("x")
    svc = _service(settings, llm, rows=OPEN11)
    svc.ask(USER_A, "다른거", "all", history=[{"q": "지금 신청할 수 있는 장학금 있어?", "a": "영천시장학회 SOS 장학금"},
                                            {"q": "휴학 신청 기간", "a": "휴학은 학기 개시일 전까지 신청합니다."}])
    assert "휴학 신청 기간" in llm.asked   # 마지막 주제는 휴학이므로 장학금을 꺼내지 않는다


def test_common_name_needs_provider_to_count_as_shown():
    fun = next(r for r in OPEN11 if r["name"] == "장학생")
    assert not sch.shown_in(fun, "교내 근로장학생은 학기마다 선발합니다.")
    assert sch.shown_in(fun, "박신양FUN장학회 장학생")
