"""관리자 계정·공지 배너·하루 질문 제한·질문 기록 삭제 (12-21)."""

from __future__ import annotations

from dataclasses import replace

import pytest

from app import admin
from app.service import QAService, RateLimitError, UserInputError
from app.store import open_store
from app.retriever import BM25Index

from conftest import SAMPLE_DIR, USER_A, USER_B, headers
from test_general_chat import FakeLLM

PW = "correct horse 2026"


def test_password_hash_roundtrip():
    stored = admin.hash_password(PW, iterations=1000)
    assert stored.startswith("pbkdf2_sha256$1000$")
    assert admin.verify_password(PW, stored)
    assert not admin.verify_password("wrong", stored)
    assert not admin.verify_password(PW, "garbage")


def test_browser_hash_format_matches_server():
    # 화면의 '계정 해시 만들기'(WebCrypto)와 같은 형식: 소금·해시는 16진수
    salt = bytes(range(16))
    stored = admin.hash_password("abcdefgh", salt=salt, iterations=200_000)
    algo, iters, salt_hex, hash_hex = stored.split("$")
    assert (algo, iters, salt_hex, len(hash_hex)) == ("pbkdf2_sha256", "200000", salt.hex(), 64)


def test_parse_admin_users_skips_bad_items():
    good = admin.hash_password(PW, iterations=1000)
    users = admin.parse_admin_users(f"wonseok:{good}, bad-item, jaeyoon:plaintext,  jungdong:{good}")
    assert set(users) == {"wonseok", "jungdong"}


def test_token_signature_expiry_and_removed_user():
    secret, users = b"s" * 32, {"wonseok": "x"}
    token = admin.make_token("wonseok", secret, now=1000)
    assert admin.read_token(token, secret, users, now=1001) == "wonseok"
    assert admin.read_token(token, secret, users, now=1000 + admin.SESSION_SECONDS + 1) is None   # 8시간 지남
    assert admin.read_token(token, b"other" * 8, users, now=1001) is None                        # 다른 키
    assert admin.read_token(token[:-2] + "xx", secret, users, now=1001) is None                   # 위조
    assert admin.read_token(token, secret, {}, now=1001) is None                                  # 계정 삭제됨


def test_login_limiter():
    lim = admin.LoginLimiter()
    for _ in range(admin.MAX_FAILS):
        assert not lim.blocked("1.2.3.4")
        lim.fail("1.2.3.4")
    assert lim.blocked("1.2.3.4") and not lim.blocked("5.6.7.8")


def _svc(settings) -> QAService:
    svc = QAService(settings, open_store(settings), BM25Index(), FakeLLM("[일반] 안녕하세요!"))
    svc.ingest_school_dir(SAMPLE_DIR)
    return svc


def test_admin_limits_override_env(settings):
    svc = _svc(replace(settings, daily_question_limit=10, daily_ip_limit=50, daily_total_limit=300))
    assert svc.limits() == {"daily_question_limit": 10, "daily_ip_limit": 50, "daily_total_limit": 300}
    svc.set_limits({"daily_question_limit": 1}, "wonseok")
    assert svc.limits()["daily_question_limit"] == 1 and svc.limits()["daily_total_limit"] == 300
    svc.ask(USER_A, "안녕", "all", limit=True)
    with pytest.raises(RateLimitError):
        svc.ask(USER_A, "또 안녕", "all", limit=True)
    with pytest.raises(UserInputError):
        svc.set_limits({"daily_ip_limit": -1}, "wonseok")


def test_notice_on_off(settings):
    svc = _svc(settings)
    assert svc.notice()["enabled"] is False
    svc.set_notice("12/24 서버 점검", "warn", True, "wonseok")
    n = svc.notice()
    assert n["enabled"] and n["text"] == "12/24 서버 점검" and n["level"] == "warn"
    svc.set_notice("12/24 서버 점검", "info", False, "wonseok")
    assert svc.notice()["enabled"] is False
    with pytest.raises(UserInputError):
        svc.set_notice("", "info", True, "wonseok")


def test_delete_log_removes_question_and_feedback(settings):
    svc = _svc(settings)
    res = svc.ask(USER_A, "안녕", "all")
    svc.feedback(USER_A, res["log_id"], -1, "별로")
    assert any(it["id"] == res["log_id"] for it in svc.recent_logs(10))
    svc.delete_log(res["log_id"], "wonseok")
    assert all(it["id"] != res["log_id"] for it in svc.recent_logs(10))
    with pytest.raises(Exception):
        svc.delete_log(res["log_id"], "wonseok")


# ---------- API (fastapi가 있는 환경에서 실행) ----------
@pytest.fixture()
def admin_client(settings):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from app.main import create_app

    stored = admin.hash_password(PW, iterations=1000)
    with TestClient(create_app(replace(settings, admin_users=f"wonseok:{stored}"))) as c:
        yield c


def test_admin_api_requires_login(admin_client):
    assert admin_client.get("/api/admin/me").status_code == 401
    assert admin_client.put("/api/admin/notice", json={"text": "x", "enabled": True}).status_code == 401
    assert admin_client.delete("/api/admin/logs/1").status_code == 401
    assert admin_client.post("/api/admin/login", json={"username": "wonseok", "password": "wrong"}).status_code == 401


def test_admin_api_flow(admin_client):
    log_id = admin_client.post("/api/ask", json={"question": "안녕"}, headers=headers(USER_B)).json()["log_id"]
    assert admin_client.post("/api/admin/login", json={"username": "wonseok", "password": PW}).status_code == 200
    me = admin_client.get("/api/admin/me").json()
    assert me["username"] == "wonseok" and "daily_total_limit" in me["limits"]
    assert admin_client.put("/api/admin/notice", json={"text": "점검 안내", "level": "info", "enabled": True}).status_code == 200
    assert admin_client.get("/api/notice").json()["text"] == "점검 안내"
    assert admin_client.put("/api/admin/limits", json={"daily_total_limit": 5}).json()["daily_total_limit"] == 5
    assert admin_client.delete(f"/api/admin/logs/{log_id}").status_code == 204
    assert admin_client.post("/api/admin/logout").status_code == 204
    assert admin_client.get("/api/admin/me").status_code == 401


# ---------- 3시간 동안 활동이 없으면 자동 로그아웃 (12-21) ----------
def test_idle_timeout_and_absolute_expiry():
    secret, users = b"s" * 32, {"wonseok": "x"}
    login = admin.make_token("wonseok", secret, now=1000)
    three_h = admin.IDLE_SECONDS
    assert admin.read_token(login, secret, users, now=1000 + three_h - 1) == "wonseok"     # 3시간 안: 유지
    assert admin.read_token(login, secret, users, now=1000 + three_h + 1) is None          # 3시간 넘게 쉼: 로그아웃

    # 2시간마다 활동하면 계속 유지되지만, 로그인 후 8시간이 지나면 끝
    session = admin.read_session(login, secret, users, now=1000)
    t, token = 1000, login
    while True:
        t += 2 * 60 * 60
        session = admin.read_session(token, secret, users, now=t)
        if session is None:
            break
        token = admin.make_token("wonseok", secret, now=t, exp=session["exp"])
    assert t > 1000 + admin.SESSION_SECONDS - 2 * 60 * 60   # 8시간 기한 근처에서 끝남


def test_old_cookie_without_activity_time():
    # 배포 전 쿠키(act 없음)는 로그인 시각을 마지막 활동으로 본다
    import base64, hashlib, hmac, json
    secret, users = b"s" * 32, {"wonseok": "x"}
    payload = base64.urlsafe_b64encode(json.dumps({"u": "wonseok", "exp": 1000 + admin.SESSION_SECONDS}).encode()).rstrip(b"=").decode()
    sig = base64.urlsafe_b64encode(hmac.new(secret, payload.encode(), hashlib.sha256).digest()).rstrip(b"=").decode()
    old = f"{payload}.{sig}"
    assert admin.read_token(old, secret, users, now=1000 + 60) == "wonseok"
    assert admin.read_token(old, secret, users, now=1000 + admin.IDLE_SECONDS + 60) is None


def test_admin_request_refreshes_activity(admin_client):
    assert admin_client.post("/api/admin/login", json={"username": "wonseok", "password": PW}).status_code == 200
    first = admin_client.cookies.get(admin.COOKIE_NAME)
    res = admin_client.get("/api/admin/me")
    assert res.status_code == 200 and res.json()["idle_seconds"] == admin.IDLE_SECONDS
    assert admin.COOKIE_NAME in res.headers.get("set-cookie", "")   # 요청할 때마다 활동 시각을 새로 씀
    assert first
