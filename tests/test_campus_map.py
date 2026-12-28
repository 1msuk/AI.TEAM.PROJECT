"""캠퍼스 지도: 위치 API와 카카오맵 키 전달."""

from __future__ import annotations

from dataclasses import replace
from urllib.parse import unquote

import pytest

from app.schools import SCHOOL_CAMPUSES, SCHOOL_CONTACTS, SCHOOL_NAMES


def test_all_campuses(client):
    res = client.get("/api/campuses")
    body = res.json()
    assert res.status_code == 200 and res.headers["cache-control"] == "public, max-age=3600"
    assert body["count"] == 6 and {c["school"] for c in body["items"]} == set(SCHOOL_CONTACTS)


def test_one_campus_has_working_links(client):
    c = client.get("/api/campuses", params={"school": "계명대"}).json()["items"][0]
    assert (c["name"], c["campus"], c["lat"], c["lng"]) == ("계명대학교", "성서캠퍼스", 35.8557, 128.4889)
    assert unquote(c["map_url"]) == "https://map.kakao.com/link/map/계명대학교 성서캠퍼스,35.8557,128.4889"
    assert unquote(c["directions_url"]).startswith("https://map.kakao.com/link/to/계명대학교 성서캠퍼스,")


@pytest.mark.parametrize("school, status", [("서울대", 404), ("  ", 404), ("", 422), ("가" * 41, 422)])
def test_bad_school(client, school, status):
    res = client.get("/api/campuses", params={"school": school})
    assert res.status_code == status and set(res.json()) == {"detail", "code", "retryable"}


def test_coordinates_are_in_daegu_gyeongbuk():
    """위도와 경도를 바꿔 적거나 자릿수를 틀리면 걸린다."""
    assert set(SCHOOL_CAMPUSES) == set(SCHOOL_NAMES)
    for c in SCHOOL_CAMPUSES.values():
        assert 35.6 < c.lat < 36.4 and 128.2 < c.lng < 129.0


def test_map_key_is_optional(settings):
    from fastapi.testclient import TestClient

    from app.main import create_app

    for key, expected in (("", None), ("test-js-key", "test-js-key")):
        with TestClient(create_app(replace(settings, kakao_js_key=key))) as c:
            assert c.get("/api/map-config").json() == {"kakao_js_key": expected}
            assert "test-js-key" not in c.get("/api/campuses").text   # 다른 팀용 응답에는 키를 넣지 않는다
