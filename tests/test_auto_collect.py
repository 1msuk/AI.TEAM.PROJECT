"""학사정보 자동 수집기 테스트 (네트워크 없이 MockTransport 사용).

틀린 날짜가 답변에 바로 나가지 않는 것이 가장 중요하므로, '걸러야 할 때 거르는가'를 주로 본다.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from datetime import date

import httpx
import pytest

from conftest import ROOT

spec = importlib.util.spec_from_file_location("auto_collect", ROOT / "tools" / "auto_collect.py")
ac = importlib.util.module_from_spec(spec)
sys.modules["auto_collect"] = ac
spec.loader.exec_module(ac)

TODAY = date(2026, 12, 29)
ROWS = [("03-03 (화)", "제1학기 개강"), ("03-05 (목) ~ 03-09 (월)", "제1학기 수강변경(정정)기간"), ("03-17 (화) ~ 03-19 (목)", "제1학기 수강포기 신청기간"),
        ("04-13 (월) ~ 04-17 (금)", "부·복수전공 신청 기간"), ("04-21 (화) ~ 04-27 (월)", "제1학기 중간시험 기간"), ("05-18 (월) ~ 05-22 (금)", "여름 계절수업 수강신청"),
        ("06-09 (화) ~ 06-15 (월)", "제1학기 기말시험 기간"), ("09-01 (화)", "제2학기 개강"), ("12-28 (월) ~ 01-15 (금)", "겨울 집중 프로그램"), ("02-22 (월) ~ 02-24 (수)", "재학생 등록기간")]


def page(rows=ROWS) -> str:
    years = "".join(f"<li><a href='?y={y}'>{y}년</a></li>" for y in range(2010, 2028))
    body = "".join(f"<tr><td>{d}</td><td>{t}</td></tr>" for d, t in rows)
    return f"<html><nav><a>9월 1일 메뉴</a></nav><ul>{years}</ul><h3>2026년도 대학 일정</h3><table>{body}</table></html>"


def verified():
    return ac.verified_events("대구대")


# ---------- 학사일정 읽기 ----------
def test_reads_dates_and_picks_year_by_weekday():
    events, problems = ac.parse_schedule(page(), TODAY)
    assert problems == [] and len(events) == 10
    assert events[0] == ac.Event(date(2026, 3, 3), date(2026, 3, 3), "제1학기 개강")
    assert ac.Event(date(2026, 12, 28), date(2027, 1, 15), "겨울 집중 프로그램") in events   # 해를 넘기는 기간
    assert ac.Event(date(2027, 2, 22), date(2027, 2, 24), "재학생 등록기간") in events   # 12월 뒤의 2월은 다음 해


@pytest.mark.parametrize("text, start, end", [
    ("2026. 9. 1.(화) ~ 9. 7.(월) 수강정정", "2026-09-01", "2026-09-07"),
    ("2026.09.01 ~ 2026.09.07 수강정정", "2026-09-01", "2026-09-07"),
    ("9월 1일(화) ~ 7일(월) 수강정정", "2026-09-01", "2026-09-07"),
    ("수강정정 9.1.(화)", "2026-09-01", "2026-09-01"),
])
def test_date_styles(text, start, end):
    events, problems = ac.parse_schedule(f"<p>2026학년도</p><p>{text}</p>", TODAY)
    assert not problems and [(str(e.start), str(e.end), e.label) for e in events] == [(start, end, "수강정정")]


def test_wrong_weekday_impossible_date_and_double_dates_are_reported():
    assert "요일" in ac.parse_schedule(page([*ROWS[:8], ("10-20 (월)", "제2학기 중간시험"), *ROWS[8:]]), TODAY)[1][0]
    assert "없는 날짜" in ac.parse_schedule(page([*ROWS[:8], ("11-31", "이상한 날"), *ROWS[8:]]), TODAY)[1][0]
    assert "여러 개" in ac.parse_schedule(page([*ROWS[:8], ("10-20 (화)", "중간시험, 10-30 보강"), *ROWS[8:]]), TODAY)[1][0]


def test_no_year_evidence_is_not_trusted():
    events, problems = ac.parse_schedule("<p>2026학년도</p><p>9.1 개강</p>", TODAY)
    assert events and "연도를 확인" in problems[0]


def test_yeungnam_embedded_calendar_and_daegu_multi_item_cell():
    html = 'var calData = [{"startDt":"2026-03-03","endDt":"2026-03-03","text":"개강"},{"startDt":"2026-01-05","endDt":"2026-01-07","text":"복학_재입학원서접수"}];'
    assert ac.parse_schedule(f"<script>{html}</script>", TODAY)[0][0].label == "복학 재입학원서접수"
    rows = [*ROWS[:3], ("04-06 (월)", "대학▪ 제1학기 수업일수 1/3선"), ("05-18 (월) ~ 05-22 (금)", "대학▪ 여름 계절수업 수강신청▪ 제2학기 전과 신청기간")]
    events, problems = ac.parse_schedule(page(rows), TODAY)
    assert problems == [] and [e.label for e in events[-3:]] == ["제1학기 수업일수 1/3선", "여름 계절수업 수강신청", "제2학기 전과 신청기간"]


def test_kyungpook_and_keimyung_layouts():
    """2026-12-29 실제 페이지에서 확인한 모양."""
    knu = ["학사일정 2026년도 이전 2026 다음", "2026년02월", "02.10(화)1학기 수강신청 (2.10.~2.12.)", "02.23(월)[대학원] 수료생 등록 신청 : 2.23.~2.25.",
           "03.03(화)개강 (3.3.)", "03.04(수)1학기 수강변경 (3.4.~3.9)", "03.27(금)수업일수 1/4 (3.27.)", "12.31(목)휴학원 접수 (12.31.~1.8.)"]
    events, problems = ac.parse_schedule("".join(f"<p>{t}</p>" for t in knu), TODAY)
    assert problems == [] and [(e.when(), e.label) for e in events] == [
        ("2026-02-10 ~ 2026-02-12", "1학기 수강신청"), ("2026-03-03", "개강"), ("2026-03-04 ~ 2026-03-09", "1학기 수강변경"),
        ("2026-03-27", "수업일수 1/4"), ("2026-12-31 ~ 2027-01-08", "휴학원 접수")]
    kmu = ["2026년 학사일정", "일 | 월 | 화", "1 | 2 | 3", "03-03", "1학기 개강", "03-03~03-05", "수강정정", "06-09", "노동절[5.1.]휴강에 대한 보강일", "10월 10월 학사일정 달력", "12월 12월 학사일정 달력"]
    events, problems = ac.parse_schedule("".join(f"<p>{t}</p>" for t in kmu), TODAY)
    assert problems == [] and [(e.when(), e.label) for e in events] == [
        ("2026-03-03", "1학기 개강"), ("2026-03-03 ~ 2026-03-05", "수강정정"), ("2026-06-09", "노동절[5.1.]휴강에 대한 보강일")]


def test_same_table_twice_does_not_invent_next_year():
    """2026-12-29 실제 사고: 계명대 일정표가 페이지에 두 번 있어 2027~2028년 일정이 만들어졌다."""
    table = [("03-03", "1학기 개강"), ("06-16~06-22", "1학기 정기시험"), ("09-01", "2학기 개강"), ("12-14~12-18", "2학기 정기시험"),
             ("01-01", "신정"), ("02-22~02-25", "1학기 등록금 수납")]
    once = "".join(f"<p>{d}</p><p>{t}</p>" for d, t in table)
    html = f"<p>2026년 학사일정</p>{once}{once}<p>최종수정일 2026-09-01 챗봇 챗봇</p>"
    events, problems = ac.parse_schedule(html, TODAY)
    assert problems == [] and [(str(e.start), e.label) for e in events] == [
        ("2026-03-03", "1학기 개강"), ("2026-06-16", "1학기 정기시험"), ("2026-09-01", "2학기 개강"),
        ("2026-12-14", "2학기 정기시험"), ("2027-01-01", "신정"), ("2027-02-22", "1학기 등록금 수납")]


def test_schedule_longer_than_a_year_is_blocked():
    events, _ = ac.parse_schedule(page(), TODAY)
    late = ac.Event(date(2027, 9, 1), date(2027, 9, 1), "제2학기 개강")
    assert any("1년을 넘게" in w for w in ac.check_schedule([*events, late], [], [], verified(), TODAY))


# ---------- 바로 반영해도 되는지 ----------
def check(rows=ROWS, old=(), truth=None):
    events, problems = ac.parse_schedule(page(rows), TODAY)
    return ac.check_schedule(events, problems, list(old), verified() if truth is None else truth, TODAY)


def test_good_schedule_passes_against_verified_data():
    assert check() == []


def test_shifted_opening_day_is_blocked():
    rows = [("03-04 (수)", "제1학기 개강"), *ROWS[1:]]
    assert any("확인해 둔 자료와 다름" in w and "개강" in w for w in check(rows))


def test_any_date_that_contradicts_verified_data_is_blocked():
    """실제로 확인한 문제: 등록기간이 자료와 다르면 답변 하나에 날짜가 두 개 나온다."""
    rows = [*ROWS[:-1], ("02-22 (월) ~ 02-25 (목)", "재학생 등록기간")]
    assert any("재학생 등록기간" in w and "2027-02-24" in w and "2027-02-25" in w for w in check(rows))


def test_few_events_and_missing_opening_are_blocked():
    assert any("개뿐" in w for w in check(ROWS[:4]))
    assert any("개강 일정이 없음" in w for w in check([r for r in ROWS if "개강" not in r[1]]))


def test_dates_paired_with_wrong_labels_are_blocked():
    """표 구조가 바뀌어 날짜와 이름이 한 칸씩 밀리면 핵심 일정이 자료와 어긋나 걸린다."""
    shifted = [(d, ROWS[(i + 1) % len(ROWS)][1]) for i, (d, _) in enumerate(ROWS)]
    assert any("확인해 둔 자료와 다름" in w for w in check(shifted))


def test_mass_change_from_last_run_is_blocked():
    old = [ac.Event(date(2027, 1, d), date(2027, 1, d), f"일정 {d}") for d in range(4, 14)]
    assert any("한꺼번에" in w for w in check(old=old))


def test_key_date_change_from_last_run_needs_a_person():
    old = [ac.Event(date(2026, 9, 2), date(2026, 9, 2), "제2학기 개강")]
    assert any("핵심 일정이 바뀜" in w for w in check(old=old, truth=[]))


def test_document_round_trip(tmp_path):
    events, _ = ac.parse_schedule(page(), TODAY)
    path = tmp_path / "t.txt"
    path.write_text(ac.schedule_doc("대구대학교", "https://x.ac.kr", events, TODAY), encoding="utf-8")
    assert ac.read_schedule_doc(path) == events
    exams = [ac.Event(date(2026, 4, 21), date(2026, 4, 27), "중간시험"), ac.Event(date(2026, 10, 20), date(2026, 10, 26), "중간시험")]
    text = ac.schedule_doc("영남대학교", "https://x.ac.kr", exams, TODAY)
    assert "2026-04-27이다 (2026학년도 1학기)." in text and "2026-10-26이다 (2026학년도 2학기)." in text
    path.write_text(text, encoding="utf-8")
    assert ac.read_schedule_doc(path) == exams


# ---------- 수집 예절 ----------
def test_robots_wildcard_and_longest_match():
    rules = ac.Robots("User-agent: *\nDisallow: /article/*\nDisallow: /data/\nAllow: /data/open\n\nUser-agent: GPTBot\nDisallow: /")
    assert not rules.allowed("https://x.ac.kr/article/DG159/list?pageIndex=1")
    assert not rules.allowed("https://x.ac.kr/data/a") and rules.allowed("https://x.ac.kr/data/open/a")
    assert rules.allowed("https://x.ac.kr/schedule/detail?schedule_info_seq=1")
    assert not ac.Robots("User-agent: *\nDisallow: /*.pdf$").allowed("https://x.ac.kr/a.pdf")
    assert not ac.Robots("User-agent: HaksatokBot\nDisallow: /\n\nUser-agent: *\nAllow: /").allowed("https://x.ac.kr/")


def fetcher(handler) -> "ac.Fetcher":
    return ac.Fetcher(httpx.Client(transport=httpx.MockTransport(handler)), delay_s=0)


def test_fetch_refuses_blocked_unknown_and_outside_addresses():
    def handler(request):
        if request.url.path == "/robots.txt":
            return httpx.Response(503) if request.url.host == "down.x.ac.kr" else httpx.Response(200, text="User-agent: *\nDisallow: /private")
        if request.url.path == "/out":
            return httpx.Response(302, headers={"location": "https://evil.example.com/"})
        return httpx.Response(200, text="ok")
    f = fetcher(handler)
    assert f.get("https://www.x.ac.kr/a").text == "ok"
    for url, why in (("https://www.x.ac.kr/private/1", "막음"), ("https://down.x.ac.kr/a", "robots"), ("https://www.x.ac.kr/out", "밖으로")):
        with pytest.raises(ac.CollectError, match=why):
            f.get(url)


def test_euc_kr_page_is_read():
    resp = httpx.Response(200, content="<meta charset=euc-kr><p>개강</p>".encode("cp949"))
    assert "개강" in ac.decode(resp)


# ---------- 공지 ----------
BOARD = """<table><tr><th>제목</th><th>작성일</th></tr>
<tr><td>공지</td><td><a href="view.do?no=3&page=1">2027학년도 1학기 휴학·복학 신청 안내</a></td><td>2026.12.21</td></tr>
<tr><td>2</td><td><a href="view.do?no=2&page=1">교내장학금 선발자 명단</a></td><td>2026-12-20</td></tr>
<tr><td>1</td><td><a href="view.do?no=1">아주 오래된 학사 안내입니다</a></td><td>2025.01.02</td></tr></table>
<a href="/x">개인정보처리방침 안내</a>"""
VIEW = """<h2>2027학년도 1학기 휴학·복학 신청 안내</h2><p>신청 기간: 2027. 1. 4. ~ 1. 29.</p><p>담당자 010-1234-5678, 학번 20231234</p>
<p>===쪽===</p><p># 가짜 제목</p><p>문의 053-850-1234</p><ul><li>이전글 | 다른 글</li></ul><p>푸터</p>"""


def test_two_digit_year_and_attachment_links():
    html = """<table><tr><td>3159</td><td><a href="p.jsp?pageNo=1&cmd=2&parm_bod_uid=9">졸업예정자 다전공 신청 안내</a></td><td>교무학사팀</td><td>26-12-29</td><td>40</td></tr></table>
    <ul><li><a href="?mode=view&articleNo=5&srYearMonth=2026-12&ref=calendar">16 2027학년도 전부(과) 신청 안내</a> 조회수 26 2026.12.29</li>
    <li><a href="?mode=fileDownload&articleNo=5">2026.12.29 아주 긴 첨부파일 이름입니다.hwp</a></li></ul>"""
    got = ac.parse_board(html, "https://www.x.ac.kr/b.do", TODAY)
    assert {(n.title, n.url) for n in got} == {("졸업예정자 다전공 신청 안내", "https://www.x.ac.kr/p.jsp?cmd=2&parm_bod_uid=9"),
                                              ("2027학년도 전부(과) 신청 안내", "https://www.x.ac.kr/b.do?mode=view&articleNo=5")}


def test_body_skips_window_title_and_menu():
    html = """<title>전과 신청 안내</title><p><a href="/a">장학제도</a></p><h2>전과 신청 안내</h2><p>작성자 학사팀 조회 9</p><p>기간 2026-12-29 ~ 2027-01-07</p><p>안내문.hwp (다운로드 : 9) 첨부파일 다운로드</p>
    <p>신청 기간은 1월 4일부터 1월 8일까지입니다.</p><p>목록</p><p>전과 신청 안내</p>"""
    assert ac.notice_body(html, "전과 신청 안내") == ["신청 기간은 1월 4일부터 1월 8일까지입니다."]


def make_collector(tmp_path, handler=None):
    auto, src = tmp_path / "auto", tmp_path / "src"
    auto.mkdir(), src.mkdir()
    (auto / "sources.json").write_text(json.dumps({"대구대": {
        "name": "대구대학교", "home": "https://www.x.ac.kr/", "schedule": "https://www.x.ac.kr/cal",
        "notices": {"학사공지": "https://www.x.ac.kr/list.do"}, "watch": ["https://www.x.ac.kr/rule"]}}), encoding="utf-8")
    pages = {"/robots.txt": "", "/cal": page(), "/list.do": BOARD, "/view.do": VIEW, "/rule": "<p>휴학은 6학기까지</p>"}
    asked = []

    def default(request):
        asked.append(str(request.url))
        return httpx.Response(200, text=pages[request.url.path])
    return ac.Collector(fetcher(handler or default), auto, src, TODAY), pages, asked


def test_notices_are_new_once_and_personal_lists_are_not_opened(tmp_path):
    c, _, asked = make_collector(tmp_path)
    c.review()
    text = (c.src_dir / "대구대_학사공지_자동수집.txt").read_text(encoding="utf-8")
    assert "신청 기간: 2027. 1. 4. ~ 1. 29." in text and "053-850-1234" in text       # 사무실 번호는 남긴다
    assert "010-1234-5678" not in text and "20231234" not in text                    # 휴대전화·학번은 가린다
    assert "오래된" not in text and "푸터" not in text
    assert text.count("===쪽===") == 2                                               # 본문이 쪽을 나누지 못한다
    assert not any("no=2" in u for u in asked)                                       # 명단 글은 열지 않는다
    again = ac.Collector(c.fetcher, c.auto_dir, c.src_dir, TODAY)
    again.review()
    assert again.changed == []


def test_watch_reports_only_after_a_change(tmp_path):
    c, pages, _ = make_collector(tmp_path)
    c.review()
    assert not any("바뀜" in r for r in c.report)
    pages["/rule"] = "<p>휴학은 4학기까지</p>"
    again = ac.Collector(c.fetcher, c.auto_dir, c.src_dir, TODAY)
    again.review()
    assert any("바뀜" in r and "4학기" in r for r in again.report)


def test_schedule_writes_only_when_checks_pass(tmp_path):
    c, pages, _ = make_collector(tmp_path)
    c.schedule()                                  # 사람이 확인한 자료가 없으므로 첫 반영은 막는다
    assert c.changed == [] and "반영하지 않음" in c.report[0]
    truth = (ROOT / "data" / "schools" / "src" / "대구대_학사일정_2026.txt").read_text(encoding="utf-8")
    (c.src_dir / "대구대_학사일정_2026.txt").write_text(truth, encoding="utf-8")
    c.schedule()
    assert [p.name for p in c.changed] == ["대구대_학사일정_자동수집.txt"]
    later = ac.Collector(c.fetcher, c.auto_dir, c.src_dir, date(2026, 12, 30))
    later.schedule()
    assert later.changed == []                    # 확인일만 다르면 다시 배포하지 않는다


def test_one_school_down_does_not_erase_data(tmp_path):
    c, _, _ = make_collector(tmp_path, lambda r: httpx.Response(500))
    kept = c.src_dir / "대구대_학사일정_자동수집.txt"
    kept.write_text("기존 자료", encoding="utf-8")
    c.schedule(), c.review()
    assert kept.read_text(encoding="utf-8") == "기존 자료" and c.failed == 3


def test_sources_file_is_valid():
    sources = json.loads((ROOT / "data" / "auto" / "sources.json").read_text(encoding="utf-8"))
    assert set(sources) == {"대구가톨릭대", "경북대", "영남대", "계명대", "대구대", "금오공대"}
    for src in sources.values():
        for url in [src["home"], src["schedule"], *src["notices"].values(), *src["watch"]]:
            assert url is None or (url.startswith("https://") and ac._domain(url).endswith(".ac.kr"))
