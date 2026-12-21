"""대시보드 '최근 질문과 답변' (/api/logs): 질문·답변·피드백이 보이고, 사용자 ID는 숨기고, 개인정보는 가린다."""

from __future__ import annotations

from conftest import USER_A, USER_B, headers


def _ask(client, question, user=USER_A):
    return client.post("/api/ask", json={"question": question, "scope": "school"}, headers=headers(user)).json()


def test_logs_show_question_answer_and_feedback(staff):
    client = staff   # 대시보드는 관리자만 본다
    first = _ask(client, "수강 정정 기간 언제야?")
    second = _ask(client, "기숙사 통금 몇 시야?", USER_B)
    client.post("/api/feedback", json={"log_id": first["log_id"], "rating": 1}, headers=headers())
    client.post("/api/feedback", json={"log_id": second["log_id"], "rating": -1, "comment": "기숙사 자료도 있으면 좋겠어요"},
                headers=headers(USER_B))

    items = client.get("/api/admin/logs").json()["items"]
    assert [it["id"] for it in items] == [second["log_id"], first["log_id"]]   # 최신 질문이 위
    newest, oldest = items
    assert newest["question"] == "기숙사 통금 몇 시야?" and newest["mode"] == "not_found"
    assert newest["feedback"] == {"up": 0, "down": 1, "comments": ["기숙사 자료도 있으면 좋겠어요"]}
    assert oldest["mode"] == "grounded" and oldest["answer"] and oldest["sources"][0]["page"] == 3
    assert oldest["feedback"]["up"] == 1
    assert all("owner_id" not in it for it in items)   # 누가 물었는지는 내보내지 않음


def test_logs_mask_student_numbers_and_emails(staff):
    client = staff   # 대시보드는 관리자만 본다
    _ask(client, "학번 20231234 인데 a@b.com 으로 휴학 안내 받을 수 있어?")
    question = client.get("/api/admin/logs").json()["items"][0]["question"]
    assert "20231234" not in question and "a@b.com" not in question
    assert "[숫자 가림]" in question and "[이메일]" in question


def test_logs_limit_is_clamped(staff):
    client = staff   # 대시보드는 관리자만 본다
    for i in range(3):
        _ask(client, f"수강 정정 기간 {i}")
    assert len(client.get("/api/admin/logs?limit=2").json()["items"]) == 2
    assert client.get("/api/admin/logs?limit=0").status_code == 200


def test_dashboard_needs_admin(client):
    # 관리자로 로그인하지 않으면 대시보드 데이터를 받을 수 없다 (12-21)
    _ask(client, "수강 정정 기간 언제야?")
    assert client.get("/api/admin/stats").status_code == 401
    assert client.get("/api/admin/logs").status_code == 401
    assert client.get("/api/stats").status_code in (404, 405)
    assert client.get("/api/logs").status_code in (404, 405)
