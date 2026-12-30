"""기존 학사톡 서버에 모니터링 주소 2개를 더한다. app/main.py는 고치지 않는다.

    GET /monitor               관리자 화면 (빈 화면만 내려 주고, 데이터는 로그인해야 받음)
    GET /api/admin/monitoring  점검 결과 (관리자 로그인 필요)

실행: uvicorn ops_monitor.server:app --app-dir backend
기존 명령(app.main:app)으로 실행하면 모니터링 없이 예전과 똑같이 동작한다.
"""

from __future__ import annotations

from pathlib import Path

from fastapi import Cookie, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse

from app import admin
from app.main import app as main_app

from .checks import run_checks

PAGE = Path(__file__).with_name("monitor.html")


def attach(app: FastAPI) -> FastAPI:
    # 관리자 쿠키는 /api/admin 아래 주소로만 전송되므로 API도 그 아래에 둔다.
    @app.get("/api/admin/monitoring", tags=["monitoring"])
    def monitoring(request: Request, response: Response, admin_session: str | None = Cookie(default=None)):
        service = request.app.state.service
        users = admin.parse_admin_users(service.settings.admin_users)
        # 로그인 시간을 연장하지 않는다. 화면이 자동으로 새로고침돼도 3시간 미사용 로그아웃이 그대로 지켜진다.
        if not admin.read_token(admin_session, admin.session_secret(service.settings), users):
            raise HTTPException(401, "관리자 로그인이 필요해요.")
        response.headers["Cache-Control"] = "no-store"
        return run_checks(service.store)

    @app.get("/monitor", include_in_schema=False)
    def monitor_page():
        return FileResponse(PAGE, media_type="text/html")

    return app


app = attach(main_app)
