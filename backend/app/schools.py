"""학교 이름 알아듣기와 학교별 학사 문의처.

학교 자료 파일명 앞부분('대구가톨릭대_휴학복학_안내.pdf' → '대구가톨릭대')이 학교 키다.
학생들은 "대가대", "계대", "경대"처럼 줄여 부르므로, 질문에 나온 학교 이름을 키로 바꾼다.
영어 질문("Keimyung leave of absence")도 같은 키로 바꾼다.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import quote

# 학교 키 -> 학생들이 부르는 이름들. 키 자체도 이름으로 친다.
SCHOOL_ALIASES: dict[str, tuple[str, ...]] = {
    "대구가톨릭대": ("대구가톨릭대학교", "대구가톨릭대", "대구가톨릭", "대구가대", "대가대", "가톨릭대", "DCU",
                  "Daegu Catholic", "Catholic University of Daegu"),
    "경북대": ("경북대학교", "경북대", "경대", "KNU", "Kyungpook"),
    "영남대": ("영남대학교", "영남대", "영대", "Yeungnam"),
    "계명대": ("계명대학교", "계명대", "계대", "Keimyung"),
    "대구대": ("대구대학교", "대구대", "Daegu University"),
    "금오공대": ("금오공과대학교", "금오공과대", "금오공대", "금오공", "Kumoh"),
}

_HANGUL = "가-힣"


def _pattern(alias: str) -> re.Pattern:
    # 영문 이름은 단어 경계로만 인정한다 ("KNU"가 다른 영어 단어 안에 걸리지 않게).
    if alias.isascii():
        return re.compile(rf"\b{re.escape(alias)}\b", re.IGNORECASE)
    # 두 글자 줄임말(경대, 영대, 계대)은 "단계대로"처럼 단어 중간에 잘못 걸리기 쉬워
    # 앞에 한글이 붙어 있지 않을 때만 인정한다. 세 글자 이상은 어디에 있든 인정한다 ("난대가대야").
    if len(alias) <= 2:
        return re.compile(rf"(?<![{_HANGUL}]){re.escape(alias)}", re.IGNORECASE)
    return re.compile(re.escape(alias), re.IGNORECASE)


_PATTERNS = [(key, _pattern(a)) for key, aliases in SCHOOL_ALIASES.items() for a in sorted(aliases, key=len, reverse=True)]


def strip_school_names(text: str, school: str | None) -> str:
    """검색어에서 그 학교의 이름(별칭 포함)을 뺀다 (12-22).

    학교를 정하면 검색 범위가 이미 그 학교 자료로 좁혀지므로, 이름은 순위에 도움이 되지 않는다.
    오히려 '대구가톨릭대'가 대구·구가·가톨·톨릭·릭대 조각으로 나뉘어 '휴학' 같은 핵심 낱말보다 무겁게 계산되고,
    학교 이름을 자주 적은 짧은 자료가 앞에 오던 문제가 있었다. 다 빼서 아무것도 안 남으면 원래 글을 돌려준다.
    """
    if not school or school not in SCHOOL_ALIASES:
        return text
    out = text or ""
    for key, pat in _PATTERNS:
        if key == school:
            out = pat.sub(" ", out)
    out = re.sub(r"\s+", " ", out).strip()
    return out or text


def detect_school(text: str, available: set[str] | None = None) -> str | None:
    """질문에 나온 학교 키를 돌려준다. 없거나 두 학교 이상이 나오면 None (어느 쪽인지 정하지 않음)."""
    found = {key for key, pat in _PATTERNS if pat.search(text or "")}
    if available is not None:
        found &= available
    return found.pop() if len(found) == 1 else None


# ---------------------------------------------------------------------------
# 학교별 학사(휴학·복학·수강) 문의처
#   각 대학 공식 홈페이지·공지에서 2026-12-16에 확인했다. 원문 출처는
#   data/schools/src/<학교>_학사문의처.txt 에 적어 두었고, 같은 내용이 학교 자료 PDF로도 들어가
#   "학사지원팀 전화번호 뭐야?" 같은 질문에도 근거와 함께 답한다.
#   번호가 바뀌면 이 표와 원문 파일을 함께 고친다 (tests/test_schools.py 가 둘이 같은지 확인).
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Contact:
    office: str      # 부서 이름 (한국어)
    phone: str       # 대표로 안내할 번호 하나
    office_en: str   # 영어 질문에 답할 때 쓸 부서 이름


SCHOOL_NAMES: dict[str, str] = {
    "대구가톨릭대": "대구가톨릭대학교", "경북대": "경북대학교", "영남대": "영남대학교",
    "계명대": "계명대학교", "대구대": "대구대학교", "금오공대": "금오공과대학교",
}
SCHOOL_NAMES_EN: dict[str, str] = {
    "대구가톨릭대": "Daegu Catholic University", "경북대": "Kyungpook National University",
    "영남대": "Yeungnam University", "계명대": "Keimyung University", "대구대": "Daegu University",
    "금오공대": "Kumoh National Institute of Technology",
}
SCHOOL_CONTACTS: dict[str, Contact] = {
    "대구가톨릭대": Contact("수업학적팀", "053-850-3574", "Academic Records Team"),
    "경북대": Contact("교무처 학사과", "053-950-2053", "Academic Affairs Division"),
    "영남대": Contact("수업학적팀", "053-810-1064", "Academic Records Team"),
    "계명대": Contact("교무·교직팀(학적)", "053-580-6062", "Academic Affairs Team (student records)"),
    "대구대": Contact("학사지원팀(휴·복학)", "053-850-5133", "Academic Support Team (leave and return)"),
    "금오공대": Contact("교무처 학사관리팀", "054-478-7066", "Academic Management Team"),
}



# ---------------------------------------------------------------------------
# 학교별 캠퍼스 위치 (지도 표시용)
#   학사 부서가 있는 대표 캠퍼스 하나씩. 좌표는 WGS84 위도·경도이며, 2026-12-28에 카카오맵에서
#   표시가 캠퍼스 안에 찍히는지 눈으로 확인했다. 건물 위치가 아니라 캠퍼스 안의 한 지점이다.
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Campus:
    name: str    # 캠퍼스 이름
    lat: float   # 위도
    lng: float   # 경도


SCHOOL_CAMPUSES: dict[str, Campus] = {
    "대구가톨릭대": Campus("효성캠퍼스", 35.91219, 128.80775),
    "경북대": Campus("대구캠퍼스", 35.8888, 128.6103),
    "영남대": Campus("경산캠퍼스", 35.8329, 128.7575),
    "계명대": Campus("성서캠퍼스", 35.8557, 128.4889),
    "대구대": Campus("경산캠퍼스", 35.9018, 128.8489),
    "금오공대": Campus("양호캠퍼스", 36.1457, 128.3936),
}


def campus_info(school: str) -> dict:
    """지도에 필요한 캠퍼스 정보. 카카오맵 링크는 키 없이도 열린다."""
    c = SCHOOL_CAMPUSES[school]
    place = f"{quote(f'{SCHOOL_NAMES[school]} {c.name}')},{c.lat},{c.lng}"
    return {"school": school, "name": SCHOOL_NAMES[school], "campus": c.name, "lat": c.lat, "lng": c.lng,
            "map_url": f"https://map.kakao.com/link/map/{place}",
            "directions_url": f"https://map.kakao.com/link/to/{place}"}


def contact_line(school: str | None, *, english: bool = False, fallback: str = "") -> str:
    """'찾지 못함' 안내 끝에 붙일 문의처 문장. 학교를 모르면 fallback(설정값)을 쓴다."""
    c = SCHOOL_CONTACTS.get(school or "")
    if english:
        if not c:
            return "Please contact your university's academic affairs office."
        return f"Contact: {SCHOOL_NAMES_EN.get(school, school)} {c.office_en}, {c.phone}"
    if not c:
        return fallback
    # 부서 이름에 괄호가 있을 수 있어 "부서(번호)" 대신 "문의: 부서 번호" 꼴로 쓴다
    return f"문의: {SCHOOL_NAMES.get(school, school)} {c.office} {c.phone}"
