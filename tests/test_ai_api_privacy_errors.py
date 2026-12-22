"""외부 AI API 연동 점검 (2026-12-22): 전송 전 개인정보 가림, 응답·오류 형식, 자료 권한.

실제 Gemini는 부르지 않는다. 가짜 전송 계층(MockTransport)으로 '밖으로 나간 요청 본문'을 그대로 붙잡아 확인한다.
"""

from __future__ import annotations

import json

import httpx
import pytest
from fastapi.testclient import TestClient

from app import llm
from app.main import create_app
from app.pdf_loader import Chunk
from app.privacy import mask, public_contacts
from app.retriever import BM25Index
from app.service import QAService, RateLimitError
from app.store import open_store
from conftest import SAMPLE_DIR, USER_A, USER_B, headers

SECRET_KEY = "test-secret-key-never-shown"


def _ok(text: str) -> httpx.Response:
    return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": text}]}, "finishReason": "STOP"}]})


class Wire:
    """AI 서버 흉내. sent에 나간 요청(주소·헤더·본문)을 모은다."""

    def __init__(self, reply="NOT_FOUND"):
        self.reply, self.sent = reply, []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.sent.append((str(request.url), dict(request.headers), request.read().decode()))
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply if isinstance(self.reply, httpx.Response) else _ok(self.reply)

    @property
    def text(self) -> str:   # 나간 본문 전체 (유니코드 풀어서)
        return "\n".join(json.dumps(json.loads(b), ensure_ascii=False) for _, _, b in self.sent)


def _generator(wire: Wire) -> llm.GeminiGenerator:
    return llm.GeminiGenerator(SECRET_KEY, "m", "지시문", client=httpx.Client(transport=httpx.MockTransport(wire)))


def _service(settings, wire: Wire) -> QAService:
    svc = QAService(settings, open_store(settings), BM25Index(), _generator(wire))
    svc.ingest_school_dir(SAMPLE_DIR)
    return svc


def _add_pdf_text(svc: QAService, owner: str, filename: str, text: str) -> None:
    svc.store.add_document(owner, "user", filename, 1, filename, [Chunk(1, 0, text)])
    svc.reindex()


@pytest.fixture(autouse=True)
def _no_wait(monkeypatch):
    monkeypatch.setattr(llm.time, "sleep", lambda s: None)


# ---------- 가림 규칙 ----------
@pytest.mark.parametrize("text,kind,secret", [
    ("학번 20231234 인데 휴학 돼?", "학번", "20231234"),
    ("내 학번은 5123456이야", "학번", "5123456"),
    ("20231234 성적 알려줘", "학번", "20231234"),
    ("ID 20231234, 휴학", "학번", "20231234"),
    ("홍길동-20231234.", "학번", "20231234"),
    ("학생(20231234)", "학번", "20231234"),
    ("tel-010-1234-5678, 문의", "전화번호", "1234-5678"),
    ("010-1234-5678로 연락 줘", "전화번호", "010-1234-5678"),
    ("번호 01012345678", "전화번호", "01012345678"),
    ("+82 10 1234 5678", "전화번호", "1234 5678"),
    ("hong.gd@example.ac.kr 로 보내줘", "이메일", "hong.gd@example.ac.kr"),
    ("040302-3123456", "주민번호", "3123456"),
    ("1234-5678-1234-5678 카드", "카드번호", "1234-5678-1234-5678"),
    ("계좌 110-234-567890 으로 환불돼?", "계좌번호", "110-234-567890"),
    ("생년월일: 2004.3.2", "생년월일", "2004.3.2"),
    ("성명 홍길동 학과 컴퓨터", "이름", "홍길동"),
    ("제 이름은 홍길동이고 휴학하려고요", "이름", "홍길동"),
    ("주소: 대구 북구 가상로 1", "주소", "가상로"),
])
def test_redacts_personal_information(text, kind, secret):
    out, kinds = mask(text)
    assert secret not in out and "[" in out and kind in kinds


@pytest.mark.parametrize("text", [
    "2027학년도 1학기 휴학 신청은 2026-12-21부터 2027. 1. 7.까지야?", "등록금 1479000원, 1,479,000원이면 분납 돼?",
    "평점 3.85에 15학점이면 장학금 돼?", "총장학금 12345678원", "이름이 뭐야?", "성명 학번 학과", "졸업 130학점 맞아?",
    "신청 주소: https://dorm.daegu.ac.kr", "18:00~20:00 야간상담", "내 이름은 어디서 바꿔?",
])
def test_keeps_ordinary_academic_text(text):
    assert mask(text) == (text, set())


def test_public_school_contacts_are_kept():
    keep = public_contacts(["문의: 학사팀 053-850-3574, housing@knu.ac.kr"])
    assert mask("053-850-3574가 학사팀이야? housing@knu.ac.kr", keep)[1] == set()
    assert mask("053-111-2222", keep)[1] == {"전화번호"}


# ---------- 실제로 밖으로 나가는 요청 ----------
def test_question_and_history_are_redacted_on_the_wire(settings):
    wire = Wire()
    history = [{"q": "나 학번 20239999 홍길동인데 휴학 돼?", "a": "네, 010-9999-8888로 안내드릴게요."}]
    r = _service(settings, wire).ask(USER_A, "그럼 010-1234-5678로 문자 와?", history=history)
    assert len(wire.sent) == 2   # 질문 다시 쓰기 + 답변
    for secret in ("20239999", "010-9999-8888", "010-1234-5678"):
        assert secret not in wire.text
    assert r["masked"] == ["전화번호"]


def test_english_question_is_redacted_even_when_translation_fails(settings):
    wire = Wire(httpx.Response(400, json={}))
    _service(settings, wire).ask(USER_A, "My ID is 20231234, when can I take a leave of absence?")
    assert len(wire.sent) == 2 and "20231234" not in wire.text


def test_identity_and_key_are_not_in_the_request_body(settings):
    wire = Wire()
    _service(settings, wire).ask(USER_A, "휴학 신청 언제야?", client_ip="203.0.113.7")
    url, head, body = wire.sent[-1]
    everything = url + json.dumps(head) + body
    assert USER_A not in everything and "203.0.113.7" not in everything
    assert SECRET_KEY not in url + body and head["x-goog-api-key"] == SECRET_KEY


def test_uploaded_document_is_redacted_for_ai_but_not_for_owner(settings):
    wire = Wire("평점은 3.85입니다. [1]")
    svc = _service(settings, wire)
    _add_pdf_text(svc, USER_A, "홍길동_성적표.pdf", "성명 홍길동 학번 20231234\n평점은 3.85이다.")
    r = svc.ask(USER_A, "평점 얼마야?", "mine")
    assert "홍길동" not in wire.text and "20231234" not in wire.text and "3.85" in wire.text
    assert set(r["masked"]) == {"이름", "학번"}
    assert r["found"] and r["sources"][0]["file"] == "홍길동_성적표.pdf"   # 본인 화면의 근거는 원래 이름 그대로


def test_ordinary_upload_keeps_its_filename(settings):
    wire = Wire()
    svc = _service(settings, wire)
    _add_pdf_text(svc, USER_A, "2027 전과 안내.pdf", "전과 신청은 1월에 한다.")
    assert svc.ask(USER_A, "전과 언제 신청해?", "mine")["masked"] == [] and "2027 전과 안내.pdf" in wire.text


def test_other_users_document_never_reaches_the_ai(settings):
    wire = Wire()
    svc = _service(settings, wire)
    _add_pdf_text(svc, USER_B, "비밀상담.pdf", "보라색고래 상담 기록이다.")
    for scope in ("all", "mine", "school"):
        svc.ask(USER_A, "보라색고래 상담 기록 알려줘", scope)
    assert "상담 기록이다" not in wire.text and "비밀상담" not in wire.text


# ---------- AI 오류 → 화면 안내 ----------
@pytest.mark.parametrize("reply,code,retryable,calls", [
    (httpx.Response(429, json={}), "ai_busy", True, 3),
    (httpx.Response(503, json={}), "ai_busy", True, 3),
    (httpx.Response(403, json={"error": {"message": f"bad key {SECRET_KEY}"}}), "ai_config", False, 1),
    (httpx.ReadTimeout("slow"), "ai_timeout", True, 1),   # 이미 오래 기다렸으므로 자동으로 다시 부르지 않는다
    (httpx.ConnectError("down"), "ai_unavailable", True, 3),
    (httpx.Response(200, json={"promptFeedback": {"blockReason": "SAFETY"}}), "ai_blocked", False, 1),
    (httpx.Response(200, text="<html>"), "ai_bad_response", True, 1),
])
def test_ai_failures_have_code_and_message(settings, reply, code, retryable, calls):
    wire = Wire(reply)
    r = _service(settings, wire).ask(USER_A, "휴학 신청 언제야?")
    assert r["mode"] == "error" and r["found"] is False and r["sources"] == []
    assert (r["error"]["code"], r["error"]["retryable"]) == (code, retryable)
    assert r["answer"] == r["error"]["message"] and len(wire.sent) == calls
    assert "HTTP" not in r["answer"] and SECRET_KEY not in json.dumps(r)


def test_ai_failure_does_not_use_up_personal_daily_limit(settings):
    from dataclasses import replace
    wire = Wire(httpx.Response(403, json={}))
    svc = _service(replace(settings, daily_question_limit=1), wire)
    svc.ask(USER_A, "휴학 신청 언제야?", limit=True)
    wire.reply = "NOT_FOUND"
    svc.ask(USER_A, "휴학 신청 언제야?", limit=True)   # 다시 시도는 된다
    with pytest.raises(RateLimitError):
        svc.ask(USER_A, "휴학 신청 언제야?", limit=True)


# ---------- HTTP 오류 형식 ----------
@pytest.mark.parametrize("head,body,status,code", [
    ({}, {"question": "휴학"}, 400, "request"),
    (headers(), {"question": "  "}, 400, "invalid_input"),
    (headers(), {"question": "가" * 301}, 400, "invalid_input"),
    (headers(), {}, 422, "invalid_input"),
    (headers(), {"question": {"학번": "20231234"}}, 422, "invalid_input"),
])
def test_http_errors_share_one_shape(client, head, body, status, code):
    res = client.post("/api/ask", headers=head, json=body)
    data = res.json()
    assert res.status_code == status and set(data) == {"detail", "code", "retryable"}
    assert isinstance(data["detail"], str) and data["retryable"] is False
    assert "20231234" not in res.text   # 보낸 값을 오류에 되돌려주지 않는다
    if code != "request":
        assert data["code"] == code


def test_unexpected_error_hides_internal_detail(settings, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("postgresql://user:pw@host/db")

    monkeypatch.setattr(QAService, "ask", boom)
    with TestClient(create_app(settings), raise_server_exceptions=False) as c:
        res = c.post("/api/ask", headers=headers(), json={"question": "휴학"})
    assert res.status_code == 500 and res.json()["code"] == "server_error" and res.json()["retryable"] is True
    assert "postgresql" not in res.text


def test_unknown_path_and_admin_keep_status(client):
    assert client.get("/api/none").json()["code"] == "not_found"
    res = client.get("/api/admin/stats")
    assert res.status_code == 401 and res.json()["code"] == "login_required"
