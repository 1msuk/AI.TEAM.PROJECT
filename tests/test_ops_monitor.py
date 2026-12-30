"""운영 모니터링 (backend/ops_monitor): 정상·비정상·판단 불가 상황."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest
from conftest import ADMIN_ID, ADMIN_PW

from ops_monitor.checks import (OK, UNKNOWN, WARN, Thresholds, check_ai_errors, check_collector, check_latency,
                                run_checks)
from ops_monitor.demo import LOGS, add_logs, collector

NOW = datetime(2026, 12, 30, 8, 0, tzinfo=timezone.utc)
TH = Thresholds()
BUSY, KEY, SLOW = "AI 서버 오류: HTTP 429", "AI 서버 오류: HTTP 403", "AI 서버 응답 시간 초과: ReadTimeout"


def ok(n, ms=3000):
    return [(ms, None)] * n


def runs(last_ok_hours, started_hours, error=None):
    ago = lambda h: (NOW - timedelta(hours=h)).isoformat()  # noqa: E731
    return {"enabled": True, "last_success_at": ago(last_ok_hours) if last_ok_hours is not None else None,
            "success_rate_24h": .5, "runs_24h": 24,
            "runs": [{"status": "failed" if error else "success", "started_at": ago(started_hours), "error": error}]}


# ---------- 1. AI 답변 실패율 ----------
def test_error_rate_boundary():
    assert check_ai_errors(ok(19) + [(100, BUSY)], TH)["status"] == OK       # 정확히 5%는 정상
    assert check_ai_errors(ok(18) + [(100, BUSY)], TH)["status"] == WARN     # 5.3%


@pytest.mark.parametrize("error, word", [
    (BUSY, "한도"), ("AI 서버 오류: HTTP 503", "한도"), (KEY, "GEMINI_API_KEY"), (SLOW, "THINKING_LEVEL"),
    ("AI 서버 연결 실패: ConnectError", "상태 페이지"), ("AI가 답을 만들지 않았습니다: SAFETY", "프롬프트"),
    ("AI가 빈 답을 보냈습니다 (finishReason=없음)", "이전 버전"), ("처음 보는 오류", "Logs"),
])
def test_error_cause_and_action(error, word):
    r = check_ai_errors(ok(10) + [(100, error)] * 5, TH)
    assert r["status"] == WARN and r["cause"] and word in r["action"]


def test_most_common_error_decides_cause():
    assert "키" in check_ai_errors(ok(10) + [(1, BUSY)] * 2 + [(1, KEY)] * 4, TH)["cause"]


def test_few_questions_is_unknown_but_repeated_errors_warn():
    assert check_ai_errors([], TH)["status"] == UNKNOWN
    assert check_ai_errors(ok(9), TH)["status"] == UNKNOWN
    assert check_ai_errors([(100, BUSY)] * 3, TH)["status"] == WARN


# ---------- 2. 응답 시간 ----------
def test_latency_boundary():
    assert check_latency(ok(20, 10_000), TH)["status"] == OK
    assert check_latency(ok(20, 10_001), TH)["status"] == WARN
    assert check_latency(ok(9, 30_000), TH)["status"] == UNKNOWN


def test_one_slow_answer_in_many_is_ok():
    assert check_latency(ok(99) + [(19_000, None)], TH)["status"] == OK


def test_latency_causes():
    assert "대부분의 답변이 느려요" in check_latency(ok(20, 12_000), TH)["cause"]
    assert "일부 답변만" in check_latency(ok(18) + ok(2, 15_000), TH)["cause"]
    assert "과부하" in check_latency(ok(18) + [(19_000, SLOW)] * 2, TH)["cause"]


# ---------- 3. 장학금 데이터 최신성 ----------
def test_collector_boundary():
    assert check_collector(runs(3, .5), NOW, TH)["status"] == OK
    assert check_collector(runs(3.01, .5, "HTTP 503"), NOW, TH)["status"] == WARN


@pytest.mark.parametrize("status, word", [
    (runs(5, .5, "DATA_GO_KR_SERVICE_KEY 비밀 값이 설정되지 않았습니다"), "DATA_GO_KR_SERVICE_KEY"),
    (runs(5, .5, "GET 실패 HTTP 503"), "포털 공지"),
    (runs(5, .5, "알 수 없음"), "수집 기록"),
    (runs(5, 5), "cron.job"),
    (runs(None, .5, "HTTP 500"), "포털 공지"),
    ({"enabled": True, "last_success_at": None, "runs": []}, "cron.job"),
])
def test_collector_causes(status, word):
    r = check_collector(status, NOW, TH)
    assert r["status"] == WARN and r["cause"] and word in r["action"]


def test_collector_disabled_is_unknown():
    assert check_collector({"enabled": False}, NOW, TH)["status"] == UNKNOWN


# ---------- 실제 저장소 (SQLite, CI에서는 PostgreSQL도) ----------
@pytest.fixture
def store(settings):
    from app.store import open_store

    s = open_store(settings)
    yield s
    s.close()


@pytest.mark.parametrize("case, expected", [("normal", OK), ("abnormal", WARN)])
def test_all_checks_with_saved_data(store, monkeypatch, case, expected):
    add_logs(store, LOGS[case])
    monkeypatch.setattr(store, "collector_status", lambda: collector(case))
    result = run_checks(store)
    assert result["overall"] == expected
    assert [c["status"] for c in result["checks"]] == [expected] * 3
    assert all(bool(c["cause"] and c["action"]) == (expected == WARN) for c in result["checks"])


def test_old_and_rule_answers_are_not_counted(store):
    add_logs(store, [(100, BUSY)] * 5)
    store.add_log(owner_id="x", scope="all", user_input="q", ai_output="", found=False, sources=[], latency_ms=1,
                  prompt_version="v3", generator="rule", verified=None, error=None, answer_mode="crisis")
    assert "5건 중 실패 5건" in run_checks(store)["checks"][0]["detail"]
    later = run_checks(store, now=datetime.now(timezone.utc) + timedelta(hours=25))
    assert "0건" in later["checks"][0]["detail"] and later["checks"][0]["status"] == UNKNOWN


def test_db_failure_is_never_ok():
    class Broken:
        def _all(self, *_):
            raise RuntimeError("password=secret")

        def collector_status(self):
            raise RuntimeError("password=secret")

    result = run_checks(Broken())
    assert result["overall"] == UNKNOWN and [c["status"] for c in result["checks"]] == [UNKNOWN] * 3
    assert "secret" not in json.dumps(result)


# ---------- 화면·API·권한 ----------
@pytest.fixture
def monitor(settings):
    from fastapi.testclient import TestClient

    from app import admin
    from app.main import create_app
    from ops_monitor.server import attach

    users = f"{ADMIN_ID}:{admin.hash_password(ADMIN_PW, iterations=1000)}"
    with TestClient(attach(create_app(replace(settings, admin_users=users)))) as c:
        yield c


def test_api_needs_admin(monitor):
    assert monitor.get("/api/admin/monitoring").status_code == 401
    monitor.cookies.set("admin_session", "fake.token", path="/api/admin")
    assert monitor.get("/api/admin/monitoring").status_code == 401


def test_admin_sees_result_without_private_data(monitor):
    store = monitor.app.state.service.store
    for _ in range(4):
        store.add_log(owner_id="user-secret", scope="all", user_input="비밀 질문", ai_output="비밀 답변", found=False,
                      sources=[], latency_ms=900, prompt_version="v3", generator="gemini", verified=None,
                      error=BUSY + " 비밀 오류", answer_mode="error")
    assert monitor.post("/api/admin/login", json={"username": ADMIN_ID, "password": ADMIN_PW}).status_code == 200
    r = monitor.get("/api/admin/monitoring")
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    assert "set-cookie" not in r.headers       # 자동 새로고침이 로그인 시간을 늘리지 않는다
    assert r.json()["overall"] == WARN and "비밀" not in r.text and "user-secret" not in r.text


def test_page_and_existing_routes(monitor):
    page = monitor.get("/monitor")
    assert page.status_code == 200 and "학사톡 운영 상태" in page.text
    assert monitor.get("/api/health").status_code == 200 and "학사톡" in monitor.get("/").text


def test_existing_server_is_unchanged(client):
    assert client.get("/monitor").status_code == 404
    assert client.get("/api/admin/monitoring").status_code == 404
