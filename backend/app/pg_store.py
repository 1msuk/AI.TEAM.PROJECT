"""PostgreSQL(Supabase) 저장소 (배포용).

store.py(SQLite)와 같은 메서드를 같은 입출력으로 제공한다. 그래서 service.py는
어느 저장소를 쓰는지 모른 채 동작한다. 어느 쪽을 쓸지는 환경변수 DB_BACKEND로 정한다.

- 접속: DATABASE_URL (Supabase 대시보드 > Connect > Session pooler 연결 문자열)
- 테이블: database/supabase_schema.sql 을 SQL Editor에서 먼저 실행해 둔다.
- 사용자 구분은 이 코드가 owner_id 조건으로 한다 (브라우저는 DB에 직접 접속하지 않음).
- 공통 값·결과 모양·메서드 목록은 db_common.py에 있다 (DB 코드 지도도 거기).
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone

import psycopg
from psycopg.rows import tuple_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from .db_common import SCHOOL_OWNER, DocumentRow, content_post_dict, log_dict, p95_position, stats_dict
from .pdf_loader import Chunk
from .retriever import IndexedChunk

REQUIRED_TABLES = ("documents", "chunks", "chat_logs", "feedback")

# 콘텐츠 제작 Agent 결과 표 (12-30). database/migrations/20261230_content_posts.sql과 같은 정의.
# RLS를 켜고 정책을 만들지 않아 공개 키(anon)로는 읽기·쓰기가 안 된다. 서버(DB 비밀번호 연결)만 쓴다.
CONTENT_POSTS_SQL = """
CREATE TABLE IF NOT EXISTS content_posts (
    id             bigserial PRIMARY KEY,
    created_at     timestamptz NOT NULL DEFAULT now(),
    created_by     text NOT NULL,
    trigger        text NOT NULL,
    status         text NOT NULL CHECK (status IN ('pending', 'published', 'rejected', 'skipped', 'failed')),
    mode           text NOT NULL,
    item_count     integer NOT NULL DEFAULT 0,
    payload_json   text NOT NULL DEFAULT '{}',
    trace_json     text NOT NULL DEFAULT '[]',
    decided_at     timestamptz,
    decided_by     text,
    decision_note  text
);
CREATE INDEX IF NOT EXISTS idx_content_posts_created_at ON content_posts (created_at);
ALTER TABLE content_posts ENABLE ROW LEVEL SECURITY;
"""
log = logging.getLogger("app.pg_store")


class SchemaMissingError(RuntimeError):
    """DB에 테이블이 없을 때. 스키마 파일을 먼저 실행하라고 안내한다."""


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="seconds")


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

    # ---------- 작은 도우미 (SQL 한 줄 실행, 연결은 풀에서 빌렸다가 바로 돌려줌) ----------
    def _one(self, sql: str, params=()):
        with self._pool.connection() as conn:
            return conn.execute(sql, params).fetchone()

    def _all(self, sql: str, params=()) -> list:
        with self._pool.connection() as conn:
            return conn.execute(sql, params).fetchall()

    def _write(self, sql: str, params=()) -> int:
        """쓰기 한 번 (트랜잭션). 바뀐 줄 수를 돌려준다."""
        with self._pool.connection() as conn, conn.transaction():
            return conn.execute(sql, params).rowcount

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
        self._has_content = self._ensure_content_table()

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

    def _ensure_content_table(self) -> bool:
        """콘텐츠 제작 Agent 결과 표를 만든다. 못 만들면 Agent 저장만 꺼지고 질문 답변은 그대로 동작한다."""
        try:
            with self._pool.connection() as conn, conn.transaction():
                conn.execute(CONTENT_POSTS_SQL)
            return True
        except Exception as exc:  # noqa: BLE001 - 권한 부족 등
            log.warning("content_posts 테이블을 만들지 못해 콘텐츠 Agent 결과를 저장할 수 없습니다: %s", exc)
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
        row = self._one(f"SELECT {self._DOC_COLS} FROM documents WHERE owner_id = %s AND sha256 = %s",
                        (owner_id, sha256))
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
        row = self._one(f"SELECT {self._DOC_COLS} FROM documents WHERE id::text = %s", (doc_id,))
        return self._doc(row) if row else None

    def list_documents(self, owner_id: str) -> list[DocumentRow]:
        rows = self._all(f"SELECT {self._DOC_COLS} FROM documents WHERE owner_id IN (%s, %s)"
                         " ORDER BY scope, created_at DESC", (SCHOOL_OWNER, owner_id))
        return [self._doc(r) for r in rows]

    def count_user_documents(self, owner_id: str) -> int:
        return self._one("SELECT COUNT(*) FROM documents WHERE owner_id = %s AND scope = 'user'", (owner_id,))[0]

    def school_documents(self) -> list[tuple[str, str, str]]:
        """학교 기본 자료의 (id, 파일명, sha256) 목록. 폴더와 맞출 때 쓴다."""
        rows = self._all("SELECT id::text, filename, sha256 FROM documents WHERE owner_id = %s AND scope = 'school'",
                         (SCHOOL_OWNER,))
        return [(r[0], r[1], r[2]) for r in rows]

    def delete_school_document(self, doc_id: str) -> bool:
        """학교 기본 자료 한 건을 지운다. 조각은 on delete cascade로 같이 지워진다."""
        return self._write("DELETE FROM documents WHERE id::text = %s AND owner_id = %s AND scope = 'school'",
                           (doc_id, SCHOOL_OWNER)) > 0

    def delete_document(self, doc_id: str, owner_id: str) -> bool:
        return self._write("DELETE FROM documents WHERE id::text = %s AND owner_id = %s AND scope = 'user'",
                           (doc_id, owner_id)) > 0

    def all_chunks(self) -> list[IndexedChunk]:
        rows = self._all("SELECT c.id, c.document_id::text, d.filename, c.page, c.content"
                         " FROM chunks c JOIN documents d ON d.id = c.document_id ORDER BY c.id")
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
        rows = self._all(f"SELECT owner_id, user_input, {school_col} FROM chat_logs"
                         " WHERE answer_mode = 'grounded' AND scope <> 'mine'"
                         " AND created_at >= now() - make_interval(days => %s)"
                         " ORDER BY id DESC LIMIT %s", (days, limit))
        return [(r[0], r[1], r[2]) for r in rows]

    def log_owner(self, log_id: int) -> str | None:
        row = self._one("SELECT owner_id FROM chat_logs WHERE id = %s", (log_id,))
        return row[0] if row else None

    # ---------- 관리자 ----------
    def get_setting(self, key: str) -> str | None:
        if not self._has_settings:
            return None
        row = self._one("SELECT value FROM app_settings WHERE key = %s", (key,))
        return row[0] if row else None

    def set_setting(self, key: str, value: str, updated_by: str | None = None) -> None:
        if not self._has_settings:
            raise RuntimeError("app_settings 테이블이 없어 저장할 수 없습니다 (database/supabase_schema.sql 실행 필요).")
        self._write(
            "INSERT INTO app_settings (key, value, updated_at, updated_by) VALUES (%s, %s, now(), %s)"
            " ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now(),"
            " updated_by = EXCLUDED.updated_by", (key, value, updated_by))

    def delete_log(self, log_id: int) -> bool:
        """질문 기록 하나와 그 피드백을 지운다 (feedback은 on delete cascade)."""
        return self._write("DELETE FROM chat_logs WHERE id = %s", (log_id,)) > 0

    def upsert_feedback(self, log_id: int, owner_id: str, rating: int, comment: str | None) -> None:
        """같은 답변에 다시 누르면 마지막 선택으로 바꾼다 (중복 클릭 정책)."""
        self._write(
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
            # AI 오류로 답을 못 받은 질문은 개인 횟수에서 뺀다 ('다시 시도' 때문에 횟수가 줄지 않게). 전체 한도에는 센다.
            sql += " AND owner_id = %s AND COALESCE(answer_mode, '') <> 'error'"
            params.append(owner_id)
        return int(self._one(sql, params)[0])

    def recent_logs(self, limit: int = 30) -> list[dict]:
        """대시보드 '최근 질문과 답변' 목록 (store.py와 같은 형식). 사용자 ID는 내보내지 않는다."""
        school_col = "l.school" if self._has_school else "NULL"
        rows = self._all(
            f"SELECT l.id, l.created_at, {school_col}, l.user_input, l.ai_output, l.answer_mode, l.found,"
            " l.latency_ms, l.sources_json, l.scope,"
            " COUNT(f.id) FILTER (WHERE f.rating = 1), COUNT(f.id) FILTER (WHERE f.rating = -1),"
            " COALESCE(array_agg(f.comment) FILTER (WHERE f.comment IS NOT NULL AND f.comment <> ''), '{}')"
            " FROM chat_logs l LEFT JOIN feedback f ON f.log_id = l.id"
            " GROUP BY l.id ORDER BY l.id DESC LIMIT %s", (limit,))
        return [log_dict(r[0], r[1].isoformat(timespec="seconds") if hasattr(r[1], "isoformat") else r[1],
                         r[2], r[3], r[4], r[5], bool(r[6]), r[7], r[8] or [], r[10], r[11], list(r[12] or []),
                         scope=r[9])
                for r in rows]

    # ---------- 콘텐츠 제작 Agent (장학금 소식) ----------
    _CONTENT_COLS = ("id, created_at, created_by, trigger, status, mode, item_count, payload_json, trace_json,"
                     " decided_at, decided_by, decision_note")

    def _need_content(self) -> None:
        if not self._has_content:
            raise RuntimeError("content_posts 테이블이 없어 저장할 수 없습니다 "
                               "(database/migrations/20261230_content_posts.sql 실행 필요).")

    def add_content_post(self, *, created_by: str, trigger: str, status: str, mode: str, item_count: int,
                         payload: dict, trace: list[dict]) -> int:
        self._need_content()
        with self._pool.connection() as conn, conn.transaction():
            return int(conn.execute(
                "INSERT INTO content_posts (created_by, trigger, status, mode, item_count, payload_json, trace_json)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id",
                (created_by, trigger, status, mode, item_count, json.dumps(payload, ensure_ascii=False),
                 json.dumps(trace, ensure_ascii=False))).fetchone()[0])

    def list_content_posts(self, limit: int = 10) -> list[dict]:
        if not self._has_content:
            return []
        rows = self._all(f"SELECT {self._CONTENT_COLS} FROM content_posts ORDER BY id DESC LIMIT %s", (limit,))
        return [content_post_dict(*r) for r in rows]

    def get_content_post(self, post_id: int) -> dict | None:
        if not self._has_content:
            return None
        row = self._one(f"SELECT {self._CONTENT_COLS} FROM content_posts WHERE id = %s", (post_id,))
        return content_post_dict(*row) if row else None

    def decide_content_post(self, post_id: int, status: str, decided_by: str, note: str | None) -> bool:
        """승인 대기(pending)인 것만 바꾼다. 이미 처리된 것은 False."""
        self._need_content()
        return self._write(
            "UPDATE content_posts SET status = %s, decided_at = now(), decided_by = %s, decision_note = %s"
            " WHERE id = %s AND status = 'pending'", (status, decided_by, note, post_id)) > 0

    def count_content_runs_since(self, since: datetime, trigger: str | None = None) -> int:
        if not self._has_content:
            return 0
        if trigger:
            row = self._one("SELECT COUNT(*) FROM content_posts WHERE created_at >= %s AND trigger = %s",
                            (since, trigger))
        else:
            row = self._one("SELECT COUNT(*) FROM content_posts WHERE created_at >= %s", (since,))
        return int(row[0])

    # ---------- 외부 API 수집 (scholarships, collect_runs: database/migrations/20261229_scholarship_collector.sql) ----
    _SCH_COLS = ("id", "provider", "name", "provider_type", "univ_type", "grade_type", "major_type", "grade_criteria",
                 "income_criteria", "support_detail", "special_qualification", "residency", "selection_count",
                 "restriction", "documents", "homepage", "apply_start", "apply_end", "source_file")

    def open_scholarships(self, today) -> list[dict]:
        """모집 종료일이 오늘 이후(또는 날짜 없음)인 장학금. 수집 표가 없으면 빈 목록."""
        try:
            with self._pool.connection() as conn:
                rows = conn.execute(
                    f"SELECT {', '.join(self._SCH_COLS)} FROM scholarships"
                    " WHERE apply_end IS NULL OR apply_end >= %s LIMIT 5000", (today,)).fetchall()
        except psycopg.errors.UndefinedTable:
            return []
        return [dict(zip(self._SCH_COLS, r)) for r in rows]

    def collector_status(self, runs: int = 24) -> dict:
        """관리자 대시보드: 최근 수집 시간·건수·성공률·오류 (수집 표가 없으면 enabled=False)."""
        cols = ("id", "trigger", "retry_of", "status", "started_at", "finished_at", "duration_ms", "source_file",
                "fetched", "valid", "invalid", "upserted", "attempts", "error")
        try:
            with self._pool.connection() as conn:
                recent = conn.execute(
                    f"SELECT {', '.join(cols)} FROM collect_runs WHERE job = 'scholarships'"
                    " ORDER BY started_at DESC LIMIT %s", (runs,)).fetchall()
                day_total, day_ok = conn.execute(
                    "SELECT COUNT(*) FILTER (WHERE status <> 'running'),"
                    " COUNT(*) FILTER (WHERE status IN ('success', 'partial'))"
                    " FROM collect_runs WHERE job = 'scholarships' AND started_at > now() - interval '24 hours'"
                ).fetchone()
                last_ok = conn.execute(
                    "SELECT finished_at, upserted FROM collect_runs WHERE job = 'scholarships'"
                    " AND status IN ('success', 'partial') ORDER BY started_at DESC LIMIT 1").fetchone()
                total, open_now = conn.execute(
                    "SELECT COUNT(*), COUNT(*) FILTER (WHERE apply_end IS NULL OR apply_end >= current_date)"
                    " FROM scholarships").fetchone()
                by_type = conn.execute(
                    "SELECT COALESCE(provider_type, '기타'), COUNT(*) FROM scholarships"
                    " WHERE apply_end IS NULL OR apply_end >= current_date GROUP BY 1 ORDER BY 2 DESC LIMIT 8"
                ).fetchall()
                closing = conn.execute(
                    "SELECT provider, name, apply_end FROM scholarships"
                    " WHERE apply_end BETWEEN current_date AND current_date + 14 ORDER BY apply_end LIMIT 5"
                ).fetchall()
        except psycopg.errors.UndefinedTable:
            return {"enabled": False}

        def run_dict(r):
            d = dict(zip(cols, r))
            for k in ("started_at", "finished_at"):
                d[k] = _iso(d[k]) if d[k] else None
            return d

        return {
            "enabled": True,
            "source": "한국장학재단 학자금지원정보(대학생) · 공공데이터포털",
            "schedule": "매시 7분 (실패하면 37분에 최대 2번 다시 수집)",
            "last_success_at": _iso(last_ok[0]) if last_ok and last_ok[0] else None,
            "last_success_count": last_ok[1] if last_ok else 0,
            "success_rate_24h": (day_ok / day_total) if day_total else None,
            "runs_24h": day_total,
            "scholarships_total": total,
            "scholarships_open": open_now,
            "open_by_type": [{"type": t, "count": n} for t, n in by_type],
            "closing_soon": [{"provider": p, "name": n, "apply_end": e.isoformat()} for p, n, e in closing],
            "runs": [run_dict(r) for r in recent],
        }

    def request_collect(self, trigger: str = "manual") -> int:
        """지금 다시 수집: DB 함수가 Vault의 토큰으로 Edge Function을 부른다 (비동기, 요청 번호만 돌려줌)."""
        with self._pool.connection() as conn:
            return int(conn.execute("SELECT public.request_scholarship_collect(%s)", (trigger,)).fetchone()[0])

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
                (p95_position(total),),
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
        return stats_dict(total=total, found=found, general=general, errors=errors, avg_ms=avg_ms, p95=p95,
                          fb_total=fb_total, fb_up=fb_up, daily=[(r[0], r[1]) for r in daily_rows],
                          by_version=[tuple(r) for r in version_rows])

    @staticmethod
    def _doc(row: tuple) -> DocumentRow:
        return DocumentRow(row[0], row[1], row[2], row[3], row[4], _iso(row[5]))
