"""외부 API로 수집한 장학금(한국장학재단 학자금 지원정보)을 챗봇 근거로 쓰기 (2026-12-29).

수집은 Supabase(pg_cron → Edge Function `collect-scholarships`)가 1시간마다 하고, 이 모듈은 읽기만 한다.
"지금 신청할 수 있는 장학금 있어?"처럼 모집 중인 장학금을 묻는 질문에만, 학교 자료 근거 뒤에 최대 3개를 덧붙인다.
학교 자료 질문("계명대 성적장학금 기준")에는 붙이지 않는다.
"""

from __future__ import annotations

import re
from datetime import date

from .retriever import IndexedChunk, SearchHit
from .schools import detect_school

EXTERNAL_DOC_ID = "ext:scholarships"   # 근거의 document_id. 'ext:'로 시작하면 공개 자료(대시보드에서 가리지 않음)
SOURCE_NAME = "한국장학재단 학자금지원정보"
SOURCE_URL = "https://www.data.go.kr/data/15028252/fileData.do"

# 모집 중인 장학금을 찾는 질문: '장학' + (신청 가능·모집·지금·추천·외부·지역 …)
_ASK_RE = re.compile(
    r"장학.*(신청\s*(할|가능|하)|받을\s*수|모집|지금|현재|요즘|이번\s*달|마감|외부|교외|재단|지자체|지역|시청|도청|"
    r"추천|찾아|알려|뭐\s*있|어떤|있어|있나|있을까)|"
    r"(외부|교외|재단|지자체|지역|시청|도청)\s*장학"
)
# 조건이 아닌 말(묻는 방식·동사): 이 말로 시작하는 낱말은 검색 조건에서 뺀다 ("신청할", "있어?", "알려줘" …)
_STOP_PREFIX = ("장학", "신청", "가능", "지금", "현재", "요즘", "있", "알려", "추천", "어떤", "어느", "받", "모집", "중인",
                "하는", "할", "외부", "교외", "찾", "뭐", "무슨", "좀", "내가", "제가", "저는", "나는", "이번", "언제",
                "마감", "기간", "정보", "목록", "보여", "지역", "학생", "대학생", "우리")
# 우리 서비스의 6개 대학은 모두 대구·경북이라, 지역 조건이 대구·경북인 장학금을 앞에 둔다
_LOCAL_RE = re.compile(
    r"대구|경북|경상북도|포항|경주|김천|안동|구미|영주|영천|상주|문경|경산|의성|청송|영양|영덕|청도|고령|성주|칠곡|"
    r"예천|봉화|울진|울릉|군위|달성")


def asks_open_scholarship(question: str) -> bool:
    return bool(_ASK_RE.search(question or ""))


def _words(question: str) -> list[str]:
    words = re.findall(r"[가-힣A-Za-z0-9]{2,}", question or "")
    out = []
    for w in words:
        w = re.sub(r"(은|는|이|가|을|를|에|의|도|로|으로|에서|이랑|하고|요)$", "", w)
        # 학교 이름("계명대")은 조건이 아니다: 6개 대학이 모두 대구·경북이라 지역 가산점으로 이미 반영된다
        if len(w) >= 2 and not w.startswith(_STOP_PREFIX) and not detect_school(w):
            out.append(w)
    return out


# 장학금 이름으로 물을 때 이름이 아닌 말 ("대상은?", "지원금액은?", "한도는 얼마야?")
_DETAIL_PREFIX = ("대상", "지원", "금액", "한도", "얼마", "조건", "자격", "서류", "기준", "방법", "내용", "혜택", "선발",
                  "인원", "장학생", "주는", "되는", "돼", "해줘", "뭐야", "뭔가", "인가")


def _norm(text: str) -> str:
    return re.sub(r"[^가-힣a-z0-9]", "", (text or "").lower())


def mentioned(rows: list[dict], question: str, limit: int = 3) -> list[dict]:
    """질문이 수집한 장학금을 이름으로 가리키면 그 장학금 ("귀농인 자녀 장학금 대상은?", "나라사랑대출 한도는?").

    AI가 만든 '이어서 물어보기'는 앞 답변의 외부 장학금 이름을 그대로 넣어 묻는다. 이런 질문은 '모집 중인 장학금'을
    찾는 말투가 아니라서 asks_open_scholarship()에 걸리지 않으므로, 이름이 맞는지 따로 본다.
    학교 이름이 들어간 질문("계명대 성적장학금 기준")은 학교 자료 질문이므로 여기서는 보지 않는다.
    """
    if detect_school(question):
        return []
    q = _norm(question)
    words = [_norm(w) for w in _words(question) if not w.startswith(_DETAIL_PREFIX)]
    words = [w for w in words if len(w) >= 2]
    scored = []
    for r in rows:
        core = _norm(re.sub(r"\(.*?\)", "", str(r.get("name") or "")))   # 괄호 뺀 이름
        full = _norm(f"{r.get('provider') or ''}{r.get('name') or ''}")
        if len(core) >= 4 and core in q:
            score = 100                                   # 이름 전체가 질문에 있음
        else:
            hit = sum(1 for w in words if w in full)
            if not words or hit < max(1, -(-len(words) * 3 // 5)):   # 질문 낱말의 60% 이상이 이름·기관에 있어야
                continue
            score = hit
        scored.append((score, r))
    scored.sort(key=lambda x: -x[0])
    return [r for _, r in scored[:limit]]


def is_open(row: dict, today: date) -> bool:
    """모집 중이거나 곧 시작: 종료일이 오늘 이후. 날짜가 없는 상시 모집도 포함."""
    end = row.get("apply_end")
    return end is None or end >= today


def rank(rows: list[dict], question: str, today: date, limit: int = 3) -> list[dict]:
    """질문 낱말이 많이 겹치고, 대구·경북 장학금이고, 마감이 가까운 순."""
    words = _words(question)
    scored = []
    for r in rows:
        if not is_open(r, today):
            continue
        hay = " ".join(str(r.get(k) or "") for k in (
            "provider", "name", "provider_type", "univ_type", "grade_type", "major_type", "special_qualification",
            "residency", "support_detail", "income_criteria", "grade_criteria"))
        match = sum(1 for w in words if w in hay)
        if words and not match:
            continue   # 질문에 조건(예: '이공계', '다자녀')이 있는데 하나도 안 맞으면 뺀다
        local = 1 if _LOCAL_RE.search(f"{r.get('residency') or ''} {r.get('provider') or ''}") else 0
        started = r.get("apply_start") is None or r["apply_start"] <= today
        end = r.get("apply_end") or date.max
        scored.append(((-match, -local, not started, end), r))
    scored.sort(key=lambda x: x[0])
    return [r for _, r in scored[:limit]]


def _field(label: str, value, limit: int = 300) -> str:
    text = str(value or "").strip()
    return f"{label}: {text[:limit]}" if text else ""


def to_hit(row: dict) -> SearchHit:
    start, end = row.get("apply_start"), row.get("apply_end")
    period = f"{start or '?'} ~ {end or '?'}" if (start or end) else "기간 정보 없음(상시 또는 기관 공지 확인)"
    lines = [
        f"[외부 장학금] {row.get('provider')} · {row.get('name')}",
        f"모집기간: {period}",
        _field("운영기관 구분", row.get("provider_type"), 60),
        _field("대상", " / ".join(str(row.get(k)) for k in ("univ_type", "grade_type", "major_type") if row.get(k)), 200),
        _field("성적기준", row.get("grade_criteria")),
        _field("소득기준", row.get("income_criteria")),
        _field("지원내역", row.get("support_detail")),
        _field("특정자격", row.get("special_qualification")),
        _field("지역거주", row.get("residency")),
        _field("선발인원", row.get("selection_count"), 100),
        _field("자격제한", row.get("restriction")),
        _field("제출서류", row.get("documents")),
        _field("홈페이지", row.get("homepage"), 200),
    ]
    text = "\n".join(line for line in lines if line)
    chunk = IndexedChunk(chunk_id=-int(row["id"]), document_id=EXTERNAL_DOC_ID,
                         filename=f"{SOURCE_NAME} ({row.get('source_file') or ''} 기준)", page=1, text=text)
    return SearchHit(chunk, 1.0, 1.0)
