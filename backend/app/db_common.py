"""두 저장소(store.py = SQLite, pg_store.py = Supabase PostgreSQL)가 같이 쓰는 것.

[DB 코드 지도]
    db_common.py   ← 지금 파일. 공통 값·결과 모양·'저장소가 갖춰야 할 메서드 목록'(StoreAPI)
    store.py       ← SQLite (로컬 개발·테스트). open_store()도 여기 있음
    pg_store.py    ← Supabase PostgreSQL (배포). store.py와 메서드 이름·입출력이 같음
    database/supabase_schema.sql ← Supabase에 만드는 테이블 (SQLite 표는 store.py의 SCHEMA)

[새 기능에 DB가 필요할 때]
    1. StoreAPI(아래)에 메서드를 한 줄 추가한다.
    2. store.py와 pg_store.py에 같은 이름으로 만든다. 결과 모양(dict 등)은 이 파일의 함수로 맞춘다.
    3. 새 테이블·열이면 store.py의 SCHEMA와 database/supabase_schema.sql을 둘 다 고친다.
    4. tests/test_db_common.py가 두 저장소에 빠진 메서드가 없는지 확인한다.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Protocol

from .pdf_loader import Chunk
from .retriever import IndexedChunk

SCHOOL_OWNER = "school"  # 학교 기본 자료의 소유자 값 (사용자 자료는 브라우저의 익명 사용자 ID)


def now_iso() -> str:
    """DB에 넣거나 화면에 보내는 시각 (UTC, 초 단위)."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass(frozen=True)
class DocumentRow:
    id: str
    owner_id: str
    scope: str          # 'school' 또는 'user'
    filename: str
    pages: int
    created_at: str


def log_dict(log_id, created_at, school, question, answer, mode, found, latency_ms, sources, up, down, comments,
             scope=None) -> dict:
    """recent_logs 한 줄 (대시보드 '최근 질문과 답변').

    scope와 근거 document_id는 서비스가 '개인 자료 답변'을 가리는 데만 쓰고, 화면에 보내기 전에 지운다.
    """
    return {
        "id": log_id, "created_at": created_at, "school": school, "question": question, "answer": answer or "",
        "mode": mode or ("grounded" if found else "not_found"), "latency_ms": latency_ms, "scope": scope,
        "sources": [{"file": x.get("file"), "page": x.get("page"), "document_id": x.get("document_id")}
                    for x in (sources or [])],
        "feedback": {"up": int(up), "down": int(down), "comments": comments},
    }


def p95_position(total: int) -> int:
    """응답 시간을 정렬했을 때 p95로 쓰는 위치 (두 저장소가 같은 규칙을 쓰도록)."""
    return min(total - 1, int(total * 0.95)) if total else 0


def stats_dict(*, total, found, general, errors, avg_ms, p95, fb_total, fb_up, daily, by_version) -> dict:
    """대시보드 지표 결과 모양. 질문 원문은 넣지 않는다.

    daily: [(날짜 'YYYY-MM-DD', 질문 수)], by_version: [(프롬프트 버전, 질문 수, 답변 성공률, 평균 응답 ms)]
    """
    rate = lambda n: round(n / total, 3) if total else None  # noqa: E731
    return {
        "questions": total,
        "found_rate": rate(found),
        # 일반 대화 답변(인사·상담 안내 등)은 '찾지 못함'으로 세지 않는다
        "not_found_rate": round(1 - (found + general) / total, 3) if total else None,
        "general_rate": rate(general),
        "error_rate": rate(errors),
        "avg_latency_ms": round(float(avg_ms)),
        "p95_latency_ms": p95,
        "feedback_count": fb_total,
        "helpful_rate": round(fb_up / fb_total, 3) if fb_total else None,
        "daily": [{"date": d, "questions": n} for d, n in daily],
        "by_prompt_version": [
            {"prompt_version": v, "questions": n, "found_rate": round(float(fr), 3), "avg_latency_ms": round(float(ms))}
            for v, n, fr, ms in by_version
        ],
        "updated_at": now_iso(),
    }


CONTENT_STATUSES = ("pending", "published", "rejected", "skipped", "failed")


def content_post_dict(post_id, created_at, created_by, trigger, status, mode, item_count, payload_json, trace_json,
                      decided_at, decided_by, decision_note) -> dict:
    """콘텐츠 제작 Agent 결과 한 줄 (관리자 화면 '장학금 소식 Agent'). 두 저장소가 같은 모양을 돌려준다."""
    import json as _json

    iso = lambda v: v.isoformat(timespec="seconds") if hasattr(v, "isoformat") else v  # noqa: E731
    return {
        "id": post_id, "created_at": iso(created_at), "created_by": created_by, "trigger": trigger,
        "status": status, "mode": mode, "item_count": int(item_count or 0),
        "payload": _json.loads(payload_json or "{}"), "trace": _json.loads(trace_json or "[]"),
        "decided_at": iso(decided_at), "decided_by": decided_by, "decision_note": decision_note,
    }


class StoreAPI(Protocol):
    """저장소가 갖춰야 할 메서드 목록. service.py는 이것만 쓴다 (SQLite인지 PostgreSQL인지 모름)."""

    # 문서 (학교 기본 자료 + 사용자가 올린 PDF)
    def find_document_by_hash(self, owner_id: str, sha256: str) -> DocumentRow | None: ...
    def add_document(self, owner_id: str, scope: str, filename: str, pages: int,
                     sha256: str, chunks: list[Chunk]) -> DocumentRow: ...
    def get_document(self, doc_id: str) -> DocumentRow | None: ...
    def list_documents(self, owner_id: str) -> list[DocumentRow]: ...
    def count_user_documents(self, owner_id: str) -> int: ...
    def school_documents(self) -> list[tuple[str, str, str]]: ...
    def delete_school_document(self, doc_id: str) -> bool: ...
    def delete_document(self, doc_id: str, owner_id: str) -> bool: ...
    def all_chunks(self) -> list[IndexedChunk]: ...

    # 질문 기록·피드백
    def add_log(self, *, owner_id: str, scope: str, user_input: str, ai_output: str, found: bool,
                sources: list[dict], latency_ms: int, prompt_version: str, generator: str,
                verified: bool | None, error: str | None, answer_mode: str | None = None,
                school: str | None = None) -> int: ...
    def recent_questions(self, days: int = 30, limit: int = 5000) -> list[tuple[str, str, str | None]]: ...
    def count_questions_since(self, since: datetime, owner_id: str | None = None) -> int: ...
    def log_owner(self, log_id: int) -> str | None: ...
    def upsert_feedback(self, log_id: int, owner_id: str, rating: int, comment: str | None) -> None: ...

    # 관리자·대시보드
    def get_setting(self, key: str) -> str | None: ...
    def set_setting(self, key: str, value: str, updated_by: str | None = None) -> None: ...
    def delete_log(self, log_id: int) -> bool: ...
    def recent_logs(self, limit: int = 30) -> list[dict]: ...
    def stats(self, days: int = 7) -> dict: ...

    # 콘텐츠 제작 Agent (장학금 소식, 12-30). 결과 모양: content_post_dict
    def add_content_post(self, *, created_by: str, trigger: str, status: str, mode: str, item_count: int,
                         payload: dict, trace: list[dict]) -> int: ...
    def list_content_posts(self, limit: int = 10) -> list[dict]: ...
    def get_content_post(self, post_id: int) -> dict | None: ...
    def decide_content_post(self, post_id: int, status: str, decided_by: str, note: str | None) -> bool: ...
    def count_content_runs_since(self, since: datetime, trigger: str | None = None) -> int: ...

    def close(self) -> None: ...


STORE_METHODS = tuple(name for name in StoreAPI.__dict__ if not name.startswith("_"))
