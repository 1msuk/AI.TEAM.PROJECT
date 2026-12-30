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

# 모집 중인 학교 밖 장학금을 찾는 질문. 표현은 세 묶음으로 관리한다 (새 표현은 여기에 추가하고 테스트에도 넣는다).
#  OUTSIDE: 학교 밖이라는 말 — "대외 장학금", "재단 장학금", "고향 시청 장학금"
#  WHEN:    지금 받을 수 있는 걸 찾는 말 — "신청할 수 있는", "모집 중인", "추천해줘", "뭐 있어?"
#  AID:     '장학'이라는 말 없이 학비 지원을 찾는 말 — "등록금 지원 받을 수 있는 곳", "생활비 지원 뭐 있어?"
_OUTSIDE = (r"외부|교외|대외|학외|학교\s*(밖|외)|교\s*밖|민간|사설|사립\s*재단|재단|장학회|장학\s*단체|복지\s*재단|"
            r"기업|회사|은행|공기업|공공\s*기관|국가\s*기관|정부|지자체|지방\s*자치|시청|도청|군청|구청|시\s*장학|"
            r"도\s*장학|지역|지역\s*인재|향토|고향|출신\s*지역|시민|도민|군민|구민|동문회|종교\s*단체")
_WHEN = (r"신청\s*(할|가능|하|되|받)|받을\s*(수|만)|받을래|지원\s*(가능|할\s*수|하는)|해당\s*(되|하)|자격\s*(되|있|맞)|"
         r"조건\s*(되|맞)|모집|공고|공모|선발|접수|진행\s*중|열린|열려|올라온|새로\s*나온|지금|현재|요즘|최근|이번\s*(주|달|학기)|"
         r"다음\s*(주|달|학기)|방학|마감|추천|찾아|알려|소개|정리|모아|뭐\s*(있|가\s*있)|어떤|무슨|있어|있나|있을까|있는지|"
         r"목록|리스트|종류")
_AID = r"(학자금|등록금|학비|생활비|생계비|교육비|주거비|월세)\s*(지원|보조|대출|융자)"
_ASK_RE = re.compile(
    rf"장학.*({_WHEN}|{_OUTSIDE})|({_WHEN}).*장학|({_OUTSIDE})\s*\S{{0,4}}\s*(장학|학자금)|"
    rf"{_AID}.*(있|뭐|어디|알려|추천|받|찾|모집|신청|어떤|종류)"
)
# 학교 안 장학금을 콕 집은 질문은 학교 PDF로 답한다 ("교내 장학금 종류는?", "성적장학금 기준")
# 서류·규정·기준·중복 수혜처럼 제도 내용을 묻는 말도 학교 자료 질문이다 (이름으로 콕 집으면 mentioned()가 따로 찾음)
_SCHOOL_ONLY_RE = re.compile(r"교내|학과\s*장학|성적\s*장학|우리\s*학교\s*장학|서류|규정|기준|중복|수혜|환수|반납|"
                             r"소득\s*분위|학점\s*이상|성적\s*이상")
# 조건이 아닌 말(묻는 방식·동사): 이 말로 시작하는 낱말은 검색 조건에서 뺀다 ("신청할", "있어?", "알려줘" …)
_STOP_PREFIX = ("장학", "신청", "가능", "지금", "현재", "요즘", "있", "알려", "추천", "어떤", "어느", "받", "모집", "중인",
                "하는", "할", "외부", "교외", "찾", "뭐", "무슨", "좀", "내가", "제가", "저는", "나는", "이번", "언제",
                "마감", "기간", "정보", "목록", "보여", "지역", "학생", "대학생", "우리",
                # '재단에서 주는 장학금'의 재단은 조건이 아니라 '교외 장학금'이라는 뜻 (이름에 재단이 든 것만 고르면 엉뚱해짐)
                "재단", "기관", "단체", "주는", "다른", "딴", "나머지", "말고", "외에", "밖에",
                "대외", "학외", "민간", "사설", "학교", "기업", "회사", "은행", "향토", "고향", "출신", "시민", "도민",
                "군민", "구민", "동문", "종교", "공고", "공모", "선발", "접수", "진행", "열린", "열려", "올라온", "새로",
                "최근", "다음", "방학", "소개", "정리", "모아", "종류", "해당", "자격", "조건", "지원")
# 우리 서비스의 6개 대학은 모두 대구·경북이라, 지역 조건이 대구·경북인 장학금을 앞에 둔다
_LOCAL_RE = re.compile(
    r"대구|경북|경상북도|포항|경주|김천|안동|구미|영주|영천|상주|문경|경산|의성|청송|영양|영덕|청도|고령|성주|칠곡|"
    r"예천|봉화|울진|울릉|군위|달성")


def asks_open_scholarship(question: str) -> bool:
    q = question or ""
    if _SCHOOL_ONLY_RE.search(q) and not re.search(_OUTSIDE, q):
        return False
    return bool(_ASK_RE.search(q))


# "대학장학금말고", "교내 말고": '말고' 앞의 말은 원하지 않는 것이라 조건 낱말에서 뺀다
_NOT_RE = re.compile(r"\S+\s*말고")
# 다른 것을 더 보여 달라는 말
_MORE_RE = re.compile(r"다른|딴|더\s*(있|없|알려|보여|추천)|또\s*(있|없|뭐)|나머지|그\s*외|그\s*밖")
# 대출·학자금을 묻지 않으면 장학금(상품구분 '장학금')을 먼저
_LOAN_RE = re.compile(r"대출|학자금|융자|생활비")


def asks_more(question: str) -> bool:
    return bool(_MORE_RE.search(question or ""))


def shown_in(row: dict, text: str) -> bool:
    """이 장학금이 앞 답변(text)에 이미 나왔는지 (이름으로 비교)."""
    if not text:
        return False
    hay, name = _norm(text), str(row.get("name") or "")
    core, whole = _norm(re.sub(r"\(.*?\)", "", name)), _norm(name)
    if len(core) < 5:   # '장학생'처럼 흔한 이름은 학교 답변에도 나오므로 운영기관 이름까지 있어야 한다
        return bool(core) and core in hay and _norm(str(row.get("provider") or "")) in hay
    return core in hay or whole in hay


# "다른거", "다른 장학금 더 있어?", "나머지는?"처럼 다른 것을 달라는 말뿐인 질문인지.
# "다른 학과로 전과하려면?"처럼 새 주제가 들어 있으면 아니다 (아래 말들을 지우고 남는 글자가 있음).
_MORE_ONLY_RE = re.compile(
    r"그럼|그러면|근데|혹시|이거|그거|이것|그것|말고|또\s*다른|다른|딴|더|또|나머지|그\s*외|그\s*밖|장학금|장학|종류|"
    r"거|건|것|게|데|곳|없어|없나|없을까|없니|있어|있나|있을까|있니|있는지|알려\s*줘|알려|보여\s*줘|보여|추천해\s*줘|추천|"
    r"말해\s*줘|찾아\s*줘|뭐|좀|줘|요|에는|에|는|은|도|를|을|로")


def wants_only_more(question: str) -> bool:
    return asks_more(question) and not _norm(_MORE_ONLY_RE.sub("", question or ""))


def topic_before(turns: list[dict]) -> str | None:
    """'다른거' 앞에서 이야기하던 장학금 질문. 외부 장학금 이야기가 아니었으면 None, 너무 앞이라 기록에 없으면 ''."""
    for t in reversed(turns):
        if not wants_only_more(t.get("q", "")):
            return t.get("q", "")
    return "" if turns else None


def describe(row: dict) -> str:
    """AI 없이 자료 그대로 보여 주는 장학금 한 건."""
    end = row.get("apply_end")
    support = " / ".join(x.strip() for x in str(row.get("support_detail") or "").split("○") if x.strip())
    support = support.split("※")[0].strip(" /")
    lines = [f"{row.get('provider')} {row.get('name')}",
             f"* 모집기간: {row.get('apply_start') or '?'} ~ {end}" if end else "* 모집기간: 정보 없음(기관 공지 확인)"]
    if support:
        lines.append(f"* 지원내역: {support[:120]}{'…' if len(support) > 120 else ''}")
    residency = str(row.get("residency") or "").replace("○", "").strip()
    if residency and residency != "해당없음":
        lines.append(f"* 지역 조건: {residency[:100]}{'…' if len(residency) > 100 else ''}")
    return "\n".join(lines)


def _words(question: str) -> list[str]:
    words = re.findall(r"[가-힣A-Za-z0-9]{2,}", _NOT_RE.sub(" ", question or ""))
    out = []
    for w in words:
        w = re.sub(r"(은|는|이|가|을|를|에|의|도|로|으로|에서|이랑|하고|요|말고)$", "", w)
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


# 지역·기관·비용 낱말은 '맞으면 앞으로'만 하고 걸러 내지 않는다 ("대구시 장학금", "생활비 지원"에 꼭 맞는 게 없어도
# 모집 중인 다른 장학금은 보여 주고, AI가 '대구시 장학금은 지금 없다'고 말할 수 있게)
_SOFT_RE = re.compile(r"^(대구|경북|경상북도|서울|부산|인천|광주|대전|울산|세종|경기|강원|충북|충남|전북|전남|경남|제주|"
                      r"\S+시|\S+도|\S+군|\S+구|\S+청|등록금|학비|생활비|생계비|교육비|주거비|월세)$")


def rank(rows: list[dict], question: str, today: date, limit: int = 3) -> list[dict]:
    """질문 조건 낱말이 겹치고(필수), 지역·비용 낱말이 겹치고(가산), 대구·경북이고, 마감이 가까운 순."""
    all_words = _words(question)
    words = [w for w in all_words if not _SOFT_RE.match(w)]
    soft = [w for w in all_words if _SOFT_RE.match(w)]
    want_loan = bool(_LOAN_RE.search(question or ""))
    scored = []
    for r in rows:
        if not is_open(r, today):
            continue
        hay = " ".join(str(r.get(k) or "") for k in (
            "provider", "name", "provider_type", "univ_type", "grade_type", "major_type", "special_qualification",
            "residency", "support_detail", "income_criteria", "grade_criteria", "product_type"))
        match = sum(1 for w in words if w in hay)
        if words and not match:
            continue   # 질문에 조건(예: '이공계', '다자녀')이 있는데 하나도 안 맞으면 뺀다
        match += sum(1 for w in soft if w in hay or w.rstrip("시도군구청") in hay)
        local = 1 if _LOCAL_RE.search(f"{r.get('residency') or ''} {r.get('provider') or ''}") else 0
        started = r.get("apply_start") is None or r["apply_start"] <= today
        end = r.get("apply_end") or date.max
        kind_off = (r.get("product_type") == "학자금") != want_loan   # 장학금을 물었는데 대출이면 뒤로
        scored.append(((kind_off, -match, -local, not started, end), r))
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
