from __future__ import annotations

import os
import sys
from dataclasses import replace
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app.config import Settings  # noqa: E402

SAMPLE_DIR = ROOT / "data" / "sample_school"
USER_A = "11111111-1111-4111-8111-111111111111"
USER_B = "22222222-2222-4222-8222-222222222222"


SCHEMA_SQL = ROOT / "database" / "supabase_schema.sql"
# PostgreSQL로도 같은 테스트를 돌리려면 빈 테스트용 DB 주소를 넣는다 (CI는 자동 설정).
# 예) TEST_DATABASE_URL=postgresql://postgres@localhost:5432/test pytest
TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")
BACKENDS = ["sqlite", "supabase"] if TEST_DATABASE_URL else ["sqlite"]


def reset_postgres(url: str) -> None:
    """테스트마다 스키마 파일을 다시 적용하고 데이터를 비운다."""
    import psycopg

    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(SCHEMA_SQL.read_text(encoding="utf-8"))
        conn.execute("TRUNCATE documents, chunks, chat_logs, feedback, app_settings, content_posts RESTART IDENTITY CASCADE")


@pytest.fixture(params=BACKENDS)
def settings(request, tmp_path: Path) -> Settings:
    if request.param != "sqlite":
        reset_postgres(TEST_DATABASE_URL)
    return replace(
        Settings(),
        db_backend=request.param,
        database_url=TEST_DATABASE_URL,
        db_path=tmp_path / "test.db",
        upload_dir=tmp_path / "uploads",
        school_data_dir=SAMPLE_DIR,
        llm_provider="none",
        verify_answers=False,
        # 하루 질문 제한은 tests/test_w1_safety.py에서만 켜서 확인한다.
        daily_question_limit=0, daily_ip_limit=0, daily_total_limit=0,
    )


@pytest.fixture
def client(settings: Settings):
    from fastapi.testclient import TestClient

    from app.main import create_app

    with TestClient(create_app(settings)) as c:
        yield c


ADMIN_ID, ADMIN_PW = "tester", "test-admin-pw"


@pytest.fixture
def staff(settings: Settings):
    """관리자로 로그인한 클라이언트. 대시보드(/api/admin/stats, /api/admin/logs)는 관리자만 본다."""
    from fastapi.testclient import TestClient

    from app import admin
    from app.main import create_app

    stored = admin.hash_password(ADMIN_PW, iterations=1000)
    with TestClient(create_app(replace(settings, admin_users=f"{ADMIN_ID}:{stored}"))) as c:
        assert c.post("/api/admin/login", json={"username": ADMIN_ID, "password": ADMIN_PW}).status_code == 200
        yield c


def headers(user: str = USER_A) -> dict[str, str]:
    return {"X-User-Id": user}


@pytest.fixture
def sample_pdf() -> bytes:
    return (SAMPLE_DIR / "휴학_복학_안내.pdf").read_bytes()
