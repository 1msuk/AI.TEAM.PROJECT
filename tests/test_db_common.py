"""DB 코드 정리 (12-21): 두 저장소가 같은 메서드를 갖추고, 결과 모양이 같은지 확인한다."""

from __future__ import annotations

import importlib.util

import pytest

from app.db_common import STORE_METHODS, p95_position, stats_dict
from app.pdf_loader import Chunk
from app.store import SCHOOL_OWNER, Store


def test_sqlite_store_has_every_method():
    assert [m for m in STORE_METHODS if not hasattr(Store, m)] == []


@pytest.mark.skipif(importlib.util.find_spec("psycopg") is None, reason="psycopg 없음")
def test_pg_store_has_every_method():
    from app.pg_store import PgStore

    assert [m for m in STORE_METHODS if not hasattr(PgStore, m)] == []


def test_p95_position():
    assert p95_position(0) == 0 and p95_position(1) == 0 and p95_position(20) == 19 and p95_position(100) == 95


def test_stats_dict_empty_and_rates():
    empty = stats_dict(total=0, found=0, general=0, errors=0, avg_ms=0, p95=0, fb_total=0, fb_up=0,
                       daily=[], by_version=[])
    assert empty["found_rate"] is None and empty["helpful_rate"] is None and empty["daily"] == []
    s = stats_dict(total=4, found=2, general=1, errors=1, avg_ms=1234.6, p95=3000, fb_total=2, fb_up=1,
                   daily=[("2026-12-21", 4)], by_version=[("v3", 4, 0.5, 1234.4)])
    assert (s["found_rate"], s["not_found_rate"], s["general_rate"], s["error_rate"]) == (0.5, 0.25, 0.25, 0.25)
    assert s["avg_latency_ms"] == 1235 and s["helpful_rate"] == 0.5
    assert s["daily"] == [{"date": "2026-12-21", "questions": 4}]
    assert s["by_prompt_version"] == [{"prompt_version": "v3", "questions": 4, "found_rate": 0.5, "avg_latency_ms": 1234}]


def test_sqlite_stats_and_logs_after_cleanup(tmp_path):
    st = Store(tmp_path / "t.db")
    st.add_document(SCHOOL_OWNER, "school", "학칙.pdf", 1, "h1", [Chunk(1, 0, "휴학 신청")])
    ids = [st.add_log(owner_id="u", scope="all", user_input=f"q{i}", ai_output="a", found=i % 2 == 0, sources=[],
                      latency_ms=100 * (i + 1), prompt_version="v3", generator="g", verified=None,
                      error="x" if i == 3 else None, answer_mode="general" if i == 1 else None) for i in range(4)]
    st.upsert_feedback(ids[0], "u", 1, "좋아요")
    st.upsert_feedback(ids[0], "v", -1, None)
    s = st.stats()
    assert s["questions"] == 4 and s["found_rate"] == 0.5 and s["general_rate"] == 0.25 and s["error_rate"] == 0.25
    assert s["p95_latency_ms"] == 400 and s["avg_latency_ms"] == 250 and s["helpful_rate"] == 0.5
    assert s["by_prompt_version"][0]["questions"] == 4
    first = st.recent_logs()[-1]
    assert first["feedback"] == {"up": 1, "down": 1, "comments": ["좋아요"]}
    st.set_setting("notice", "x", "admin"); st.set_setting("notice", "y", "admin")
    assert st.get_setting("notice") == "y"
    assert st.delete_log(ids[0]) and not st.delete_log(ids[0])
    assert len(st.recent_logs()) == 3
    st.close()
