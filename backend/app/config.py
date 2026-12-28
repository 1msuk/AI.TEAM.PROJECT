"""환경변수 기반 설정.

비밀 값(API 키 등)은 코드에 쓰지 않고 .env 또는 배포 플랫폼의 환경변수로만 받는다.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

try:  # .env 파일이 있으면 읽는다. 배포 환경에서는 플랫폼 환경변수를 쓴다.
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:  # python-dotenv가 없어도 동작해야 한다.
    pass

ROOT_DIR = Path(__file__).resolve().parents[2]


def _resolve(path: str) -> Path:
    p = Path(path)
    return p if p.is_absolute() else ROOT_DIR / p


def _env_bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int) -> int:
    value = os.getenv(name)
    try:
        return int(value) if value else default
    except ValueError as exc:
        raise ValueError(f"환경변수 {name}은 정수여야 합니다: {value!r}") from exc


def _env_float(name: str, default: float) -> float:
    value = os.getenv(name)
    try:
        return float(value) if value else default
    except ValueError as exc:
        raise ValueError(f"환경변수 {name}은 숫자여야 합니다: {value!r}") from exc


def _default_school_dir() -> str:
    real = ROOT_DIR / "data" / "schools"
    return str(real if any(real.glob("*.pdf")) else ROOT_DIR / "data" / "sample_school")


@dataclass(frozen=True)
class Settings:
    """서비스 전체 설정. 테스트에서는 필요한 값만 바꿔 새로 만든다."""

    # 저장소: sqlite(로컬 파일, 키 불필요) 또는 supabase(=postgres, 배포용. DATABASE_URL 필요)
    db_backend: str = field(default_factory=lambda: (os.getenv("DB_BACKEND") or "sqlite").strip().lower())
    db_path: Path = field(default_factory=lambda: _resolve(os.getenv("DB_PATH") or str(ROOT_DIR / "var" / "app.db")))
    database_url: str | None = field(default_factory=lambda: os.getenv("DATABASE_URL") or None)
    upload_dir: Path = field(default_factory=lambda: _resolve(os.getenv("UPLOAD_DIR") or str(ROOT_DIR / "var" / "uploads")))
    # 비워 두면 실제 대학 자료(data/schools)를, 그 폴더가 없으면 가상 자료(data/sample_school)를 쓴다.
    # 상대 경로는 저장소 최상위 기준이다. 테스트와 평가는 가상 자료를 명시해서 쓴다.
    school_data_dir: Path | None = field(default_factory=lambda: _resolve(os.getenv("SCHOOL_DATA_DIR") or _default_school_dir()))
    prompts_dir: Path = field(default_factory=lambda: ROOT_DIR / "prompts")
    prompt_version: str = field(default_factory=lambda: os.getenv("PROMPT_VERSION") or "v1")

    # AI 호출 설정. LLM_PROVIDER=none 이면 키 없이 근거 문장 추출 방식으로 동작한다.
    llm_provider: str = field(default_factory=lambda: (os.getenv("LLM_PROVIDER") or "none").lower())
    anthropic_api_key: str | None = field(default_factory=lambda: os.getenv("ANTHROPIC_API_KEY") or None)
    anthropic_model: str = field(default_factory=lambda: os.getenv("ANTHROPIC_MODEL") or "claude-sonnet-5-5")
    gemini_api_key: str | None = field(default_factory=lambda: os.getenv("GEMINI_API_KEY") or None)
    gemini_model: str = field(default_factory=lambda: os.getenv("GEMINI_MODEL") or "gemini-3.5-flash-lite")
    # 생각 수준: low(기본, 빠름) / medium / high. 빈 값이면 모델 기본값(동적, 느릴 수 있음)
    gemini_thinking_level: str | None = field(
        default_factory=lambda: os.getenv("GEMINI_THINKING_LEVEL", "low").strip() or None)
    # 프롬프트 v2의 일반 대화 허용. 켜 두면 관련 자료가 없어도 AI를 불러 인사·소개·일반 질문에 답하게 한다.
    # 학교 사실은 여전히 자료 근거로만 답한다 (프롬프트 제약). 근거 인용 방식(none)에서는 효과 없음.
    general_chat: bool = field(default_factory=lambda: _env_bool("GENERAL_CHAT", True))
    llm_timeout_s: float = field(default_factory=lambda: _env_float("LLM_TIMEOUT_S", 20.0))

    # 입력 제한 (교재 Day 3·7: 길이 제한은 화면과 서버 양쪽에서 확인)
    max_question_chars: int = field(default_factory=lambda: _env_int("MAX_QUESTION_CHARS", 300))
    max_upload_mb: int = field(default_factory=lambda: _env_int("MAX_UPLOAD_MB", 10))
    max_pages: int = field(default_factory=lambda: _env_int("MAX_PAGES", 30))
    max_files_per_user: int = field(default_factory=lambda: _env_int("MAX_FILES_PER_USER", 5))

    # 하루 질문 제한 (한국 시간 자정에 초기화). Gemini 무료 한도와 비용을 지키기 위한 값이다.
    # 0이면 제한 없음. 상담 안내·표현 안내 답변은 세지 않는다. 화면(API·Streamlit)에서만 적용하고
    # 평가 도구(tools/evaluate.py)에는 적용하지 않는다.
    daily_question_limit: int = field(default_factory=lambda: _env_int("DAILY_QUESTION_LIMIT", 10))  # 사용자 1명
    daily_ip_limit: int = field(default_factory=lambda: _env_int("DAILY_IP_LIMIT", 50))              # 같은 IP
    daily_total_limit: int = field(default_factory=lambda: _env_int("DAILY_TOTAL_LIMIT", 300))       # 서비스 전체
    # 위 세 값은 관리자 화면에서 바꾸면 DB(app_settings)의 값이 우선한다.

    # 카카오맵 JavaScript 키. 브라우저로 보내는 키라 비밀이 아니지만, 카카오디벨로퍼스에 등록한 주소에서만 동작한다.
    # REST API 키나 어드민 키를 넣으면 안 된다. 비어 있으면 지도 대신 카카오맵 링크만 보여 준다.
    kakao_js_key: str = field(default_factory=lambda: (os.getenv("KAKAO_JS_KEY") or "").strip())

    # 관리자 계정 (admin.py 참고). ADMIN_USERS가 비어 있으면 관리자 기능이 꺼진다.
    admin_users: str = field(default_factory=lambda: os.getenv("ADMIN_USERS", ""))
    admin_secret: str | None = field(default_factory=lambda: os.getenv("ADMIN_SECRET") or None)

    # 검색 설정 (Day 10 실험에서 조정할 값)
    chunk_chars: int = field(default_factory=lambda: _env_int("CHUNK_CHARS", 400))
    top_k: int = field(default_factory=lambda: _env_int("TOP_K", 3))
    min_coverage: float = field(default_factory=lambda: _env_float("MIN_COVERAGE", 0.45))
    # AI 생성기(gemini, anthropic)용 기준. AI는 자료를 읽고 관련 없으면 스스로 NOT_FOUND라고 하므로
    # 후보를 넉넉히 넘긴다. 오타·개인 상황("내 성적이 4.3인데")이 섞인 질문도 자료를 받을 수 있게 한다.
    # 0이면 점수로 자르지 않고 상위 TOP_K_LLM개를 모두 넘긴다 (2026-12-16: 구어체·동의어 질문에서
    # 정답 쪽이 0.05점으로 걸러진 사례). 관련 여부는 AI가 판단하고, 근거 없는 숫자는 서버가 막는다.
    min_coverage_llm: float = field(default_factory=lambda: _env_float("MIN_COVERAGE_LLM", 0.0))
    top_k_llm: int = field(default_factory=lambda: _env_int("TOP_K_LLM", 5))
    # 내 자료 "요약해줘": 검색 대신 올린 파일의 앞쪽 몇 쪽을 통째로 AI에게 넘긴다 (업로드 한도 30쪽)
    summary_pages: int = field(default_factory=lambda: _env_int("SUMMARY_PAGES", 6))

    # Day 10 실험: 답변 검증 단계 켜기
    verify_answers: bool = field(default_factory=lambda: _env_bool("VERIFY_ANSWERS", False))
    # 많이 묻는 질문: 서로 다른 사용자 몇 명 이상이 물은 질문만 화면에 보여 준다 (한 사람의 반복·장난 질문 차단).
    popular_min_users: int = field(default_factory=lambda: _env_int("POPULAR_MIN_USERS", 2))
    popular_days: int = field(default_factory=lambda: _env_int("POPULAR_DAYS", 30))
    not_found_contact: str = field(
        default_factory=lambda: os.getenv("NOT_FOUND_CONTACT") or "학사지원팀 등 담당 부서에 문의해 주세요."
    )

    @property
    def max_upload_bytes(self) -> int:
        return self.max_upload_mb * 1024 * 1024


def load_settings() -> Settings:
    return Settings()
