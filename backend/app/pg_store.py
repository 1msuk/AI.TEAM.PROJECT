"""PostgreSQL(Supabase) 저장소 (배포용).

store.py(SQLite)와 같은 메서드를 같은 입출력으로 제공한다. 그래서 service.py는
어느 저장소를 쓰는지 모른 채 동작한다. 어느 쪽을 쓸지는 환경변수 DB_BACKEND로 정한다.

- 접속: DATABASE_URL (Supabase 대시보드 > Connect > Session pooler 연결 문자열)
- 테이블: database/supabase_schema.sql 을 SQL Editor에서 먼저 실행해 둔다.
- 사용자 구분은 이 코드가 owner_id 조건으로 한다 (브라우저는 DB에 직접 접속하지 않음).
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from psycopg.rows import tuple_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from .pdf_loader import Chunk
from .retriever import IndexedChunk
from .store import SCHOOL_OWNER, DocumentRow, _log_dict

REQUIRED_TABLES = ("documents", "chunks", "chat_logs", "feedback")
log = logging.getLogger("app.pg_store")


class SchemaMissingError(RuntimeError):
    """DB에 테이블이 없을 때. 스키마 파일을 먼저 실행하라고 안내한다."""


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="seconds")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class PgStore:
    def __init__(self, database_url: str, *, min_size: int = 1, max_size: int = 4) -> None:
        if not database_url:
            raise ValueError("DB_BACKEND=postgres 인데 DATABASE_URL이 비어 있습니다.")
        # prepare_threshold=None: Supabase 연결 풀러(트랜잭션 모드)는 prepared statement를 지원하지 않는다.
        self._pool = ConnectionPool(
            database_url, min_size=min_size, max_size=max_size, open=True,
            kwargs={"prepare_threshold": None, "row_factory": tuple_row},
            check=ConnectionPool.check_connection,
        )
        self._check_schema()

    def close(self) -> None:
        self._pool.close()

    def _check_schema(self) -> None:
        with self._pool.connection() as conn:
            rows = conn.execute(
                "SELECT table_name FROM information_schema.tables"
                " WHERE table_schema = 'public' AND table_name = ANY(%s)", (list(REQUIRED_TABLES),)
            ).fetchall()
        missing = set(REQUIRED_TABLES) - {r[0] for r in rows}
        if missing:
            raise SchemaMissingError(
                f"DB에 테이블이 없습니다: {', '.join(sorted(missing))}. "
                "Supabase SQL Editor에서 database/supabase_schema.sql 을 먼저 실행하세요."
            )
        self._has_school = self._ensure_column("chat_logs", "school", "text")
        self._has_settings = self._ensure_settings_table()

    def _ensure_settings_table(self) -> bool:
        """관리자 설정 테이블(공지 배너, 하루 질문 제한)을 만든다. 권한이 없으면 관리자 설정 없이 동작한다."""
        try:
            with self._pool.connection() as conn, conn.transaction():
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS app_settings (key text PRIMARY KEY, value text NOT NULL,"
                    " updated_at timestamptz NOT NULL DEFAULT now(), updated_by text)")
                conn.execute("ALTER TABLE app_settings ENABLE ROW LEVEL SECURITY")
            return True
        except Exception as exc:  # noqa: BLE001 - 권한 부족 등. 서비스는 계속 돌아가야 한다
            log.warning("app_settings 테이블을 만들지 못해 관리자 설정을 쓸 수 없습니다: %s", exc)
            return False

    def _ensure_column(self, table: str, column: str, sql_type: str) -> bool:
        """예전 스키마로 만든 DB에 새 열을 추가한다. 권한이 없으면 열 없이 동작한다 (로그에 학교만 빠짐)."""
        with self._pool.connection() as conn:
            exists = conn.execute(
                "SELECT 1 FROM information_schema.columns WHERE table_schema = 'public'"
                " AND table_name = %s AND column_name = %s", (table, column)
            ).fetchone()
            if exists:
                return True
            try:
                with conn.transaction():
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column} {sql_type}")
                return True
            except Exception as exc:  # noqa: BLE001 - 권한 부족 등. 서비스는 계속 돌아야 한다.
                log.warning("%s.%s 열을 추가하지 못했습니다 (%s). schema 파일을 다시 실행하세요.",
                            table, column, type(exc).__name__)
                return False

    # ---------- 문서 ----------
    _DOC_COLS = "id::text, owner_id, scope, filename, pages, created_at"

    def find_document_by_hash(self, owner_id: str, sha256: str) -> DocumentRow | None:
        with self._pool.connection() as conn:
            row = conn.execute(
                f"SELECT {self._DOC_COLS} FROM documents WHERE owner_id = %s AND sha256 = %s", (owner_id, sha256)
            ).fetchone()
        return self._doc(row) if row else None

    def add_document(self, owner_id: str, scope: str, filename: str, pages: int,
                     sha256: str, chunks: list[Chunk]) -> DocumentRow:
        with self._pool.connection() as conn, conn.transaction():
            row = conn.execute(
                "INSERT INTO documents (owner_id, scope, filename, pages, sha256)"
                f" VALUES (%s, %s, %s, %s, %s) RETURNING {self._DOC_COLS}",
                (owner_id, scope, filename, pages, sha256),
            ).fetchone()
            with conn.cursor() as cur:
                cur.executemany(
                    "INSERT INTO chunks (document_id, page, chunk_index, content) VALUES (%s, %s, %s, %s)",
                    [(row[0], c.page, c.index, c.text) for c in chunks],
                )
        return self._doc(row)

    def get_document(self, doc_id: str) -> DocumentRow | None:
        # 잘못된 형식의 ID도 "없음"으로 처리한다 (uuid 변환 오류를 내지 않음).
        with self._pool.connection() as conn:
            row = conn.execute(
                f"SELECT {self._DOC_COLS} FROM documents WHERE id::text = %s", (doc_id,)
            ).fetchone()
        return self._doc(row) if row else None

    def list_documents(self, owner_id: str) -> list[DocumentRow]:
        with self._pool.connection() as conn:
            rows = conn.execute(
                f"SELECT {self._DOC_COLS} FROM documents WHERE owner_id IN (%s, %s)"
                " ORDER BY scope, created_at DESC", (SCHOOL_OWNER, owner_id),
            ).fetchall()
        return [self._doc(r) for r in rows]

    def count_user_documents(self, owner_id: str) -> int:
        with self._pool.connection() as conn:
            return conn.execute(
                "SELECT COUNT(*) FROM documents WHERE owner_id = %s AND scope = 'user'", (owner_id,)
            ).fetchone()[0]

    def school_documents(self) -> list[tuple[str, str, str]]:
        """학교 기본 자료의 (id, 파일명, sha256) 목록. 폴더와 맞출 때 쓴다."""
        with self._pool.connection() as conn:
            rows = conn.execute(
                "SELECT id::text, filename, sha256 FROM documents WHERE owner_id = %s AND scope = 'school'",
                (SCHOOL_OWNER,),
            ).fetchall()
        return [(r[0], r[1], r[2]) for r in rows]

    def delete_school_document(self, doc_id: str) -> bool:
        """학교 기본 자료 한 건을 지운다. 조각은 on delete cascade로 같이 지워진다."""
        with self._pool.connection() as conn, conn.transaction():
            cur = conn.execute(
                "DELETE FROM documents WHERE id::text = %s AND owner_id = %s AND scope = 'school'",
                (doc_id, SCHOOL_OWNER),
            )
            return cur.rowcount > 0

    def delete_document(self, doc_id: str, owner_id: str) -> bool:
        with self._pool.connection() as conn, conn.transaction():
            cur = conn.execute(
                "DELETE FROM documents WHERE id::text = %s AND owner_id = %s AND scope = 'user'", (doc_id, owner_id)
            )
            return cur.rowcount > 0

    def all_chunks(self) -> list[IndexedChunk]:
        with self._pool.connection() as conn:
            rows = conn.execute(
                "SELECT c.id, c.document_id::text, d.filename, c.page, c.content"
                " FROM chunks c JOIN documents d ON d.id = c.document_id ORDER BY c.id"
            ).fetchall()
        return [IndexedChunk(r[0], r[1], r[2], r[3], r[4]) for r in rows]

    # ---------- 로그·피드백 ----------
    def add_log(self, *, owner_id: str, scope: str, user_input: str, ai_output: str, found: bool,
                sources: list[dict], latency_ms: int, prompt_version: str, generator: str,
                verified: bool | None, error: str | None, answer_mode: str | None = None,
                school: str | None = None) -> int:
        cols = ("owner_id, scope, user_input, ai_output, found, sources_json,"
                " latency_ms, prompt_version, generator, verified, error, answer_mode")
        values = [owner_id, scope, user_input, ai_output, found, Jsonb(sources), latency_ms,
                  prompt_version, generator, verified, error, answer_mode]
        if self._has_school:
            cols += ", school"
            values.append(school)
        marks = ",".join(["%s"] * len(values))
        with self._pool.connection() as conn, conn.transaction():
            row = conn.execute(f"INSERT INTO chat_logs ({cols}) VALUES ({marks}) RETURNING id", values).fetchone()
        return int(row[0])

    def recent_questions(self, days: int = 30, limit: int = 5000) -> list[tuple[str, str, str | None]]:
        """많이 묻는 질문 집계용 (store.py와 같은 형식)."""
        school_col = "school" if self._has_school else "NULL"
        with self._pool.connection() as conn:
            rows = conn.execute(
                f"SELECT owner_id, user_input, {school_col} FROM chat_logs"
                " WHERE answer_mode = 'grounded' AND scope <> 'mine' AND created_at >= now() - make_interval(days => %s)"
                " ORDER BY id DESC LIMIT %s", (days, limit)
            ).fetchall()
        return [(r[0], r[1], r[2]) for r in rows]

    def log_owner(self, log_id: int) -> str | None:
        with self._pool.connection() as conn:
            row = conn.execute("SELECT owner_id FROM chat_logs WHERE id = %s", (log_id,)).fetchone()
        return row[0] if row else None

    # ---------- 관리자 ----------
    def get_setting(self, key: str) -> str | None:
        if not self._has_settings:
            return None
        with self._pool.connection() as conn:
            row = conn.execute("SELECT value FROM app_settings WHERE key = %s", (key,)).fetchone()
        return row[0] if row else None

    def set_setting(self, key: str, value: str, updated_by: str | None = None) -> None:
        if not self._has_settings:
            raise RuntimeError("app_settings 테이블이 없어 저장할 수 없습니다 (database/supabase_schema.sql 실행 필요).")
        with self._pool.connection() as conn:
            conn.execute(
                "INSERT INTO app_settings (key, value, updated_at, updated_by) VALUES (%s, %s, now(), %s)"
                " ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now(),"
                " updated_by = EXCLUDED.updated_by", (key, value, updated_by))

    def delete_log(self, log_id: int) -> bool:
        """질문 기록 하나와 그 피드백을 지운다 (feedback은 on delete cascade)."""
        with self._pool.connection() as conn:
            cur = conn.execute("DELETE FROM chat_logs WHERE id = %s", (log_id,))
            return cur.rowcount > 0

    def upsert_feedback(self, log_id: int, owner_id: str, rating: int, comment: str | None) -> None:
        """같은 답변에 다시 누르면 마지막 선택으로 바꾼다 (중복 클릭 정책)."""
        with self._pool.connection() as conn, conn.transaction():
            conn.execute(
                "INSERT INTO feedback (log_id, owner_id, rating, comment) VALUES (%s, %s, %s, %s)"
                " ON CONFLICT (log_id, owner_id) DO UPDATE SET rating = excluded.rating,"
                " comment = excluded.comment, created_at = now()",
                (log_id, owner_id, rating, comment),
            )

    def count_questions_since(self, since, owner_id: str | None = None) -> int:
        """하루 질문 제한용 (store.py와 같은 의미)."""
        sql = ("SELECT COUNT(*) FROM chat_logs WHERE created_at >= %s"
               " AND COALESCE(answer_mode, '') NOT IN ('crisis', 'moderated')")
        params: list = [since]
        if owner_id is not None:
            sql += " AND owner_id = %s"
            params.append(owner_id)
        with self._pool.connection() as conn:
            return int(conn.execute(sql, params).fetchone()[0])

    def recent_logs(self, limit: int = 30) -> list[dict]:
        """대시보드 '최근 질문과 답변' 목록 (store.py와 같은 형식). 사용자 ID는 내보내지 않는다."""
        school_col = "l.school" if self._has_school else "NULL"
        with self._pool.connection() as conn:
            rows = conn.execute(
                f"SELECT l.id, l.created_at, {school_col}, l.user_input, l.ai_output, l.answer_mode, l.found,"
                " l.latency_ms, l.sources_json, l.scope,"
                " COUNT(f.id) FILTER (WHERE f.rating = 1), COUNT(f.id) FILTER (WHERE f.rating = -1),"
                " COALESCE(array_agg(f.comment) FILTER (WHERE f.comment IS NOT NULL AND f.comment <> ''), '{}')"
                " FROM chat_logs l LEFT JOIN feedback f ON f.log_id = l.id"
                " GROUP BY l.id ORDER BY l.id DESC LIMIT %s", (limit,)
            ).fetchall()
        return [_log_dict(r[0], r[1].isoformat(timespec="seconds") if hasattr(r[1], "isoformat") else r[1],
                          r[2], r[3], r[4], r[5], bool(r[6]), r[7], r[8] or [], r[10], r[11], list(r[12] or []),
                          scope=r[9])
                for r in rows]

    def stats(self, days: int = 7) -> dict:
        """대시보드 지표. 질문 원문은 내보내지 않고 집계 값만 반환한다 (store.py와 같은 형식)."""
        since = (datetime.now(timezone.utc) - timedelta(days=days - 1)).date()
        with self._pool.connection() as conn:
            total, found, avg_ms, errors, general = conn.execute(
                "SELECT COUNT(*), COUNT(*) FILTER (WHERE found), COALESCE(AVG(latency_ms), 0),"
                " COUNT(*) FILTER (WHERE error IS NOT NULL), COUNT(*) FILTER (WHERE answer_mode IN ('general', 'crisis', 'moderated'))"
                " FROM chat_logs"
            ).fetchone()
            # p95: store.py와 같은 규칙 (정렬 후 min(n-1, floor(n*0.95))번째 값)
            p95_row = conn.execute(
                "SELECT latency_ms FROM chat_logs ORDER BY latency_ms OFFSET %s LIMIT 1",
                (min(total - 1, int(total * 0.95)) if total else 0,),
            ).fetchone()
            p95 = p95_row[0] if p95_row else 0
            fb_total, fb_up = conn.execute(
                "SELECT COUNT(*), COUNT(*) FILTER (WHERE rating = 1) FROM feedback"
            ).fetchone()
            daily_rows = conn.execute(
                "SELECT to_char(created_at AT TIME ZONE 'UTC', 'YYYY-MM-DD') AS d, COUNT(*) FROM chat_logs"
                " WHERE (created_at AT TIME ZONE 'UTC')::date >= %s GROUP BY d ORDER BY d", (since,)
            ).fetchall()
            version_rows = conn.execute(
                "SELECT prompt_version, COUNT(*), AVG(found::int), AVG(latency_ms) FROM chat_logs"
                " GROUP BY prompt_version ORDER BY prompt_version"
            ).fetchall()
        return {
            "questions": total,
            "found_rate": round(found / total, 3) if total else None,
            # 일반 대화 답변은 '찾지 못함'으로 세지 않는다
            "not_found_rate": round(1 - (found + general) / total, 3) if total else None,
            "general_rate": round(general / total, 3) if total else None,
            "error_rate": round(errors / total, 3) if total else None,
            "avg_latency_ms": round(float(avg_ms)),
            "p95_latency_ms": p95,
            "feedback_count": fb_total,
            "helpful_rate": round(fb_up / fb_total, 3) if fb_total else None,
            "daily": [{"date": r[0], "questions": r[1]} for r in daily_rows],
            "by_prompt_version": [
                {"prompt_version": r[0], "questions": r[1], "found_rate": round(float(r[2]), 3),
                 "avg_latency_ms": round(float(r[3]))}
                for r in version_rows
            ],
            "updated_at": _now(),
        }

    @staticmethod
    def _doc(row: tuple) -> DocumentRow:
        return DocumentRow(row[0], row[1], row[2], row[3], row[4], _iso(row[5]))
