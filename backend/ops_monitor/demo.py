"""시연용 서버. 임시 DB에 가짜 기록을 넣어 정상·비정상 화면을 보여 준다. 실제 DB와 Gemini는 쓰지 않는다.

    cd backend
    python -m ops_monitor.demo normal      # 세 항목 모두 정상
    python -m ops_monitor.demo abnormal    # 세 항목 모두 경고
"""

from __future__ import annotations

import argparse
import secrets
import tempfile
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import uvicorn

from app import admin
from app.config import ROOT_DIR, Settings
from app.main import create_app
from app.store import Store

from .server import attach

# (응답 ms, 오류)
LOGS = {
    "normal": [(2500 + i * 180, None) for i in range(24)],
    "abnormal": [(3500, None)] * 14 + [(16500, "AI 서버 오류: HTTP 429")] * 6,
}


def add_logs(store, rows) -> None:
    for ms, error in rows:
        store.add_log(owner_id="demo", scope="all", user_input="시연용 질문", ai_output="", found=not error, sources=[],
                      latency_ms=ms, prompt_version="demo", generator="demo", verified=None, error=error,
                      answer_mode="error" if error else "grounded")


def collector(case: str, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    ago = lambda hours: (now - timedelta(hours=hours)).isoformat(timespec="seconds")  # noqa: E731
    if case == "normal":
        return {"enabled": True, "last_success_at": ago(.4), "success_rate_24h": 1.0, "runs_24h": 24,
                "runs": [{"status": "success", "started_at": ago(.4), "error": None}]}
    return {"enabled": True, "last_success_at": ago(6.2), "success_rate_24h": .75, "runs_24h": 24,
            "runs": [{"status": "failed", "started_at": ago(.2), "error": "GET api.odcloud.kr 실패 HTTP 503"}]}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("case", choices=LOGS)
    parser.add_argument("--port", type=int, default=8010)
    args = parser.parse_args()
    password = secrets.token_urlsafe(8)
    with tempfile.TemporaryDirectory() as tmp:
        settings = replace(Settings(), db_backend="sqlite", db_path=Path(tmp) / "demo.db", upload_dir=Path(tmp) / "up",
                           school_data_dir=ROOT_DIR / "data" / "sample_school", llm_provider="none",
                           admin_users=f"demo:{admin.hash_password(password)}")
        store = Store(settings.db_path)
        add_logs(store, LOGS[args.case])
        store.close()
        Store.collector_status = lambda self, runs=24: collector(args.case)   # 이 프로세스에서만 바뀐다
        print(f"\n  http://localhost:{args.port}/monitor   아이디 demo   비밀번호 {password}\n", flush=True)
        uvicorn.run(attach(create_app(settings)), host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
