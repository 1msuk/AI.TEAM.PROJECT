"""장학금 소식 콘텐츠 제작 Agent (12-30): DAY 11 활동지의 목표·도구·실행 시나리오·성공/종료 조건을 확인한다.

시나리오 번호는 docs/content-agent.md의 '테스트 시나리오' 표와 같다.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone

import pytest

from app import content_agent as ca
from app.llm import GenerationError

TODAY = date(2026, 12, 28)
NOW = datetime(2026, 12, 28, 3, 0, tzinfo=timezone.utc)   # 한국 시각 12-28 12:00


def row(key, *, name, provider="재단", residency="", support="학기당 200만원 지원", end=date(2026, 12, 31),
        start=date(2026, 12, 1), homepage="https://example.kr", major=""):
    return {"id": key, "provider": provider, "name": name, "univ_type": "대학생", "grade_type": "",
            "major_type": major, "special_qualification": "", "residency": residency, "support_detail": support,
            "homepage": homepage, "apply_start": start, "apply_end": end, "source_file": "2026-11"}


ROWS = [
    row("a", name="대구 청년 장학", provider="대구광역시", residency="대구광역시 거주", support="학기당 200만원",
        end=date(2026, 12, 31), major="이공계"),
    row("b", name="전국 다자녀 장학", provider="한국장학재단", support="등록금 100만원", end=date(2027, 1, 15), start=None),
    row("c", name="서울 장학", residency="서울특별시", end=date(2027, 1, 5)),           # 다른 지역 → 제외
    row("d", name="홈페이지 없음", homepage="", end=date(2027, 1, 5)),                  # 홈페이지 없음 → 제외
    row("e", name="상시 모집", end=None),                                              # 종료일 없음 → 제외
    row("f", name="경북 인재 장학", provider="경상북도", residency="경상북도", support="생활비 30만원", end=date(2027, 1, 3)),
]


class FakeStore:
    """content_posts는 메모리에, 장학금·수집 현황은 정해 둔 값으로."""

    def __init__(self, rows=ROWS, fail_reads=0, fail_save=False):
        self.rows, self.fail_reads, self.fail_save = rows, fail_reads, fail_save
        self.reads, self.posts = 0, []

    def open_scholarships(self, today):
        self.reads += 1
        if self.reads <= self.fail_reads:
            raise RuntimeError("DB 연결 끊김")
        return list(self.rows)

    def collector_status(self):
        return {"last_success_at": "2026-12-28T00:07:00+00:00"}

    def count_content_runs_since(self, since, trigger=None):
        return sum(1 for p in self.posts if trigger in (None, p["trigger"]))

    def add_content_post(self, **kw):
        if self.fail_save:
            raise RuntimeError("저장 실패")
        self.posts.append(kw)
        return len(self.posts)


class FakeWriter:
    def __init__(self, *outputs):
        self.outputs, self.calls, self.prompts = list(outputs), 0, []

    def write(self, system, user, max_tokens=2048):
        self.calls += 1
        self.prompts.append(user)
        out = self.outputs[min(self.calls - 1, len(self.outputs) - 1)]
        if isinstance(out, Exception):
            raise out
        return out


def draft(n, summaries=None, banner="📢 지금 신청할 수 있는 장학금을 모았어요"):
    return json.dumps({"title": "이번 주 장학금", "intro": "마감이 가까운 장학금이에요.", "banner": banner,
                       "summaries": summaries or [f"요약 {i}" for i in range(1, n + 1)],
                       "cover": "이번 주 장학금", "closing": "꼭 확인하세요"}, ensure_ascii=False)


def run(store, writer, **kw):
    return ca.run(store, writer, admin="tester", today=TODAY, now=NOW, **kw)


def stages(result):
    return [s["label"] for s in result["trace"]]


# ---------- 도구 1: 고르기 ----------
def test_select_items_filters_and_orders():
    items, dropped = ca.select_items(ROWS, TODAY)
    assert [i["name"] for i in items] == ["대구 청년 장학", "경북 인재 장학", "전국 다자녀 장학"]   # 마감 임박 순
    assert dropped == {"종료일 없음": 1, "홈페이지 없음": 1, "다른 지역 대상": 1}


def test_select_items_prefer_condition_first_and_limit():
    many = [row(f"x{i}", name=f"장학 {i}", end=date(2027, 1, 1 + i)) for i in range(8)]
    items, _ = ca.select_items(many, TODAY)
    assert len(items) == ca.MAX_ITEMS == 5
    items, _ = ca.select_items(ROWS, TODAY, prefer=["다자녀"])
    assert items[0]["name"] == "전국 다자녀 장학"


def test_dates_show_year_when_different_from_today():
    """12-30 실제 실행: 시작일이 2025-12-24인 장학금이 '12월 24일(수)'로만 보여 올해로 오해할 수 있었다."""
    it = ca.item_view(row("y", name="SOS", start=date(2025, 12, 24), end=date(2026, 12, 31)), TODAY)
    assert it["start_text"] == "2025년 12월 24일(수)" and it["deadline_text"] == "12월 31일(목)"
    nxt = ca.item_view(row("z", name="내년", start=date(2026, 12, 1), end=date(2027, 1, 15)), TODAY)
    assert nxt["start_text"] == "12월 1일(화)" and nxt["deadline_text"] == "2027년 1월 15일(금)"
    facts = ca.allowed_facts(row("y", name="SOS", start=date(2025, 12, 24)), TODAY)
    assert ca.check_facts("2025년 12월 24일부터 신청", facts) == []   # 연도가 붙어도 사실 대조는 통과


# ---------- 도구 3: 사실 대조 ----------
def test_check_facts_catches_invented_values():
    facts = ca.allowed_facts(ROWS[0], TODAY)
    assert ca.check_facts("대구 거주 이공계, 학기당 200만원 · 12월 31일 마감 · D-3", facts) == []
    problems = ca.check_facts("학기당 300만원, 1월 10일 마감, D-9", facts)
    assert problems == ["날짜 1월 10일", "금액·비율 300만원", "D-9"]


# ---------- 실행 시나리오 ----------
def test_s1_success_after_fact_check_retry():
    """문안에 없는 금액 → 검사 실패 → 고칠 점 전달 → 다시 생성 → 통과 → 승인 대기."""
    store = FakeStore()
    bad = draft(3, ["학기당 300만원", "요약", "요약"])
    writer = FakeWriter(bad, draft(3))
    r = run(store, writer)
    assert (r["status"], r["mode"], r["item_count"]) == ("pending", "ai", 3)
    assert writer.calls == 2 and "300만원" in writer.prompts[1]          # 틀린 값을 알려 주고 다시 생성
    assert set(stages(r)) == set(ca.STAGES.values())                     # 활동지 7단계가 모두 기록됨
    assert r["trace"][-1]["title"] == "관리자 승인 대기"
    p = r["payload"]
    assert "대구 청년 장학 (대구광역시)" in p["post"] and "https://example.kr" in p["post"] and "D-3" in p["post"]
    assert p["cards"] == []                                              # 3개 이하 → 카드뉴스 없음
    assert store.posts[0]["status"] == "pending" and store.posts[0]["trace"] == r["trace"]


def test_s2_cards_when_four_or_more():
    rows = [row(f"x{i}", name=f"장학 {i}", end=date(2027, 1, 1 + i)) for i in range(4)]
    r = run(FakeStore(rows), FakeWriter(draft(4)))
    assert len(r["payload"]["cards"]) == 4 + 2                           # 표지 + 장학금 4장 + 마무리


def test_s3_rewrite_limit_drops_wrong_item():
    """AI 최대 3번: 끝까지 틀린 장학금은 빼고 관리자 확인 경고, 개수 문구는 원본 값으로."""
    writer = FakeWriter(draft(3, ["학기당 300만원", "요약 2", "요약 3"]))
    r = run(FakeStore(), writer)
    assert writer.calls == ca.MAX_AI_CALLS == 3
    assert r["item_count"] == 2 and "대구 청년 장학" not in r["payload"]["post"]
    assert any("관리자 확인" in w for w in r["payload"]["warnings"])
    assert r["payload"]["title"] == "이번 주 신청 가능한 장학금 2개"


def test_s4_ai_error_switches_to_template():
    writer = FakeWriter(GenerationError("AI 서버 오류: HTTP 503", "ai_overloaded"))
    r = run(FakeStore(), writer)
    assert writer.calls == 1 and r["mode"] == "template" and r["status"] == "pending"
    assert any(s["title"] == "대체 도구로 전환" for s in r["trace"])
    assert "200만원" in r["payload"]["post"]                              # 원본 값 그대로


def test_s5_no_ai_configured_uses_template():
    r = run(FakeStore(), object())
    assert r["mode"] == "template" and r["payload"]["banner"].startswith("📢 이번 주 신청 가능한 장학금 3개")


def test_s6_bad_format_counts_as_retry():
    writer = FakeWriter("JSON 아님", draft(3))
    r = run(FakeStore(), writer)
    assert writer.calls == 2 and r["mode"] == "ai"


def test_s7_no_open_scholarship_skips_without_ai():
    writer = FakeWriter(draft(1))
    store = FakeStore(rows=[row("e", name="상시", end=None)])
    r = run(store, writer)
    assert r["status"] == "skipped" and writer.calls == 0 and r["item_count"] == 0
    assert "없어" in r["message"] and store.posts[0]["status"] == "skipped"


def test_s8_db_read_retry_then_fail():
    ok = FakeStore(fail_reads=1)
    assert run(ok, object())["status"] == "pending" and ok.reads == 2   # 한 번 다시 시도해서 성공
    bad = FakeStore(fail_reads=5)
    r = run(bad, object())
    assert r["status"] == "failed" and bad.reads == 2 and "불러오지 못해" in r["message"]


def test_s9_daily_limit_for_button_runs_only():
    store = FakeStore()
    for _ in range(ca.DAILY_MANUAL_RUNS):
        run(store, object())
    with pytest.raises(ca.AgentLimitError):
        run(store, object())
    assert run(store, object(), trigger="schedule")["status"] == "pending"   # 예약 실행은 버튼 횟수와 따로


def test_s10_save_failure_still_returns_result():
    r = run(FakeStore(fail_save=True), object())
    assert r["id"] is None and r["payload"]["post"] and "복사" in r["message"]


def test_s11_time_limit_stops_ai(monkeypatch):
    monkeypatch.setattr(ca, "MAX_SECONDS", 0)
    writer = FakeWriter(draft(3))
    r = run(FakeStore(), writer)
    assert writer.calls == 0 and r["mode"] == "template"
    assert any("실행 시간 제한" in s["title"] for s in r["trace"])


def test_s12_stale_data_warning():
    store = FakeStore()
    store.collector_status = lambda: {"last_success_at": "2026-12-25T00:00:00+00:00"}
    r = run(store, object())
    assert any("갱신되지 않았어요" in w for w in r["payload"]["warnings"])


def test_gemini_write_uses_same_call(monkeypatch):
    from app.llm import GeminiGenerator

    g = GeminiGenerator("k", "gemini-3.5-flash-lite", "sys")
    seen = {}
    monkeypatch.setattr(g, "_complete", lambda system, user, max_tokens, level: seen.update(s=system, u=user) or "글")
    assert g.write("규칙", "자료") == "글" and seen == {"s": "규칙", "u": "자료"}


# ---------- 저장소 (SQLite·PostgreSQL 둘 다) ----------
def test_store_content_posts_roundtrip(settings):
    from app.store import open_store

    store = open_store(settings)
    try:
        since = datetime.now(timezone.utc).replace(microsecond=0)
        pid = store.add_content_post(created_by="tester", trigger="manual", status="pending", mode="ai",
                                     item_count=2, payload={"title": "제목", "items": [{"name": "장학"}]},
                                     trace=[{"label": "목표 이해"}])
        assert store.count_content_runs_since(since, "manual") == 1 and store.count_content_runs_since(since, "schedule") == 0
        post = store.get_content_post(pid)
        assert post["payload"]["title"] == "제목" and post["trace"][0]["label"] == "목표 이해" and post["status"] == "pending"
        assert store.decide_content_post(pid, "published", "tester", "공지 배너에 반영")
        assert not store.decide_content_post(pid, "rejected", "tester", None)   # 이미 처리됨
        assert store.list_content_posts()[0]["decided_by"] == "tester"
    finally:
        store.close()


# ---------- API: 권한·승인 (활동지 '권한 / 사람 승인') ----------
def test_api_requires_admin(client):
    assert client.get("/api/admin/content").status_code == 401
    assert client.post("/api/admin/content/run", json={}).status_code == 401
    assert client.post("/api/admin/content/1/approve").status_code == 401


def test_api_run_approve_publishes_banner(staff):
    svc = staff.app.state.service
    svc.store.open_scholarships = lambda today: [row("a", name="대구 청년 장학", provider="대구광역시",
                                                        residency="대구", end=date.today().replace(year=date.today().year + 1))]
    r = staff.post("/api/admin/content/run", json={"prefer": ["이공계"]}).json()
    assert r["status"] == "pending" and r["mode"] == "template" and r["id"]
    assert staff.get("/api/notice").json() == {"enabled": False}          # 승인 전에는 학생에게 안 보임
    listed = staff.get("/api/admin/content").json()
    assert listed["items"][0]["id"] == r["id"] and listed["limits"]["daily_runs"] == 3

    approved = staff.post(f"/api/admin/content/{r['id']}/approve").json()
    assert approved["status"] == "published"
    notice = staff.get("/api/notice").json()
    assert notice["enabled"] and notice["text"] == r["payload"]["banner"]
    again = staff.post(f"/api/admin/content/{r['id']}/approve")
    assert again.status_code == 400                                        # 두 번 게시되지 않음
    assert staff.post("/api/admin/content/999/approve").status_code == 404


def test_api_reject_and_daily_limit(staff):
    svc = staff.app.state.service
    svc.store.open_scholarships = lambda today: [row("a", name="장학", end=date.today().replace(year=date.today().year + 1))]
    first = staff.post("/api/admin/content/run", json={}).json()
    rejected = staff.post(f"/api/admin/content/{first['id']}/reject", json={"note": "문구 수정 필요"}).json()
    assert rejected["status"] == "rejected" and rejected["decision_note"] == "문구 수정 필요"
    assert staff.get("/api/notice").json() == {"enabled": False}
    staff.post("/api/admin/content/run", json={})
    staff.post("/api/admin/content/run", json={})
    over = staff.post("/api/admin/content/run", json={})
    assert over.status_code == 429 and "3번" in over.json()["detail"]


# ---------- 학생 화면: 공지 배너를 누르면 게시글 ----------
def _published_post(pid=7, banner="📢 마감 임박 장학금", status="published"):
    items = [ca.item_view(row("a", name="SOS 장학금", provider="영천시장학회", start=date(2025, 12, 24),
                              end=date(2026, 12, 31)), TODAY),
             ca.item_view(row("b", name="지난 장학", end=date(2026, 12, 1)), date(2026, 11, 1))]
    texts = {"intro": "안녕하세요!", "summaries": ["긴급 지원 100만원", "요약 둘"], "title": "장학금 소식",
             "banner": banner, "cover": "c", "closing": "끝"}
    payload = ca.build_payload(items, texts, TODAY, "ai", [], "")
    return {"id": pid, "status": status, "payload": payload, "decided_at": "2026-12-30T02:12:39+00:00"}


def test_public_view_recomputes_dday_and_parses_summaries():
    v = ca.public_view(_published_post(), today=date(2026, 12, 30))
    assert v["title"] == "장학금 소식" and v["intro"] == "안녕하세요!" and v["note"].startswith("※")
    first, second = v["items"]
    assert first["summary"] == "긴급 지원 100만원" and first["dday"] == 1 and not first["closed"]
    assert first["start_text"] == "2025년 12월 24일(수)"
    assert second["closed"] and second["dday"] < 0                       # 이미 지난 마감은 '마감'으로
    assert "payload" not in v and "trace" not in v                       # 관리자용 기록은 내보내지 않음
    for status in ("pending", "rejected"):
        with pytest.raises(Exception):
            ca.public_view(_published_post(status=status))
    with pytest.raises(Exception):
        ca.public_view(None)


def test_linked_post_id_only_for_matching_published_banner():
    class S:
        def __init__(self, posts): self.posts = posts
        def list_content_posts(self, limit=10): return self.posts
    posts = [_published_post(3, banner="새 배너", status="pending"), _published_post(2, banner="장학금 배너")]
    assert ca.linked_post_id(S(posts), "장학금 배너") == 2
    assert ca.linked_post_id(S(posts), "관리자가 직접 쓴 공지") is None     # 직접 고친 공지는 연결 안 됨
    assert ca.linked_post_id(S(posts), "새 배너") is None                  # 승인 전 것은 연결 안 됨

    class Broken:
        def list_content_posts(self, limit=10): raise RuntimeError("no table")
    assert ca.linked_post_id(Broken(), "장학금 배너") is None


def test_api_notice_links_published_post(staff):
    svc = staff.app.state.service
    svc.store.open_scholarships = lambda today: [row("a", name="대구 청년 장학", provider="대구광역시",
                                                        residency="대구", end=date.today().replace(year=date.today().year + 1))]
    r = staff.post("/api/admin/content/run", json={}).json()
    assert staff.get(f"/api/content/{r['id']}").status_code == 404        # 승인 전에는 누구도 못 봄
    staff.post(f"/api/admin/content/{r['id']}/approve")
    notice = staff.get("/api/notice").json()
    assert notice["post_id"] == r["id"]
    page = staff.get(f"/api/content/{r['id']}").json()
    assert page["items"][0]["name"] == "대구 청년 장학" and page["items"][0]["homepage"].startswith("http")
    # 관리자가 공지를 직접 바꾸면 연결이 풀린다
    staff.put("/api/admin/notice", json={"text": "서버 점검 안내", "level": "info", "enabled": True})
    assert "post_id" not in staff.get("/api/notice").json()


# ---------- 매일 자동 실행 (자동 게시) ----------
CRON = "test-cron-token"


@pytest.fixture
def cron(settings):
    """자동 실행 키가 설정된 앱. 수집 현황은 '방금 성공'으로 둔다 (오래된 데이터 경고가 없게)."""
    from dataclasses import replace

    from fastapi.testclient import TestClient

    from app.main import create_app

    with TestClient(create_app(replace(settings, content_cron_token=CRON))) as c:
        svc = c.app.state.service
        svc.store.collector_status = lambda: {"last_success_at": datetime.now(timezone.utc).isoformat()}
        nxt = date.today().replace(year=date.today().year + 1)
        svc.store.open_scholarships = lambda today: [row("a", name="대구 청년 장학", provider="대구광역시",
                                                            residency="대구", end=nxt)]
        yield c


def test_cron_endpoint_needs_token(client, cron):
    assert client.post("/api/cron/content-agent").status_code == 404           # 키 설정 없으면 주소 없음
    assert cron.post("/api/cron/content-agent").status_code == 401
    assert cron.post("/api/cron/content-agent", headers={"X-Cron-Token": "wrong"}).status_code == 401


def test_cron_publishes_once_a_day(cron):
    r = cron.post("/api/cron/content-agent", headers={"X-Cron-Token": CRON}).json()
    assert r["action"] == "published" and r["status"] == "published" and r["warnings"] == []
    notice = cron.get("/api/notice").json()
    assert notice["enabled"] and notice["text"] == r["banner"] and notice["post_id"] == r["id"]
    post = cron.app.state.service.store.get_content_post(r["id"])
    assert post["trigger"] == "schedule" and post["decided_by"] == ca.SCHEDULE_ADMIN
    again = cron.post("/api/cron/content-agent", headers={"X-Cron-Token": CRON}).json()
    assert again["action"] == "already_ran"                                       # 재시도해도 한 번만


def test_cron_keeps_admin_notice(cron):
    svc = cron.app.state.service
    svc.set_notice("서버 점검 안내", "warn", True, "tester")
    r = cron.post("/api/cron/content-agent", headers={"X-Cron-Token": CRON}).json()
    assert r["action"] == "kept_admin_notice" and r["status"] == "pending"
    assert cron.get("/api/notice").json()["text"] == "서버 점검 안내"


def test_cron_does_not_publish_with_warnings(cron):
    svc = cron.app.state.service
    svc.store.collector_status = lambda: {"last_success_at": "2020-01-01T00:00:00+00:00"}   # 오래된 데이터
    r = cron.post("/api/cron/content-agent", headers={"X-Cron-Token": CRON}).json()
    assert r["action"] == "not_published" and r["warnings"]
    assert cron.get("/api/notice").json() == {"enabled": False}


def test_cron_turns_off_expired_agent_banner(cron):
    svc = cron.app.state.service
    day1 = datetime(2027, 3, 2, 0, 0, tzinfo=timezone.utc)                 # 한국 3월 2일 오전 9시
    svc.store.open_scholarships = lambda today: [row("a", name="짧은 장학", start=date(2027, 3, 1),
                                                     end=date(2027, 3, 3))]
    svc.store.collector_status = lambda: {"last_success_at": day1.isoformat()}   # 그날 수집 성공
    first = ca.daily_run(svc, None, now=day1)
    assert first["action"] == "published" and svc.notice()["enabled"]
    # 다음 날: 검사 경고가 생겨 새 글은 게시 못 함 → 기존 배너 장학금이 아직 모집 중이면 유지
    svc.store.collector_status = lambda: {"last_success_at": "2020-01-01T00:00:00+00:00"}
    second = ca.daily_run(svc, None, now=day1 + timedelta(days=1))
    assert second["action"] == "not_published" and svc.notice()["enabled"] and not second.get("banner_off")
    # 그다음 날: 모집 중인 장학금 없음 → Agent 배너를 내린다
    svc.store.open_scholarships = lambda today: []
    third = ca.daily_run(svc, None, now=day1 + timedelta(days=2))
    assert third["status"] == "skipped" and third["banner_off"] and not svc.notice()["enabled"]
