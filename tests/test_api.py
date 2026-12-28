"""API 전체 흐름 테스트 (교재 Day 7 상태 점검표: 정상·빈 입력·긴 입력·오류·권한)."""

from __future__ import annotations

import pytest
from conftest import USER_A, USER_B, headers


def test_health_reports_loaded_school_data(client):
    body = client.get("/api/health").json()
    assert body["status"] == "ok" and body["chunks"] > 0 and body["generator"] == "extractive"


def test_index_page_is_served(client):
    res = client.get("/")
    assert res.status_code == 200 and "학사톡" in res.text


def test_ask_returns_contract_with_page_source(client):
    res = client.post("/api/ask", json={"question": "수강 정정 기간 언제야?", "scope": "school"}, headers=headers())
    assert res.status_code == 200
    body = res.json()
    assert set(body) == {"answer", "sources", "found", "mode", "school", "lang", "log_id", "latency_ms", "prompt_version",
                         "understood", "followups",   # v3: 이해한 질문·이어서 물어보기 (12-21)
                         "masked", "error"}           # AI 전송 전 가린 개인정보 종류, AI 오류 정보 (12-22)
    assert body["found"] is True and body["mode"] == "grounded"
    assert body["sources"][0]["file"] == "2027-1학기_수강신청_안내.pdf" and body["sources"][0]["page"] == 3
    assert "2027. 3. 4." in body["answer"] and "2027. 3. 4." in body["sources"][0]["excerpt"]


def test_ask_unknown_topic_does_not_make_things_up(client):
    body = client.post("/api/ask", json={"question": "기숙사 통금 몇 시야?"}, headers=headers()).json()
    assert body["found"] is False and body["sources"] == [] and "찾지 못했습니다" in body["answer"]


def test_ask_validation(client):
    assert client.post("/api/ask", json={"question": "   "}, headers=headers()).status_code == 400
    assert client.post("/api/ask", json={"question": "가" * 301}, headers=headers()).status_code == 400
    assert client.post("/api/ask", json={"question": "휴학", "scope": "everything"}, headers=headers()).status_code == 400


def test_user_id_header_is_required(client):
    assert client.post("/api/ask", json={"question": "휴학"}).status_code == 400
    assert client.post("/api/ask", json={"question": "휴학"}, headers={"X-User-Id": "not-a-uuid"}).status_code == 400


def test_upload_search_isolation_and_delete(client, sample_pdf):
    # 사용자 A가 자기 자료를 올린다 (학교 자료와 같은 파일이어도 사용자별로 따로 저장)
    up = client.post("/api/documents", files={"file": ("my_notes.pdf", sample_pdf, "application/pdf")}, headers=headers(USER_A))
    assert up.status_code == 201
    doc_id = up.json()["id"]

    mine = client.post("/api/ask", json={"question": "군휴학 신청 방법", "scope": "mine"}, headers=headers(USER_A)).json()
    assert mine["found"] and mine["sources"][0]["file"] == "my_notes.pdf"

    # 사용자 B에게는 A의 자료가 보이지 않는다
    other = client.post("/api/ask", json={"question": "군휴학 신청 방법", "scope": "mine"}, headers=headers(USER_B)).json()
    assert other["found"] is False
    assert all(d["id"] != doc_id for d in client.get("/api/documents", headers=headers(USER_B)).json())
    assert client.get(f"/api/documents/{doc_id}/file", headers=headers(USER_B)).status_code == 404
    assert client.delete(f"/api/documents/{doc_id}", headers=headers(USER_B)).status_code == 404

    # A는 원본을 열고 삭제할 수 있다
    file_res = client.get(f"/api/documents/{doc_id}/file", headers=headers(USER_A))
    assert file_res.status_code == 200 and file_res.content.startswith(b"%PDF")
    assert client.delete(f"/api/documents/{doc_id}", headers=headers(USER_A)).status_code == 204
    after = client.post("/api/ask", json={"question": "군휴학 신청 방법", "scope": "mine"}, headers=headers(USER_A)).json()
    assert after["found"] is False


def test_school_documents_cannot_be_deleted_by_users(client):
    school = [d for d in client.get("/api/documents", headers=headers()).json() if d["scope"] == "school"]
    assert school
    assert client.delete(f"/api/documents/{school[0]['id']}", headers=headers()).status_code == 404


def test_upload_rejects_non_pdf_and_limits(client, settings, sample_pdf):
    bad = client.post("/api/documents", files={"file": ("a.txt", b"hello", "text/plain")}, headers=headers())
    assert bad.status_code == 400
    fake = client.post("/api/documents", files={"file": ("a.pdf", b"hello", "application/pdf")}, headers=headers())
    assert fake.status_code == 400 and "PDF" in fake.json()["detail"]

    # 같은 파일을 다시 올리면 새로 만들지 않고 기존 자료를 돌려준다
    first = client.post("/api/documents", files={"file": ("x.pdf", sample_pdf, "application/pdf")}, headers=headers())
    again = client.post("/api/documents", files={"file": ("x.pdf", sample_pdf, "application/pdf")}, headers=headers())
    assert first.json()["id"] == again.json()["id"]


def test_feedback_is_saved_and_only_by_owner(staff):
    client = staff   # 대시보드는 관리자만 본다
    log_id = client.post("/api/ask", json={"question": "휴학하려면 뭐 해야 돼?"}, headers=headers(USER_A)).json()["log_id"]
    assert client.post("/api/feedback", json={"log_id": log_id, "rating": 1}, headers=headers(USER_A)).status_code == 204
    # 다시 누르면 마지막 선택으로 바뀐다
    assert client.post("/api/feedback", json={"log_id": log_id, "rating": -1, "comment": "더 자세히"}, headers=headers(USER_A)).status_code == 204
    assert client.post("/api/feedback", json={"log_id": log_id, "rating": 1}, headers=headers(USER_B)).status_code == 404
    assert client.post("/api/feedback", json={"log_id": log_id, "rating": 5}, headers=headers(USER_A)).status_code == 400

    stats = client.get("/api/admin/stats").json()
    assert stats["questions"] >= 1 and stats["feedback_count"] == 1 and stats["helpful_rate"] == 0.0


def test_stats_aggregates_without_raw_questions(staff):
    client = staff   # 대시보드는 관리자만 본다
    client.post("/api/ask", json={"question": "중간고사 언제야?"}, headers=headers())
    client.post("/api/ask", json={"question": "기숙사 통금"}, headers=headers())
    stats = client.get("/api/admin/stats").json()
    assert stats["questions"] == 2 and stats["found_rate"] == 0.5
    assert stats["by_prompt_version"][0]["prompt_version"] == "v1"
    assert "중간고사" not in str(stats)


def test_mascot_images_used_by_page_exist(client):
    """화면이 부르는 캐릭터 그림이 모두 서버에서 열린다 (파일 이름이 바뀌어 깨진 그림이 나오는 것을 막는다)."""
    import re
    page = client.get("/").text
    paths = set(re.findall(r"/static/images/[\w-]+\.svg", page))
    assert len(paths) >= 3
    for path in paths:
        res = client.get(path)
        assert res.status_code == 200 and res.headers["content-type"].startswith("image/svg")


def test_mascot_only_on_intro_screens(client):
    """학톡이는 첫 화면(소개·빈 대화창)에만 나오고, 답변·로딩 카드에는 나오지 않는다."""
    page = client.get("/").text
    assert 'mascot("' not in page and "haktok-call" not in page
    assert page.count('class="mascot ') == 2


def test_school_source_opens_after_upload_folder_is_wiped(client, settings):
    """Render 디스크는 재시작·재배포 때 비워지고 DB 자료는 남는다. 그래도 학교 자료 출처를 누르면 원본이 열려야 한다 (12-23 피드백)."""
    import shutil
    res = client.post("/api/ask", json={"question": "수강신청 기간 알려줘", "scope": "school"}, headers=headers(USER_A)).json()
    assert res["found"] and res["sources"]
    doc_id = res["sources"][0]["document_id"]
    shutil.rmtree(settings.upload_dir, ignore_errors=True)   # 재시작으로 서버 디스크가 비워진 상황
    file_res = client.get(f"/api/documents/{doc_id}/file", headers=headers(USER_A))
    assert file_res.status_code == 200 and file_res.content.startswith(b"%PDF")


def test_user_pdf_lost_after_restart_explains_reupload(client, settings, sample_pdf):
    import shutil
    up = client.post("/api/documents", files={"file": ("my_notes.pdf", sample_pdf, "application/pdf")}, headers=headers(USER_A))
    doc_id = up.json()["id"]
    shutil.rmtree(settings.upload_dir, ignore_errors=True)
    res = client.get(f"/api/documents/{doc_id}/file", headers=headers(USER_A))
    assert res.status_code == 404 and "다시 올려" in res.json()["detail"]


def test_page_shows_ai_answer_disclaimer(client):
    """화면 맨 아래 안내에 AI 답변 고지 문구가 들어 있어야 한다 (12-23 요구사항)."""
    page = client.get("/").text
    assert "AI가 만든 답변이며 틀릴 수 있습니다." in page


def test_health_accepts_head_for_uptime_monitors(client):
    """UptimeRobot은 HEAD로 확인한다. 405가 나면 사이트가 정상이어도 '다운'으로 표시된다 (12-23)."""
    assert client.head("/api/health").status_code == 200
    assert client.get("/api/health").json()["status"] == "ok"


@pytest.mark.parametrize("method, path, allowed", [
    ("GET", "/api/ask", "POST"),
    ("PUT", "/api/documents", "GET, POST"),   # 같은 주소에 방식이 둘이면 둘 다 알려 준다
])
def test_wrong_method_is_explained_in_korean(client, method, path, allowed):
    """교차 검증 T28: 405가 영어 'Method Not Allowed'로 나가던 문제 (12-28)."""
    res = client.request(method, path)
    assert res.status_code == 405 and res.headers["allow"] == allowed
    assert res.json() == {"detail": f"이 주소는 {method} 요청을 받지 않아요. 사용할 수 있는 방식: {allowed}",
                          "code": "not_allowed", "retryable": False}


def test_unknown_path_is_explained_in_korean(client):
    res = client.get("/api/no-such-path")
    assert res.status_code == 404 and res.json()["detail"] == "없는 주소예요. 주소를 다시 확인해 주세요."
