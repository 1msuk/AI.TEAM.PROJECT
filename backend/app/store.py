"""SQLite 저장소 (로컬 개발·테스트용).

- 테이블 구조는 database/supabase_schema.sql과 같은 이름·열을 쓴다.
- 배포용 PostgreSQL(Supabase) 저장소는 pg_store.py에 같은 메서드로 있다.
- 공통 값·결과 모양·메서드 목록은 db_common.py에 있다 (DB 코드 지도도 거기).
- 어느 쪽을 쓸지는 맨 아래 open_store()가 DB_BACKEND 설정을 보고 고른다.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .db_common import SCHOOL_OWNER, DocumentRow, content_post_dict, log_dict, now_iso, p95_position, stats_dict
from .pdf_loader import Chunk
from .retriever import IndexedChunk

__all__ = ["SCHOOL_OWNER", "DocumentRow", "Store", "open_store"]

# 예전 이름 (다른 파일이 아직 이 이름으로 가져올 수 있어 남겨 둔다)
_now = now_iso
_log_dict = log_dict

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

CREATE TABLE IF NOT EXISTS content_posts (   -- 콘텐츠 제작 Agent 결과 (장학금 소식, 관리자 승인 후 게시)
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at     TEXT NOT NULL,
    created_by     TEXT NOT NULL,
    trigger        TEXT NOT NULL,
    status         TEXT NOT NULL CHECK (status IN ('pending', 'published', 'rejected', 'skipped', 'failed')),
    mode           TEXT NOT NULL,
    item_count     INTEGER NOT NULL DEFAULT 0,
    payload_json   TEXT NOT NULL DEFAULT '{}',
    trace_json     TEXT NOT NULL DEFAULT '[]',
    decided_at     TEXT,
    decided_by     TEXT,
    decision_note  TEXT
);
CREATE INDEX IF NOT EXISTS idx_content_posts_created_at ON content_posts (created_at);
"""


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

    # ---------- 작은 도우미 (SQL 한 줄 실행) ----------
    def _one(self, sql: str, params=()):
        return self._conn.execute(sql, params).fetchone()

    def _all(self, sql: str, params=()) -> list:
        return self._conn.execute(sql, params).fetchall()

    def _write(self, sql: str, params=()) -> sqlite3.Cursor:
        """쓰기 한 번 (잠금 + 커밋)."""
        with self._lock, self._conn:
            return self._conn.execute(sql, params)

    # ---------- 문서 ----------
    def find_document_by_hash(self, owner_id: str, sha256: str) -> DocumentRow | None:
        row = self._one("SELECT * FROM documents WHERE owner_id = ? AND sha256 = ?", (owner_id, sha256))
        return self._doc(row) if row else None

    def add_document(self, owner_id: str, scope: str, filename: str, pages: int,
                     sha256: str, chunks: list[Chunk]) -> DocumentRow:
        doc_id = str(uuid.uuid4())
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO documents (id, owner_id, scope, filename, pages, sha256, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (doc_id, owner_id, scope, filename, pages, sha256, now_iso()),
            )
            self._conn.executemany(
                "INSERT INTO chunks (document_id, page, chunk_index, content) VALUES (?, ?, ?, ?)",
                [(doc_id, c.page, c.index, c.text) for c in chunks],
            )
        doc = self.get_document(doc_id)
        assert doc is not None
        return doc

    def get_document(self, doc_id: str) -> DocumentRow | None:
        row = self._one("SELECT * FROM documents WHERE id = ?", (doc_id,))
        return self._doc(row) if row else None

    def list_documents(self, owner_id: str) -> list[DocumentRow]:
        rows = self._all("SELECT * FROM documents WHERE owner_id IN (?, ?) ORDER BY scope, created_at DESC",
                         (SCHOOL_OWNER, owner_id))
        return [self._doc(r) for r in rows]

    def count_user_documents(self, owner_id: str) -> int:
        return self._one("SELECT COUNT(*) FROM documents WHERE owner_id = ? AND scope = 'user'", (owner_id,))[0]

    def school_documents(self) -> list[tuple[str, str, str]]:
        """학교 기본 자료의 (id, 파일명, sha256) 목록. 폴더와 맞출 때 쓴다."""
        rows = self._all("SELECT id, filename, sha256 FROM documents WHERE owner_id = ? AND scope = 'school'",
                         (SCHOOL_OWNER,))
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
        cur = self._write("DELETE FROM documents WHERE id = ? AND owner_id = ? AND scope = 'user'", (doc_id, owner_id))
        return cur.rowcount > 0

    def all_chunks(self) -> list[IndexedChunk]:
        rows = self._all("SELECT c.id, c.document_id, d.filename, c.page, c.content"
                         " FROM chunks c JOIN documents d ON d.id = c.document_id ORDER BY c.id")
        return [IndexedChunk(r[0], r[1], r[2], r[3], r[4]) for r in rows]

    # ---------- 로그·피드백 ----------
    def add_log(self, *, owner_id: str, scope: str, user_input: str, ai_output: str, found: bool,
                sources: list[dict], latency_ms: int, prompt_version: str, generator: str,
                verified: bool | None, error: str | None, answer_mode: str | None = None,
                school: str | None = None) -> int:
        cur = self._write(
            "INSERT INTO chat_logs (created_at, owner_id, scope, user_input, ai_output, found, sources_json,"
            " latency_ms, prompt_version, generator, verified, error, answer_mode, school)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (now_iso(), owner_id, scope, user_input, ai_output, int(found),
             json.dumps(sources, ensure_ascii=False), latency_ms, prompt_version, generator,
             None if verified is None else int(verified), error, answer_mode, school),
        )
        return int(cur.lastrowid)

    def recent_questions(self, days: int = 30, limit: int = 5000) -> list[tuple[str, str, str | None]]:
        """많이 묻는 질문 집계용: 최근 자료 근거 답변의 (사용자, 질문, 학교). 집계는 service.popular_questions가 한다."""
        since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
        rows = self._all("SELECT owner_id, user_input, school FROM chat_logs"
                         " WHERE answer_mode = 'grounded' AND scope <> 'mine' AND created_at >= ?"
                         " ORDER BY id DESC LIMIT ?", (since, limit))
        return [(r[0], r[1], r[2]) for r in rows]

    def count_questions_since(self, since: datetime, owner_id: str | None = None) -> int:
        """하루 질문 제한용: since 이후 질문 수 (상담·표현 안내처럼 AI를 부르지 않은 답은 빼고)."""
        sql = ("SELECT COUNT(*) FROM chat_logs WHERE created_at >= ?"
               " AND COALESCE(answer_mode, '') NOT IN ('crisis', 'moderated')")
        params: list = [since.astimezone(timezone.utc).isoformat(timespec="seconds")]
        if owner_id is not None:
            # AI 오류로 답을 못 받은 질문은 개인 횟수에서 뺀다 ('다시 시도' 때문에 횟수가 줄지 않게). 전체 한도에는 센다.
            sql += " AND owner_id = ? AND COALESCE(answer_mode, '') <> 'error'"
            params.append(owner_id)
        return int(self._one(sql, params)[0])

    def log_owner(self, log_id: int) -> str | None:
        row = self._one("SELECT owner_id FROM chat_logs WHERE id = ?", (log_id,))
        return row[0] if row else None

    # ---------- 관리자 ----------
    def get_setting(self, key: str) -> str | None:
        row = self._one("SELECT value FROM app_settings WHERE key = ?", (key,))
        return row[0] if row else None

    def set_setting(self, key: str, value: str, updated_by: str | None = None) -> None:
        self._write(
            "INSERT INTO app_settings (key, value, updated_at, updated_by) VALUES (?, ?, ?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at,"
            " updated_by = excluded.updated_by", (key, value, now_iso(), updated_by))

    def delete_log(self, log_id: int) -> bool:
        """질문 기록 하나와 그 피드백을 지운다 (관리자: 부적절한 질문 정리)."""
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM feedback WHERE log_id = ?", (log_id,))
            cur = self._conn.execute("DELETE FROM chat_logs WHERE id = ?", (log_id,))
        return cur.rowcount > 0

    def upsert_feedback(self, log_id: int, owner_id: str, rating: int, comment: str | None) -> None:
        """같은 답변에 다시 누르면 마지막 선택으로 바꾼다 (중복 클릭 정책)."""
        self._write(
            "INSERT INTO feedback (log_id, owner_id, rating, comment, created_at) VALUES (?,?,?,?,?)"
            " ON CONFLICT(log_id, owner_id) DO UPDATE SET rating = excluded.rating,"
            " comment = excluded.comment, created_at = excluded.created_at",
            (log_id, owner_id, rating, comment, now_iso()),
        )

    def recent_logs(self, limit: int = 30) -> list[dict]:
        """대시보드 '최근 질문과 답변' 목록: 질문·답변·답변 유형·근거·피드백(좋아요/아쉬움 수, 의견). 사용자 ID는 내보내지 않는다."""
        rows = self._all(
            "SELECT l.id, l.created_at, l.school, l.user_input, l.ai_output, l.answer_mode, l.found,"
            " l.latency_ms, l.sources_json, l.scope,"
            " COALESCE(SUM(CASE WHEN f.rating = 1 THEN 1 ELSE 0 END), 0),"
            " COALESCE(SUM(CASE WHEN f.rating = -1 THEN 1 ELSE 0 END), 0),"
            " GROUP_CONCAT(CASE WHEN f.comment IS NOT NULL AND f.comment <> '' THEN f.comment END, '\u001f')"
            " FROM chat_logs l LEFT JOIN feedback f ON f.log_id = l.id"
            " GROUP BY l.id ORDER BY l.id DESC LIMIT ?", (limit,))
        return [log_dict(r[0], r[1], r[2], r[3], r[4], r[5], bool(r[6]), r[7], json.loads(r[8] or "[]"),
                          r[10], r[11], [c for c in (r[12] or "").split("\u001f") if c], scope=r[9]) for r in rows]

    # ---------- 콘텐츠 제작 Agent (장학금 소식) ----------
    _CONTENT_COLS = ("id, created_at, created_by, trigger, status, mode, item_count, payload_json, trace_json,"
                     " decided_at, decided_by, decision_note")

    def add_content_post(self, *, created_by: str, trigger: str, status: str, mode: str, item_count: int,
                         payload: dict, trace: list[dict]) -> int:
        cur = self._write(
            "INSERT INTO content_posts (created_at, created_by, trigger, status, mode, item_count, payload_json,"
            " trace_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (now_iso(), created_by, trigger, status, mode, item_count, json.dumps(payload, ensure_ascii=False),
             json.dumps(trace, ensure_ascii=False)))
        return int(cur.lastrowid)

    def list_content_posts(self, limit: int = 10) -> list[dict]:
        rows = self._all(f"SELECT {self._CONTENT_COLS} FROM content_posts ORDER BY id DESC LIMIT ?", (limit,))
        return [content_post_dict(*r) for r in rows]

    def get_content_post(self, post_id: int) -> dict | None:
        row = self._one(f"SELECT {self._CONTENT_COLS} FROM content_posts WHERE id = ?", (post_id,))
        return content_post_dict(*row) if row else None

    def decide_content_post(self, post_id: int, status: str, decided_by: str, note: str | None) -> bool:
        """승인 대기(pending)인 것만 바꾼다. 이미 처리된 것은 False."""
        cur = self._write(
            "UPDATE content_posts SET status = ?, decided_at = ?, decided_by = ?, decision_note = ?"
            " WHERE id = ? AND status = 'pending'", (status, now_iso(), decided_by, note, post_id))
        return cur.rowcount > 0

    def count_content_runs_since(self, since: datetime, trigger: str | None = None) -> int:
        since_s = since.astimezone(timezone.utc).isoformat(timespec="seconds")
        if trigger:
            row = self._one("SELECT COUNT(*) FROM content_posts WHERE created_at >= ? AND trigger = ?",
                            (since_s, trigger))
        else:
            row = self._one("SELECT COUNT(*) FROM content_posts WHERE created_at >= ?", (since_s,))
        return int(row[0])

    # ---------- 외부 API 수집: Supabase 전용 (pg_cron·Edge Function). SQLite(로컬)에는 없다 ----------
    def open_scholarships(self, today) -> list[dict]:
        return []

    def collector_status(self, runs: int = 24) -> dict:
        return {"enabled": False, "reason": "외부 데이터 수집은 Supabase(DB_BACKEND=supabase)에서만 동작합니다."}

    def request_collect(self, trigger: str = "manual") -> int:
        raise NotImplementedError("외부 데이터 수집은 Supabase(DB_BACKEND=supabase)에서만 동작합니다.")

    def stats(self, days: int = 7) -> dict:
        """대시보드 지표. 질문 원문은 내보내지 않고 집계 값만 반환한다 (결과 모양: db_common.stats_dict)."""
        total, found, avg_ms, errors, general = self._one(
            "SELECT COUNT(*), COALESCE(SUM(found), 0), COALESCE(AVG(latency_ms), 0),"
            " COUNT(*) FILTER (WHERE error IS NOT NULL),"
            " COUNT(*) FILTER (WHERE answer_mode IN ('general', 'crisis', 'moderated'))"
            " FROM chat_logs")
        p95_row = self._one("SELECT latency_ms FROM chat_logs ORDER BY latency_ms LIMIT 1 OFFSET ?",
                            (p95_position(total),))
        fb_total, fb_up = self._one("SELECT COUNT(*), COUNT(*) FILTER (WHERE rating = 1) FROM feedback")
        since = (datetime.now(timezone.utc) - timedelta(days=days - 1)).date().isoformat()
        daily = self._all("SELECT substr(created_at, 1, 10) AS d, COUNT(*) FROM chat_logs"
                          " WHERE substr(created_at, 1, 10) >= ? GROUP BY d ORDER BY d", (since,))
        by_version = self._all("SELECT prompt_version, COUNT(*), AVG(found), AVG(latency_ms) FROM chat_logs"
                               " GROUP BY prompt_version ORDER BY prompt_version")
        return stats_dict(total=total, found=found, general=general, errors=errors, avg_ms=avg_ms,
                          p95=p95_row[0] if p95_row else 0, fb_total=fb_total, fb_up=fb_up,
                          daily=[tuple(r) for r in daily], by_version=[tuple(r) for r in by_version])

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
