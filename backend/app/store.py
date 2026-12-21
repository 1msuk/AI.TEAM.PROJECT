"""SQLite 저장소 (로컬 개발·평가용).

테이블 구조는 database/supabase_schema.sql과 같은 이름·열을 쓴다.
배포용 PostgreSQL(Supabase) 저장소는 pg_store.py에 같은 메서드로 있다.
어느 쪽을 쓸지는 open_store()가 DB_BACKEND 설정을 보고 고른다.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .pdf_loader import Chunk
from .retriever import IndexedChunk

SCHOOL_OWNER = "school"  # 학교 기본 자료의 소유자 값

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS documents (
    id          TEXT PRIMARY KEY,
    owner_id    TEXT NOT NULL,
    scope       TEXT NOT NULL CHECK (scope IN ('school', 'user')),
    filename    TEXT NOT NULL,
    pages       INTEGER NOT NULL,
    sha256      TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    UNIQUE (owner_id, sha256)
);
CREATE INDEX IF NOT EXISTS idx_documents_owner ON documents (owner_id);

CREATE TABLE IF NOT EXISTS chunks (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    document_id  TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    page         INTEGER NOT NULL,
    chunk_index  INTEGER NOT NULL,
    content      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_chunks_document ON chunks (document_id);

CREATE TABLE IF NOT EXISTS chat_logs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at      TEXT NOT NULL,
    owner_id        TEXT NOT NULL,
    scope           TEXT NOT NULL,
    user_input      TEXT NOT NULL,
    ai_output       TEXT,
    found           INTEGER NOT NULL,
    sources_json    TEXT NOT NULL DEFAULT '[]',
    latency_ms      INTEGER NOT NULL,
    prompt_version  TEXT NOT NULL,
    generator       TEXT NOT NULL,
    verified        INTEGER,
    error           TEXT,
    answer_mode     TEXT,
    school          TEXT
);
CREATE INDEX IF NOT EXISTS idx_chat_logs_created_at ON chat_logs (created_at);
CREATE INDEX IF NOT EXISTS idx_chat_logs_prompt_version ON chat_logs (prompt_version);

CREATE TABLE IF NOT EXISTS app_settings (   -- 관리자 화면에서 바꾸는 값 (공지 배너, 하루 질문 제한)
    key         TEXT PRIMARY KEY,
    value       TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    updated_by  TEXT
);

CREATE TABLE IF NOT EXISTS feedback (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    log_id      INTEGER NOT NULL REFERENCES chat_logs(id) ON DELETE CASCADE,
    owner_id    TEXT NOT NULL,
    rating      INTEGER NOT NULL CHECK (rating IN (1, -1)),
    comment     TEXT,
    created_at  TEXT NOT NULL,
    UNIQUE (log_id, owner_id)
);
CREATE INDEX IF NOT EXISTS idx_feedback_log_id ON feedback (log_id);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _log_dict(log_id, created_at, school, question, answer, mode, found, latency_ms, sources, up, down, comments,
              scope=None) -> dict:
    """recent_logs 한 줄 (SQLite·PostgreSQL 공통 형식).

    scope와 근거 document_id는 서비스가 '개인 자료 답변'을 가리는 데만 쓰고, 화면에 보내기 전에 지운다.
    """
    return {
        "id": log_id, "created_at": created_at, "school": school, "question": question, "answer": answer or "",
        "mode": mode or ("grounded" if found else "not_found"), "latency_ms": latency_ms, "scope": scope,
        "sources": [{"file": x.get("file"), "page": x.get("page"), "document_id": x.get("document_id")}
                    for x in (sources or [])],
        "feedback": {"up": int(up), "down": int(down), "comments": comments},
    }


@dataclass(frozen=True)
class DocumentRow:
    id: str
    owner_id: str
    scope: str
    filename: str
    pages: int
    created_at: str


class Store:
    def __init__(self, db_path: Path) -> None:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(SCHEMA)
        self._migrate()

    def _migrate(self) -> None:
        """예전에 만든 var/app.db에 없는 열을 추가한다 (CREATE TABLE IF NOT EXISTS는 열을 늘리지 않음)."""
        cols = {r[1] for r in self._conn.execute("PRAGMA table_info(chat_logs)")}
        for col in ("answer_mode", "school"):
            if col not in cols:
                with self._conn:
                    self._conn.execute(f"ALTER TABLE chat_logs ADD COLUMN {col} TEXT")
        # school 열이 생긴 뒤에 만든다 (예전 DB에서는 SCHEMA 실행 시점에 열이 없음)
        with self._conn:
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_chat_logs_school_mode ON chat_logs (school, answer_mode, created_at)")

    def close(self) -> None:
        self._conn.close()

    # ---------- 문서 ----------
    def find_document_by_hash(self, owner_id: str, sha256: str) -> DocumentRow | None:
        row = self._conn.execute(
            "SELECT * FROM documents WHERE owner_id = ? AND sha256 = ?", (owner_id, sha256)
        ).fetchone()
        return self._doc(row) if row else None

    def add_document(self, owner_id: str, scope: str, filename: str, pages: int,
                     sha256: str, chunks: list[Chunk]) -> DocumentRow:
        doc_id = str(uuid.uuid4())
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO documents (id, owner_id, scope, filename, pages, sha256, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (doc_id, owner_id, scope, filename, pages, sha256, _now()),
            )
            self._conn.executemany(
                "INSERT INTO chunks (document_id, page, chunk_index, content) VALUES (?, ?, ?, ?)",
                [(doc_id, c.page, c.index, c.text) for c in chunks],
            )
        doc = self.get_document(doc_id)
        assert doc is not None
        return doc

    def get_document(self, doc_id: str) -> DocumentRow | None:
        row = self._conn.execute("SELECT * FROM documents WHERE id = ?", (doc_id,)).fetchone()
        return self._doc(row) if row else None

    def list_documents(self, owner_id: str) -> list[DocumentRow]:
        rows = self._conn.execute(
            "SELECT * FROM documents WHERE owner_id IN (?, ?) ORDER BY scope, created_at DESC",
            (SCHOOL_OWNER, owner_id),
        ).fetchall()
        return [self._doc(r) for r in rows]

    def count_user_documents(self, owner_id: str) -> int:
        return self._conn.execute(
            "SELECT COUNT(*) FROM documents WHERE owner_id = ? AND scope = 'user'", (owner_id,)
        ).fetchone()[0]

    def school_documents(self) -> list[tuple[str, str, str]]:
        """학교 기본 자료의 (id, 파일명, sha256) 목록. 폴더와 맞출 때 쓴다."""
        rows = self._conn.execute(
            "SELECT id, filename, sha256 FROM documents WHERE owner_id = ? AND scope = 'school'", (SCHOOL_OWNER,)
        ).fetchall()
        return [(r[0], r[1], r[2]) for r in rows]

    def delete_school_document(self, doc_id: str) -> bool:
        """학교 기본 자료 한 건과 그 조각을 지운다 (폴더에서 빠지거나 내용이 바뀐 자료)."""
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM chunks WHERE document_id = ?", (doc_id,))
            cur = self._conn.execute(
                "DELETE FROM documents WHERE id = ? AND owner_id = ? AND scope = 'school'", (doc_id, SCHOOL_OWNER)
            )
        return cur.rowcount > 0

    def delete_document(self, doc_id: str, owner_id: str) -> bool:
        with self._lock, self._conn:
            cur = self._conn.execute(
                "DELETE FROM documents WHERE id = ? AND owner_id = ? AND scope = 'user'", (doc_id, owner_id)
            )
        return cur.rowcount > 0

    def all_chunks(self) -> list[IndexedChunk]:
        rows = self._conn.execute(
            "SELECT c.id, c.document_id, d.filename, c.page, c.content"
            " FROM chunks c JOIN documents d ON d.id = c.document_id ORDER BY c.id"
        ).fetchall()
        return [IndexedChunk(r[0], r[1], r[2], r[3], r[4]) for r in rows]

    # ---------- 로그·피드백 ----------
    def add_log(self, *, owner_id: str, scope: str, user_input: str, ai_output: str, found: bool,
                sources: list[dict], latency_ms: int, prompt_version: str, generator: str,
                verified: bool | None, error: str | None, answer_mode: str | None = None,
                school: str | None = None) -> int:
        with self._lock, self._conn:
            cur = self._conn.execute(
                "INSERT INTO chat_logs (created_at, owner_id, scope, user_input, ai_output, found, sources_json,"
                " latency_ms, prompt_version, generator, verified, error, answer_mode, school)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (_now(), owner_id, scope, user_input, ai_output, int(found),
                 json.dumps(sources, ensure_ascii=False), latency_ms, prompt_version, generator,
                 None if verified is None else int(verified), error, answer_mode, school),
            )
        return int(cur.lastrowid)

    def recent_questions(self, days: int = 30, limit: int = 5000) -> list[tuple[str, str, str | None]]:
        """많이 묻는 질문 집계용: 최근 자료 근거 답변의 (사용자, 질문, 학교). 집계는 service.popular_questions가 한다."""
        since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
        rows = self._conn.execute(
            "SELECT owner_id, user_input, school FROM chat_logs"
            " WHERE answer_mode = 'grounded' AND scope <> 'mine' AND created_at >= ? ORDER BY id DESC LIMIT ?", (since, limit)
        ).fetchall()
        return [(r[0], r[1], r[2]) for r in rows]

    def count_questions_since(self, since: datetime, owner_id: str | None = None) -> int:
        """하루 질문 제한용: since 이후 질문 수 (상담·표현 안내처럼 AI를 부르지 않은 답은 빼고)."""
        sql = ("SELECT COUNT(*) FROM chat_logs WHERE created_at >= ?"
               " AND COALESCE(answer_mode, '') NOT IN ('crisis', 'moderated')")
        params: list = [since.astimezone(timezone.utc).isoformat(timespec="seconds")]
        if owner_id is not None:
            sql += " AND owner_id = ?"
            params.append(owner_id)
        return int(self._conn.execute(sql, params).fetchone()[0])

    def log_owner(self, log_id: int) -> str | None:
        row = self._conn.execute("SELECT owner_id FROM chat_logs WHERE id = ?", (log_id,)).fetchone()
        return row[0] if row else None

    # ---------- 관리자 ----------
    def get_setting(self, key: str) -> str | None:
        row = self._conn.execute("SELECT value FROM app_settings WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def set_setting(self, key: str, value: str, updated_by: str | None = None) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO app_settings (key, value, updated_at, updated_by) VALUES (?, ?, ?, ?)"
                " ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at,"
                " updated_by = excluded.updated_by", (key, value, _now(), updated_by))
            self._conn.commit()

    def delete_log(self, log_id: int) -> bool:
        """질문 기록 하나와 그 피드백을 지운다 (관리자: 부적절한 질문 정리)."""
        with self._lock:
            self._conn.execute("DELETE FROM feedback WHERE log_id = ?", (log_id,))
            cur = self._conn.execute("DELETE FROM chat_logs WHERE id = ?", (log_id,))
            self._conn.commit()
            return cur.rowcount > 0

    def upsert_feedback(self, log_id: int, owner_id: str, rating: int, comment: str | None) -> None:
        """같은 답변에 다시 누르면 마지막 선택으로 바꾼다 (중복 클릭 정책)."""
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO feedback (log_id, owner_id, rating, comment, created_at) VALUES (?,?,?,?,?)"
                " ON CONFLICT(log_id, owner_id) DO UPDATE SET rating = excluded.rating,"
                " comment = excluded.comment, created_at = excluded.created_at",
                (log_id, owner_id, rating, comment, _now()),
            )

    def recent_logs(self, limit: int = 30) -> list[dict]:
        """대시보드 '최근 질문과 답변' 목록: 질문·답변·답변 유형·근거·피드백(좋아요/아쉬움 수, 의견). 사용자 ID는 내보내지 않는다."""
        rows = self._conn.execute(
            "SELECT l.id, l.created_at, l.school, l.user_input, l.ai_output, l.answer_mode, l.found,"
            " l.latency_ms, l.sources_json, l.scope,"
            " COALESCE(SUM(CASE WHEN f.rating = 1 THEN 1 ELSE 0 END), 0),"
            " COALESCE(SUM(CASE WHEN f.rating = -1 THEN 1 ELSE 0 END), 0),"
            " GROUP_CONCAT(CASE WHEN f.comment IS NOT NULL AND f.comment <> '' THEN f.comment END, '\u001f')"
            " FROM chat_logs l LEFT JOIN feedback f ON f.log_id = l.id"
            " GROUP BY l.id ORDER BY l.id DESC LIMIT ?", (limit,)
        ).fetchall()
        return [_log_dict(r[0], r[1], r[2], r[3], r[4], r[5], bool(r[6]), r[7], json.loads(r[8] or "[]"),
                          r[10], r[11], [c for c in (r[12] or "").split("\u001f") if c], scope=r[9]) for r in rows]

    def stats(self, days: int = 7) -> dict:
        """대시보드 지표. 질문 원문은 내보내지 않고 집계 값만 반환한다."""
        c = self._conn
        total, found, avg_ms = c.execute(
            "SELECT COUNT(*), COALESCE(SUM(found), 0), COALESCE(AVG(latency_ms), 0) FROM chat_logs"
        ).fetchone()
        errors = c.execute("SELECT COUNT(*) FROM chat_logs WHERE error IS NOT NULL").fetchone()[0]
        general = c.execute("SELECT COUNT(*) FROM chat_logs WHERE answer_mode IN ('general', 'crisis', 'moderated')").fetchone()[0]
        latencies = [r[0] for r in c.execute("SELECT latency_ms FROM chat_logs ORDER BY latency_ms")]
        p95 = latencies[min(len(latencies) - 1, int(len(latencies) * 0.95))] if latencies else 0
        fb_total, fb_up = c.execute(
            "SELECT COUNT(*), COALESCE(SUM(CASE WHEN rating = 1 THEN 1 ELSE 0 END), 0) FROM feedback"
        ).fetchone()
        since = (datetime.now(timezone.utc) - timedelta(days=days - 1)).date().isoformat()
        daily = [
            {"date": r[0], "questions": r[1]}
            for r in c.execute(
                "SELECT substr(created_at, 1, 10) AS d, COUNT(*) FROM chat_logs"
                " WHERE substr(created_at, 1, 10) >= ? GROUP BY d ORDER BY d", (since,)
            )
        ]
        by_version = [
            {"prompt_version": r[0], "questions": r[1], "found_rate": round(r[2], 3), "avg_latency_ms": round(r[3])}
            for r in c.execute(
                "SELECT prompt_version, COUNT(*), AVG(found), AVG(latency_ms) FROM chat_logs"
                " GROUP BY prompt_version ORDER BY prompt_version"
            )
        ]
        return {
            "questions": total,
            "found_rate": round(found / total, 3) if total else None,
            # 일반 대화 답변은 '찾지 못함'으로 세지 않는다
            "not_found_rate": round(1 - (found + general) / total, 3) if total else None,
            "general_rate": round(general / total, 3) if total else None,
            "error_rate": round(errors / total, 3) if total else None,
            "avg_latency_ms": round(avg_ms),
            "p95_latency_ms": p95,
            "feedback_count": fb_total,
            "helpful_rate": round(fb_up / fb_total, 3) if fb_total else None,
            "daily": daily,
            "by_prompt_version": by_version,
            "updated_at": _now(),
        }

    @staticmethod
    def _doc(row: sqlite3.Row) -> DocumentRow:
        return DocumentRow(row["id"], row["owner_id"], row["scope"], row["filename"], row["pages"], row["created_at"])


POSTGRES_BACKENDS = {"supabase", "postgres", "postgresql"}


def open_store(settings):  # settings: config.Settings → Store 또는 PgStore
    """DB_BACKEND 값에 맞는 저장소를 연다. 기본값은 sqlite."""
    if settings.db_backend == "sqlite":
        return Store(settings.db_path)
    if settings.db_backend in POSTGRES_BACKENDS:
        from .pg_store import PgStore  # psycopg는 이 경로에서만 필요하다

        return PgStore(settings.database_url or "")
    raise ValueError(f"지원하지 않는 DB_BACKEND: {settings.db_backend} (sqlite 또는 supabase)")
