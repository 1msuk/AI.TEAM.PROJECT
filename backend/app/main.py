"""FastAPI 서버.

실행:  uvicorn app.main:app --app-dir backend --reload
화면:  http://localhost:8000

사용자 구분: 로컬 MVP는 브라우저가 만든 익명 ID(UUID)를 X-User-Id 헤더로 보낸다.
이것은 인증이 아니라 '자료 구분용' 값이다. 배포 단계에서는 Supabase 익명 로그인의
auth.uid()와 RLS로 바꾼다 (database/supabase_schema.sql 참고).
"""

from __future__ import annotations

import logging
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Cookie, Depends, FastAPI, File, Header, HTTPException, Request, Response, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.routing import Match

from . import admin as admin_auth
from . import content_agent
from .config import ROOT_DIR, Settings, load_settings
from .llm import build_generator
from .retriever import BM25Index
from .schemas import AskOut, ErrorOut
from .schools import SCHOOL_CONTACTS
from .service import NotFoundError, QAService, RateLimitError, UserInputError
from .store import open_store

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
WEB_DIR = ROOT_DIR / "frontend"


class Turn(BaseModel):
    q: str = Field(..., max_length=2000)
    a: str = Field("", max_length=4000)


class AskIn(BaseModel):
    question: str = Field(..., max_length=2000)
    scope: str = "all"
    school: str | None = Field(None, max_length=40, description="학교 이름(파일명 앞부분). 비우면 전체 학교")
    history: list[Turn] = Field(default_factory=list, max_length=6,
                                description="최근 대화(오래된 것부터). 이어지는 질문을 이해하는 데만 쓰고 저장하지 않음")


class LoginIn(BaseModel):
    username: str = Field(..., max_length=40)
    password: str = Field(..., max_length=200)


class NoticeIn(BaseModel):
    text: str = Field("", max_length=300)
    level: str = "info"
    enabled: bool = False


class ContentRunIn(BaseModel):
    prefer: list[str] = Field(default_factory=list, max_length=5)   # 우선 조건 (예: 이공계, 다자녀)


class ContentRejectIn(BaseModel):
    note: str = Field("", max_length=200)


class LimitsIn(BaseModel):
    daily_question_limit: int | None = None
    daily_ip_limit: int | None = None
    daily_total_limit: int | None = None


class FeedbackIn(BaseModel):
    log_id: int
    rating: int
    comment: str | None = Field(default=None, max_length=2000)


def client_ip(request: Request) -> str | None:
    """하루 질문 제한에 쓰는 접속 IP. Render는 Cloudflare를 거치므로 CF-Connecting-IP를 먼저 본다.
    X-Forwarded-For 첫 값은 사용자가 꾸밀 수 있어 완벽하지 않지만, 전체 한도(DAILY_TOTAL_LIMIT)가 최종 방어선이다."""
    for header in ("cf-connecting-ip", "x-forwarded-for"):
        value = request.headers.get(header, "").split(",")[0].strip()
        if value:
            return value[:64]
    return request.client.host if request.client else None


# HTTP 상태 → (오류 종류, 그대로 다시 보내면 될 수 있는지)
_HTTP_CODES = {400: ("invalid_input", False), 401: ("login_required", False), 404: ("not_found", False),
               405: ("not_allowed", False), 422: ("invalid_input", False), 429: ("rate_limited", False),
               503: ("unavailable", True)}


def error_response(status: int, detail: str, headers: dict | None = None) -> JSONResponse:
    """모든 오류를 {detail, code, retryable} 한 모양으로 돌려준다 (schemas.ErrorOut)."""
    code, retryable = _HTTP_CODES.get(status, ("server_error", True) if status >= 500 else ("request_failed", False))
    return JSONResponse({"detail": detail, "code": code, "retryable": retryable}, status_code=status, headers=headers)


def allowed_methods(app: FastAPI, request: Request) -> list[str]:
    """이 주소에서 쓸 수 있는 요청 방식. 같은 주소에 GET·POST가 따로 등록돼 있어도 모두 모은다."""
    methods: set[str] = set()
    for route in app.routes:
        if route.matches(request.scope)[0] != Match.NONE:
            methods |= getattr(route, "methods", None) or set()
    return sorted(methods - {"HEAD"})


API_DESCRIPTION = """대구·경북 6개 대학의 학사 자료를 근거로 답하는 API입니다.

- **인증**: 로그인은 없습니다. `X-User-Id` 헤더에 직접 만든 UUID를 넣어 주세요. 관리자 API만 로그인이 필요합니다.
- **개인정보**: 질문은 외부 AI(Google Gemini)로 전송됩니다. 학번·전화번호 등은 가리고 보내지만, 개인정보는 입력하지 마세요.
- **한계**: AI 답변은 틀릴 수 있습니다. 신청 마감 같은 날짜는 학교 공지에서 다시 확인하세요. 하루 질문 수 제한이 있습니다.
- **자세한 문서**: [API 명세](https://github.com/1msuk/AI.TEAM.PROJECT/blob/main/docs/API.md)
"""


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or load_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        store = open_store(settings)
        service = QAService(settings, store, BM25Index(), build_generator(settings))
        if settings.school_data_dir and settings.school_data_dir.is_dir():
            added = service.ingest_school_dir(settings.school_data_dir)
            logging.getLogger("app").info("학교 자료 %d개 새로 적재, 전체 조각 %d개", len(added), len(service.index))
        else:
            service.reindex()
        app.state.service = service
        yield
        store.close()

    app = FastAPI(title="학사톡", lifespan=lifespan, description=API_DESCRIPTION,
                  contact={"name": "문의 (GitHub Issues)", "url": "https://github.com/1msuk/AI.TEAM.PROJECT/issues"})

    def service_dep(request: Request) -> QAService:
        return request.app.state.service

    def user_dep(x_user_id: str | None = Header(default=None)) -> str:
        try:
            return str(uuid.UUID(x_user_id or ""))
        except ValueError:
            raise HTTPException(400, "X-User-Id 헤더에 올바른 사용자 ID(UUID)가 필요합니다.") from None

    @app.exception_handler(RateLimitError)
    async def _rate_limited(_: Request, exc: RateLimitError):
        return error_response(429, str(exc))

    @app.exception_handler(UserInputError)
    async def _input_error(_: Request, exc: UserInputError):
        return error_response(400, str(exc))

    @app.exception_handler(NotFoundError)
    async def _not_found(_: Request, exc: NotFoundError):
        return error_response(404, str(exc))

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(request: Request, exc: StarletteHTTPException):
        detail, headers = str(exc.detail), getattr(exc, "headers", None)
        # 프레임워크가 만드는 기본 문구는 영어라, 무엇을 고치면 되는지 한국어로 바꿔 준다.
        if exc.status_code == 405:
            methods = ", ".join(allowed_methods(app, request))
            detail = f"이 주소는 {request.method} 요청을 받지 않아요. 사용할 수 있는 방식: {methods}"
            headers = {**(headers or {}), "Allow": methods}
        elif exc.status_code == 404 and detail == "Not Found":
            detail = "없는 주소예요. 주소를 다시 확인해 주세요."
        return error_response(exc.status_code, detail, headers)

    @app.exception_handler(RequestValidationError)
    async def _bad_shape(_: Request, exc: RequestValidationError):
        # 기본 응답은 사용자가 보낸 값(input)을 그대로 돌려주므로, 어느 항목이 틀렸는지만 알려 준다.
        fields = sorted({".".join(str(p) for p in e["loc"][1:]) or "본문" for e in exc.errors()})
        return error_response(422, f"요청 형식이 맞지 않아요 (확인할 항목: {', '.join(fields)}).")

    @app.exception_handler(Exception)
    async def _unexpected(_: Request, exc: Exception):
        # 내부 오류 내용(DB 주소, 경로 등)은 화면에 보내지 않는다. 원인은 서버 로그에서 본다.
        return error_response(500, "서버에 문제가 생겼어요. 잠시 후 다시 시도해 주세요.")

    # ---------- 관리자 (admin.py) ----------
    admin_users = admin_auth.parse_admin_users(settings.admin_users)
    admin_secret = admin_auth.session_secret(settings)
    login_limiter = admin_auth.LoginLimiter()
    if admin_users:
        logging.getLogger("app").info("관리자 계정 %d개 등록됨", len(admin_users))

    def set_admin_cookie(request: Request, response: Response, user: str, exp: int | None = None) -> None:
        secure = request.url.hostname not in {"localhost", "127.0.0.1", "testserver"}
        token = admin_auth.make_token(user, admin_secret, exp=exp)
        max_age = admin_auth.SESSION_SECONDS if exp is None else max(1, exp - int(time.time()))
        response.set_cookie(admin_auth.COOKIE_NAME, token, max_age=max_age, httponly=True, secure=secure,
                            samesite="strict", path="/api/admin")

    def admin_dep(request: Request, response: Response, admin_session: str | None = Cookie(default=None)) -> str:
        """관리자 확인. 확인될 때마다 '마지막 활동 시각'을 새로 써서, 3시간 동안 요청이 없을 때만 로그아웃된다."""
        session = admin_auth.read_session(admin_session, admin_secret, admin_users)
        if not session:
            raise HTTPException(401, "관리자 로그인이 필요해요. (3시간 동안 활동이 없으면 자동으로 로그아웃돼요)")
        set_admin_cookie(request, response, session["u"], exp=session["exp"])
        return session["u"]

    @app.post("/api/admin/login")
    def admin_login(body: LoginIn, request: Request, response: Response):
        if not admin_users:
            raise HTTPException(503, "관리자 계정이 아직 설정되지 않았어요 (Render 환경변수 ADMIN_USERS).")
        ip = client_ip(request)
        if login_limiter.blocked(ip):
            raise HTTPException(429, "로그인을 여러 번 실패했어요. 10분 뒤 다시 시도해 주세요.")
        stored = admin_users.get(body.username.strip())
        if not stored or not admin_auth.verify_password(body.password, stored):
            login_limiter.fail(ip)
            raise HTTPException(401, "아이디 또는 비밀번호가 맞지 않아요.")
        login_limiter.reset(ip)
        set_admin_cookie(request, response, body.username.strip())
        logging.getLogger("app").info("관리자 로그인: %s", body.username.strip())
        return {"username": body.username.strip()}

    @app.post("/api/admin/logout", status_code=204)
    def admin_logout(response: Response):
        response.delete_cookie(admin_auth.COOKIE_NAME, path="/api/admin")

    @app.get("/api/admin/me")
    def admin_me(user: str = Depends(admin_dep), svc: QAService = Depends(service_dep)):
        return {"username": user, "notice": svc.notice(), "limits": svc.limits(),
                "idle_seconds": admin_auth.IDLE_SECONDS}

    @app.put("/api/admin/notice")
    def admin_notice(body: NoticeIn, user: str = Depends(admin_dep), svc: QAService = Depends(service_dep)):
        return svc.set_notice(body.text, body.level, body.enabled, user)

    @app.put("/api/admin/limits")
    def admin_limits(body: LimitsIn, user: str = Depends(admin_dep), svc: QAService = Depends(service_dep)):
        return svc.set_limits(body.model_dump(), user)

    @app.delete("/api/admin/logs/{log_id}", status_code=204)
    def admin_delete_log(log_id: int, user: str = Depends(admin_dep), svc: QAService = Depends(service_dep)):
        svc.delete_log(log_id, user)

    @app.get("/api/notice")
    def notice(svc: QAService = Depends(service_dep)):
        """사이트 맨 위 공지 배너 (누구나)."""
        n = svc.notice()
        if not n["enabled"]:
            return {"enabled": False}
        # 장학금 소식 Agent가 올린 공지면 눌러서 게시글을 볼 수 있게 id를 붙인다
        post_id = content_agent.linked_post_id(svc.store, n["text"])
        return {**n, "post_id": post_id} if post_id else n

    @app.get("/api/content/{post_id}")
    def content_post(post_id: int, svc: QAService = Depends(service_dep)):
        """승인(게시)된 장학금 소식 (누구나). 승인 전·반려된 것은 404."""
        return content_agent.public_view(svc.store.get_content_post(post_id))

    # 외부 상태 감시(UptimeRobot 등)는 HEAD로 확인하므로 HEAD도 받는다. GET만 받으면 405로 "다운" 판정됨 (12-23)
    @app.api_route("/api/health", methods=["GET", "HEAD"])
    def health(svc: QAService = Depends(service_dep)):
        return {"status": "ok", "chunks": len(svc.index), "generator": svc.generator.name,
                "prompt_version": svc.settings.prompt_version, "verify_answers": svc.settings.verify_answers}

    @app.post("/api/ask", response_model=AskOut,
              responses={s: {"model": ErrorOut} for s in (400, 422, 429, 500)})
    def ask(body: AskIn, request: Request, user: str = Depends(user_dep), svc: QAService = Depends(service_dep)):
        return svc.ask(user, body.question, body.scope, body.school, limit=True, client_ip=client_ip(request),
                       history=[t.model_dump() for t in body.history])

    @app.get("/api/schools")
    def schools(svc: QAService = Depends(service_dep)):
        available = svc.schools()
        contacts = {k: {"office": c.office, "phone": c.phone}
                    for k, c in SCHOOL_CONTACTS.items() if k in available}
        return {"schools": available, "contacts": contacts}

    @app.get("/api/popular")
    def popular(school: str | None = None, limit: int = 5, svc: QAService = Depends(service_dep)):
        """많이 묻는 질문. 개인정보 보호 조건은 QAService.popular_questions 참고."""
        return {"items": svc.popular_questions((school or "").strip()[:40] or None, max(1, min(limit, 10)))}

    @app.post("/api/feedback", status_code=204)
    def feedback(body: FeedbackIn, user: str = Depends(user_dep), svc: QAService = Depends(service_dep)):
        svc.feedback(user, body.log_id, body.rating, body.comment)

    @app.get("/api/documents")
    def list_documents(user: str = Depends(user_dep), svc: QAService = Depends(service_dep)):
        return [
            {"id": d.id, "filename": d.filename, "pages": d.pages, "scope": d.scope, "created_at": d.created_at}
            for d in svc.store.list_documents(user)
        ]

    @app.post("/api/documents", status_code=201)
    async def upload(file: UploadFile = File(...), user: str = Depends(user_dep),
                     svc: QAService = Depends(service_dep)):
        # 제한보다 1바이트 더 읽어 초과 여부만 확인한다 (큰 파일을 메모리에 다 올리지 않음).
        data = await file.read(svc.settings.max_upload_bytes + 1)
        doc = svc.upload(user, file.filename or "upload.pdf", data)
        return {"id": doc.id, "filename": doc.filename, "pages": doc.pages, "scope": doc.scope}

    @app.delete("/api/documents/{doc_id}", status_code=204)
    def delete_document(doc_id: str, user: str = Depends(user_dep), svc: QAService = Depends(service_dep)):
        svc.delete(user, doc_id)

    @app.get("/api/documents/{doc_id}/file")
    def document_file(doc_id: str, user: str = Depends(user_dep), svc: QAService = Depends(service_dep)):
        path, doc = svc.file_path(user, doc_id)
        return FileResponse(path, media_type="application/pdf",
                            headers={"Content-Disposition": "inline"}, filename=doc.filename)

    # 대시보드는 관리자만 본다 (12-21). 관리자 쿠키는 /api/admin 아래로만 보내지므로 주소도 그 아래에 둔다.
    @app.get("/api/admin/stats")
    def stats(_: str = Depends(admin_dep), svc: QAService = Depends(service_dep)):
        return svc.store.stats()

    @app.get("/api/admin/collector")
    def collector_status(_: str = Depends(admin_dep), svc: QAService = Depends(service_dep)):
        """외부 API 수집 현황: 최근 수집 시간·건수·24시간 성공률·오류·모집 중 장학금 (Supabase 전용)."""
        return svc.store.collector_status()

    @app.post("/api/admin/collector/run", status_code=202)
    def collector_run(_: str = Depends(admin_dep), svc: QAService = Depends(service_dep)):
        """지금 다시 수집. DB 함수가 Vault 토큰으로 Edge Function을 부른다 (결과는 잠시 뒤 수집 기록에 나타남)."""
        try:
            request_id = svc.store.request_collect("manual")
        except NotImplementedError as exc:
            raise HTTPException(409, str(exc)) from None
        return {"requested": True, "request_id": request_id}

    # ---------- 콘텐츠 제작 Agent: 장학금 소식 (12-30). 실행·승인 모두 관리자만 ----------
    @app.get("/api/admin/content")
    def content_list(_: str = Depends(admin_dep), svc: QAService = Depends(service_dep)):
        return {"items": svc.store.list_content_posts(10),
                "ai": callable(getattr(svc.generator, "write", None)),
                "limits": {"max_items": content_agent.MAX_ITEMS, "max_ai_calls": content_agent.MAX_AI_CALLS,
                           "max_seconds": content_agent.MAX_SECONDS,
                           "daily_runs": content_agent.DAILY_MANUAL_RUNS},
                "schedule": bool(svc.settings.content_cron_token)}

    @app.post("/api/admin/content/run")
    def content_run(body: ContentRunIn, user: str = Depends(admin_dep), svc: QAService = Depends(service_dep)):
        """한 번 실행: 장학금 조회 → 문안 생성 → 사실 대조 → 승인 대기 저장. 게시는 하지 않는다."""
        try:
            return content_agent.run(svc.store, svc.generator, admin=user, trigger="manual",
                                     prefer=[w[:20] for w in body.prefer])
        except content_agent.AgentLimitError as exc:
            raise RateLimitError(str(exc)) from None

    @app.post("/api/cron/content-agent")
    def content_cron(x_cron_token: str | None = Header(default=None), svc: QAService = Depends(service_dep)):
        """매일 자동 실행 (GitHub Actions). CONTENT_CRON_TOKEN이 없으면 주소 자체가 없는 것처럼 404."""
        import hmac

        expected = svc.settings.content_cron_token
        if not expected:
            raise NotFoundError("Not Found")
        if not x_cron_token or not hmac.compare_digest(x_cron_token.encode(), expected.encode()):
            raise HTTPException(status_code=401, detail="인증 실패")
        return content_agent.daily_run(svc, svc.generator)

    @app.post("/api/admin/content/{post_id}/approve")
    def content_approve(post_id: int, user: str = Depends(admin_dep), svc: QAService = Depends(service_dep)):
        """승인: 배너 문구를 공지 배너에 반영 (사람 승인 없이는 학생에게 보이지 않음)."""
        return content_agent.approve(svc, post_id, user)

    @app.post("/api/admin/content/{post_id}/reject")
    def content_reject(post_id: int, body: ContentRejectIn, user: str = Depends(admin_dep),
                       svc: QAService = Depends(service_dep)):
        return content_agent.reject(svc, post_id, user, body.note)

    @app.get("/api/admin/logs")
    def recent_logs(limit: int = 30, _: str = Depends(admin_dep), svc: QAService = Depends(service_dep)):
        """대시보드 '최근 질문과 답변'. 사용자 ID는 빼고, 긴 숫자·이메일은 가려서 보낸다."""
        return {"items": svc.recent_logs(max(1, min(limit, 100)))}

    if WEB_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")

        @app.get("/", include_in_schema=False)
        def index():
            return FileResponse(Path(WEB_DIR) / "index.html")

    return app


app = create_app()
