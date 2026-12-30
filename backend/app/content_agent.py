"""장학금 소식 콘텐츠 제작 Agent (2026-12-30, DAY 11 Agent 설계 활동지 구현).

수집해 둔 장학금(Supabase scholarships 표)에서 지금 신청할 수 있는 장학금을 골라
'이번 주 장학금' 콘텐츠(게시글·공지 배너 문구·카드뉴스 문안)를 만들고 관리자 승인 대기로 저장한다.
게시(공지 배너 반영)는 관리자가 승인 버튼을 눌렀을 때만 한다. Agent는 장학금 표를 읽기만 한다.

[실행 시나리오 = 활동지 03]
    목표 이해 → 계획 수립 → 행동(도구 호출) → 관찰 → 재판단·재계획 → 종료·결과 전달 / 실패·승인 대기
    각 단계는 trace에 남겨 관리자 화면에 그대로 보여 준다.

[도구 = 활동지 02]
    도구 1  open_scholarships  모집 중 장학금 조회 (DB 읽기 전용)
    도구 2  writer.write       문안 생성 (Gemini). 없거나 실패하면 대체 처리(표 형식 템플릿)
    도구 3  check_facts        사실 대조 검사: 문안 속 날짜·금액이 원본에 있는지
    저장    add_content_post   승인 대기 저장 (실패해도 결과는 화면에서 복사·다운로드 가능)

[실행 제한 = 활동지 01]
    장학금 최대 5개, AI 호출 최대 3번(생성 1 + 고쳐 쓰기 2), 실행 60초, 버튼 실행은 하루 3번.
"""

from __future__ import annotations

import json
import logging
import re
import time
from datetime import date, datetime, timedelta, timezone

from . import scholarships

log = logging.getLogger("app.content_agent")

KST = timezone(timedelta(hours=9))
MAX_ITEMS = 5
MAX_AI_CALLS = 3
MAX_SECONDS = 60
DAILY_MANUAL_RUNS = 3
STALE_HOURS = 24
CARD_MIN_ITEMS = 4          # 장학금이 3개 이하면 카드뉴스 없이 게시글·배너만 만든다
BANNER_MAX = 120            # 공지 배너는 300자까지지만 한 줄로 읽히게 짧게
WEEKDAYS = "월화수목금토일"

STAGES = {
    "goal": "목표 이해", "plan": "계획 수립", "act": "행동 / 도구 호출", "observe": "관찰",
    "replan": "재판단 / 재계획", "finish": "종료 / 결과 전달", "wait": "실패 / 승인 대기",
}


class AgentLimitError(Exception):
    """하루 실행 횟수 초과 (화면에 429로 안내)."""


class Trace:
    """실행 과정 기록. 관리자 화면의 '실행 과정' 목록이 된다."""

    def __init__(self) -> None:
        self.started = time.monotonic()
        self.steps: list[dict] = []

    def elapsed(self) -> float:
        return time.monotonic() - self.started

    def add(self, stage: str, title: str, detail: str = "", status: str = "ok") -> None:
        self.steps.append({"stage": stage, "label": STAGES[stage], "title": title, "detail": detail,
                           "status": status, "ms": int(self.elapsed() * 1000)})
        log.info("[콘텐츠 Agent] %s · %s %s", STAGES[stage], title, detail)


# ---------------------------------------------------------------- 도구 1 결과 고르기
_URL_RE = re.compile(r"^https?://\S+$")
_NATIONAL_RE = re.compile(r"전국|제한\s*없|해당\s*없|무관|^\s*없음\s*$|^\s*-\s*$")


def _as_date(value) -> date | None:
    if value is None or isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _region(row: dict) -> str:
    """'local'(대구·경북) / 'national'(지역 조건 없음) / 'other'(다른 지역만)."""
    residency = str(row.get("residency") or "").strip()
    if scholarships._LOCAL_RE.search(f"{residency} {row.get('provider') or ''}"):
        return "local"
    if not residency or _NATIONAL_RE.search(residency):
        return "national"
    return "other"


def select_items(rows: list[dict], today: date, prefer: list[str] | None = None,
                 limit: int = MAX_ITEMS) -> tuple[list[dict], dict]:
    """모집 중 + 종료일·홈페이지 있음 + 대구·경북 또는 전국 대상 → (우선 조건, 마감 임박, 지역) 순 최대 limit개."""
    dropped = {"종료일 없음": 0, "홈페이지 없음": 0, "다른 지역 대상": 0, "모집 끝남": 0}
    picked = []
    for r in rows:
        end = _as_date(r.get("apply_end"))
        if end is None:
            dropped["종료일 없음"] += 1
            continue
        if end < today:
            dropped["모집 끝남"] += 1
            continue
        if not _URL_RE.match(str(r.get("homepage") or "").strip()):
            dropped["홈페이지 없음"] += 1
            continue
        region = _region(r)
        if region == "other":
            dropped["다른 지역 대상"] += 1
            continue
        hay = " ".join(str(r.get(k) or "") for k in (
            "name", "provider", "univ_type", "grade_type", "major_type", "special_qualification", "support_detail"))
        match = sum(1 for w in (prefer or []) if w and w in hay)
        picked.append(((-match, end, 0 if region == "local" else 1, str(r.get("name") or "")), r, region))
    picked.sort(key=lambda x: x[0])
    return [dict(r, _region=reg) for _, r, reg in picked[:limit]], {k: v for k, v in dropped.items() if v}


def _md(d: date, today: date | None = None) -> str:
    """'12월 31일(목)'. 기준 날짜와 연도가 다르면 연도를 붙인다 ('2025년 12월 24일(수)') - 12-30 실제 실행에서 발견."""
    year = f"{d.year}년 " if today and d.year != today.year else ""
    return f"{year}{d.month}월 {d.day}일({WEEKDAYS[d.weekday()]})"


def item_view(row: dict, today: date) -> dict:
    """화면·문안에 쓰는 장학금 한 개 (원본 값만 사용)."""
    start, end = _as_date(row.get("apply_start")), _as_date(row.get("apply_end"))
    target = " · ".join(str(row.get(k)).strip() for k in ("univ_type", "grade_type", "major_type",
                                                           "special_qualification") if row.get(k))
    return {
        "key": str(row.get("id") or ""), "provider": str(row.get("provider") or "").strip(),
        "name": str(row.get("name") or "").strip(), "target": target[:200],
        "support": str(row.get("support_detail") or "").strip()[:300],
        "residency": str(row.get("residency") or "").strip()[:100], "region": row.get("_region", ""),
        "apply_start": start.isoformat() if start else None, "apply_end": end.isoformat(),
        "start_text": _md(start, today) if start else "", "deadline_text": _md(end, today), "dday": (end - today).days,
        "homepage": str(row.get("homepage") or "").strip(), "source_file": str(row.get("source_file") or ""),
    }


# ---------------------------------------------------------------- 도구 3: 사실 대조 검사
_DATE_PATTERNS = (
    re.compile(r"(?:\d{4})\s*[-./년]\s*(\d{1,2})\s*[-./월]\s*(\d{1,2})"),
    re.compile(r"(\d{1,2})\s*월\s*(\d{1,2})\s*일"),
    re.compile(r"(?<![\d.])(\d{1,2})\s*/\s*(\d{1,2})(?![\d/])"),
)
_AMOUNT_RE = re.compile(r"(\d[\d,]*(?:\.\d+)?)\s*(만\s*원|천\s*원|억\s*원|억|만원|원|%|퍼센트)")
_DDAY_RE = re.compile(r"D\s*-\s*(\d+)", re.I)


def _dates_in(text: str) -> set[tuple[int, int]]:
    out = set()
    for pat in _DATE_PATTERNS:
        for m in pat.finditer(text or ""):
            out.add((int(m.group(1)), int(m.group(2))))
    return out


def _numbers_in(text: str) -> set[str]:
    return {n.replace(",", "") for n in re.findall(r"\d[\d,]*(?:\.\d+)?", text or "")}


def allowed_facts(row: dict, today: date) -> dict:
    """원본 한 개에서 써도 되는 날짜·숫자·D-day."""
    raw = " ".join(str(v) for k, v in row.items() if not str(k).startswith("_") and v is not None)
    dates = _dates_in(raw)
    for k in ("apply_start", "apply_end"):
        d = _as_date(row.get(k))
        if d:
            dates.add((d.month, d.day))
    end = _as_date(row.get("apply_end"))
    return {"dates": dates | {(today.month, today.day)}, "numbers": _numbers_in(raw),
            "ddays": {(end - today).days} if end else set()}


def merge_facts(facts: list[dict]) -> dict:
    out = {"dates": set(), "numbers": set(), "ddays": set()}
    for f in facts:
        for k in out:
            out[k] |= f[k]
    return out


def check_facts(text: str, facts: dict) -> list[str]:
    """원본에 없는 날짜·금액·비율·D-day 목록. 빈 목록이면 통과."""
    problems = []
    for m, d in sorted(_dates_in(text)):
        if (m, d) not in facts["dates"]:
            problems.append(f"날짜 {m}월 {d}일")
    for num, unit in _AMOUNT_RE.findall(text or ""):
        if num.replace(",", "") not in facts["numbers"]:
            problems.append(f"금액·비율 {num}{unit.replace(' ', '')}")
    for n in _DDAY_RE.findall(text or ""):
        if int(n) not in facts["ddays"]:
            problems.append(f"D-{n}")
    return problems


# ---------------------------------------------------------------- 대체 처리: 표 형식 템플릿 (AI 없이 원본 값만)
def template_texts(items: list[dict]) -> dict:
    first = min(items, key=lambda x: x["dday"])
    n = len(items)
    return {
        "title": f"이번 주 신청 가능한 장학금 {n}개",
        "intro": f"지금 신청할 수 있는 대구·경북·전국 대상 장학금 {n}개를 마감이 가까운 순서로 모았어요.",
        "banner": f"📢 이번 주 신청 가능한 장학금 {n}개 · 가장 빠른 마감 {first['deadline_text']} — "
                  "학사톡에 '지금 신청할 수 있는 장학금'을 물어보세요",
        "summaries": [template_summary(it) for it in items],
        "cover": f"이번 주 신청 가능한 장학금 {n}개",
        "closing": "신청 전 기관 홈페이지에서 자격과 제출 서류를 꼭 확인하세요",
    }


def template_summary(it: dict) -> str:
    parts = []
    if it["target"]:
        parts.append(f"대상: {it['target'][:60]}")
    parts.append(f"지원: {it['support'][:60]}" if it["support"] else "지원 내용: 기관 홈페이지에서 확인")
    return " / ".join(parts)


# ---------------------------------------------------------------- 도구 2: 문안 생성 (Gemini)
WRITER_SYSTEM = """너는 대구·경북 대학생에게 장학금 소식을 알려 주는 '학사톡'의 콘텐츠 작성자다.
규칙:
1. [장학금 자료]에 적힌 내용만 쓴다. 금액·날짜·자격을 지어내거나 바꾸지 않는다. 자료에 없는 내용은 '기관 홈페이지에서 확인'이라고 쓴다.
2. 날짜와 금액은 자료에 적힌 숫자를 그대로 쓴다. 날짜는 'M월 D일' 형식으로 쓴다. 날짜가 꼭 필요하지 않으면 쓰지 않는다.
3. 학생에게 말하듯 친근한 존댓말(~해요)로 짧게 쓴다. 과장하거나 '무조건 받을 수 있다'처럼 단정하지 않는다.
4. 아래 JSON 하나만 출력한다. 다른 글, 코드 블록 표시는 쓰지 않는다.
{"title": "게시글 제목, 30자 이내",
 "intro": "게시글 첫 문단, 2문장 이내",
 "banner": "공지 배너 한 줄, 80자 이내",
 "summaries": ["장학금 1의 대상과 지원 내용 요약, 60자 이내", "장학금 2 …"],
 "cover": "카드뉴스 첫 장 문구, 25자 이내",
 "closing": "카드뉴스 마지막 장 문구, 40자 이내"}
summaries는 [장학금 자료]의 번호 순서대로, 장학금 수와 같은 개수로 쓴다."""


def writer_prompt(items: list[dict], today: date, fix_notes: list[str] | None = None) -> str:
    lines = [f"[기준 날짜] {today.year}년 {_md(today)}", f"[장학금 자료] 모두 {len(items)}개"]
    for i, it in enumerate(items, 1):
        period = f"{it['start_text']} ~ {it['deadline_text']}" if it["start_text"] else f"~ {it['deadline_text']}"
        lines += [f"{i}. 운영기관: {it['provider']}", f"   상품명: {it['name']}",
                  f"   대상: {it['target'] or '자료에 없음'}", f"   지원 내역: {it['support'] or '자료에 없음'}",
                  f"   거주 조건: {it['residency'] or '자료에 없음'}", f"   모집 기간: {period} (마감까지 {it['dday']}일)"]
    if fix_notes:
        lines.append("[고칠 점] 앞에서 쓴 글에 자료에 없는 값이 있었어요: " + ", ".join(fix_notes[:10])
                     + ". 자료에 있는 값만 쓰거나 그 부분을 빼고 처음부터 다시 써 주세요.")
    return "\n".join(lines)


def parse_writer_output(text: str, n_items: int) -> dict:
    """모델 출력(JSON) → 필드 dict. 형식이 틀리면 ValueError."""
    body = (text or "").strip()
    body = re.sub(r"^```(?:json)?\s*|\s*```$", "", body)
    start, end = body.find("{"), body.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("JSON이 없음")
    data = json.loads(body[start:end + 1])
    out = {}
    for k in ("title", "intro", "banner", "cover", "closing"):
        v = data.get(k)
        if not isinstance(v, str) or not v.strip():
            raise ValueError(f"{k} 없음")
        out[k] = v.strip()
    sums = data.get("summaries")
    if not isinstance(sums, list) or len(sums) != n_items or not all(isinstance(x, str) and x.strip() for x in sums):
        raise ValueError("summaries 개수가 맞지 않음")
    out["summaries"] = [x.strip() for x in sums]
    if len(out["banner"]) > BANNER_MAX:
        raise ValueError("배너 문구가 너무 김")
    return out


def find_problems(texts: dict, facts: list[dict]) -> tuple[dict[str, list[str]], dict[int, list[str]]]:
    """(공통 문구 문제, 장학금별 요약 문제). 요약은 그 장학금 원본으로만 검사한다."""
    common_facts = merge_facts(facts)
    common = {k: p for k in ("title", "intro", "banner", "cover", "closing")
              if (p := check_facts(texts[k], common_facts))}
    per_item = {i: p for i, s in enumerate(texts["summaries"]) if (p := check_facts(s, facts[i]))}
    return common, per_item


# ---------------------------------------------------------------- 결과 만들기
def build_payload(items: list[dict], texts: dict, today: date, mode: str, warnings: list[str],
                  data_note: str) -> dict:
    blocks = [texts["intro"], ""]
    for i, it in enumerate(items, 1):
        period = f"{it['start_text']} ~ {it['deadline_text']}" if it["start_text"] else f"~ {it['deadline_text']}"
        blocks += [f"{i}. {it['name']} ({it['provider']})", f"- {texts['summaries'][i - 1]}",
                   f"- 모집 기간: {period} · 마감까지 D-{it['dday']}", f"- 신청: {it['homepage']}", ""]
    blocks.append(f"※ {scholarships.SOURCE_NAME} 자료로 만들었어요{data_note}. "
                  "신청 전 기관 홈페이지에서 자격과 제출 서류를 꼭 확인하세요.")
    cards = []
    if len(items) >= CARD_MIN_ITEMS:
        cards.append(texts["cover"])
        for i, it in enumerate(items, 1):
            cards.append(f"{i}. {it['name']}\n{it['provider']}\n{texts['summaries'][i - 1]}\n"
                         f"마감 {it['deadline_text']} · D-{it['dday']}")
        cards.append(f"{texts['closing']}\n학사톡에 '지금 신청할 수 있는 장학금'을 물어보세요")
    return {
        "title": texts["title"], "post": "\n".join(blocks).strip(), "banner": texts["banner"], "cards": cards,
        "items": items, "base_date": today.isoformat(), "generated_with": mode, "warnings": warnings,
    }


def _data_note(status: dict | None, now: datetime) -> tuple[str, str | None]:
    """(본문에 붙일 기준 시각, 오래된 데이터 경고)."""
    last = (status or {}).get("last_success_at")
    if not last:
        return "", "최근 수집 성공 기록을 확인하지 못했어요. 수집 현황을 확인해 주세요."
    try:
        t = datetime.fromisoformat(str(last).replace("Z", "+00:00"))
    except ValueError:
        return "", None
    note = f" (수집 {t.astimezone(KST):%m월 %d일 %H:%M} 기준)"
    if now - t > timedelta(hours=STALE_HOURS):
        return note, f"장학금 데이터가 {STALE_HOURS}시간 넘게 갱신되지 않았어요. 오래된 정보일 수 있어요."
    return note, None


# ---------------------------------------------------------------- Agent 실행
def run(store, writer, *, admin: str, trigger: str = "manual", prefer: list[str] | None = None,
        today: date | None = None, now: datetime | None = None) -> dict:
    """한 번 실행. 결과: {id, status, mode, item_count, payload, trace, message}."""
    now = now or datetime.now(timezone.utc)
    today = today or now.astimezone(KST).date()
    prefer = [w.strip() for w in (prefer or []) if w and w.strip()][:5]
    tr = Trace()

    # 1. 목표 이해: 하루 실행 횟수
    day_start = datetime.combine(now.astimezone(KST).date(), datetime.min.time(), KST)
    if trigger == "manual" and store.count_content_runs_since(day_start, "manual") >= DAILY_MANUAL_RUNS:
        raise AgentLimitError(f"오늘은 이미 {DAILY_MANUAL_RUNS}번 실행했어요. 내일 다시 실행해 주세요.")
    tr.add("goal", "이번 주 신청 가능한 장학금 콘텐츠 만들기",
           f"기준 날짜 {today.isoformat()} · 실행 방식 {'관리자 버튼' if trigger == 'manual' else '예약'}"
           + (f" · 우선 조건 {', '.join(prefer)}" if prefer else ""))

    # 2. 계획 수립: 데이터 신선도 + 도구 선택
    warnings: list[str] = []
    try:
        status = store.collector_status()
    except Exception as exc:  # noqa: BLE001 - 현황을 못 읽어도 콘텐츠는 만들 수 있다
        log.warning("수집 현황을 읽지 못함: %s", exc)
        status = None
    data_note, stale = _data_note(status, now)
    if stale:
        warnings.append(stale)
    can_write = callable(getattr(writer, "write", None))
    tr.add("plan", "작업 순서와 도구 결정",
           "장학금 조회 → 최대 5개 선정 → " + ("문안 생성(Gemini)" if can_write else "표 형식 초안(AI 사용 불가)")
           + " → 사실 대조 검사 → 승인 대기 저장", "warn" if stale else "ok")
    if stale:
        tr.add("plan", "데이터 신선도 경고", stale, "warn")

    def finish(status_: str, mode: str, payload: dict, message: str, items_n: int = 0) -> dict:
        post_id = None
        try:
            post_id = store.add_content_post(created_by=admin, trigger=trigger, status=status_, mode=mode,
                                             item_count=items_n, payload=payload, trace=tr.steps)
        except Exception as exc:  # noqa: BLE001 - 저장 실패해도 결과는 화면에서 복사·다운로드할 수 있다
            log.warning("콘텐츠 저장 실패: %s", exc)
            message += " (저장하지 못했어요. 아래 내용을 복사하거나 내려받아 쓰세요.)"
            tr.add("wait", "저장 실패", "결과는 이 화면에서 복사·다운로드할 수 있어요", "fail")
        return {"id": post_id, "status": status_, "mode": mode, "item_count": items_n, "payload": payload,
                "trace": tr.steps, "message": message}

    # 3. 도구 1: 모집 중 장학금 조회 (실패 시 1번 다시)
    rows = None
    for attempt in (1, 2):
        try:
            tr.add("act", "도구 1 · 모집 중 장학금 조회", f"open_scholarships({today.isoformat()})"
                   + (" · 다시 시도" if attempt == 2 else ""))
            rows = store.open_scholarships(today)
            break
        except Exception as exc:  # noqa: BLE001
            log.warning("장학금 조회 실패 (%d번째): %s", attempt, exc)
            tr.add("observe", "조회 실패", type(exc).__name__, "fail")
    if rows is None:
        tr.add("wait", "데이터를 불러오지 못함", "콘텐츠를 만들지 않고 종료해요. 수집 현황을 확인해 주세요.", "fail")
        return finish("failed", "none", {"warnings": warnings}, "장학금 데이터를 불러오지 못해 콘텐츠를 만들지 않았어요.")

    items_raw, dropped = select_items(rows, today, prefer)
    tr.add("observe", f"모집 중 장학금 {len(rows)}건 → 조건에 맞는 {len(items_raw)}건 선정",
           ("제외: " + ", ".join(f"{k} {v}건" for k, v in dropped.items())) if dropped else "제외한 항목 없음",
           "ok" if items_raw else "warn")
    if not items_raw:
        tr.add("finish", "이번 주 모집 중 장학금 없음", "콘텐츠를 만들지 않고 종료해요.", "warn")
        return finish("skipped", "none", {"warnings": warnings, "dropped": dropped},
                      "이번 주에 신청할 수 있는 장학금이 없어 콘텐츠를 만들지 않았어요.")

    items = [item_view(r, today) for r in items_raw]
    facts = [allowed_facts(r, today) for r in items_raw]
    if len(items) < CARD_MIN_ITEMS:
        tr.add("replan", f"장학금이 {len(items)}개라 카드뉴스는 빼요", "게시글과 배너 문구만 만들어요", "info")

    # 4~5. 도구 2 + 도구 3: 문안 생성 → 사실 대조 → 틀리면 고쳐 쓰기 (AI 최대 3번, 60초)
    texts, mode = None, "template"
    if can_write:
        fix_notes: list[str] = []
        calls = 0
        while calls < MAX_AI_CALLS:
            if tr.elapsed() >= MAX_SECONDS:
                tr.add("replan", "실행 시간 제한(60초) 도달", "AI 문안을 더 만들지 않아요", "warn")
                break
            calls += 1
            tr.add("act", f"도구 2 · 문안 생성 ({calls}/{MAX_AI_CALLS})",
                   "Gemini" + (" · 고칠 점 전달: " + ", ".join(fix_notes[:5]) if fix_notes else ""))
            try:
                draft = parse_writer_output(writer.write(WRITER_SYSTEM, writer_prompt(items, today, fix_notes),
                                                         2048), len(items))
            except ValueError as exc:
                tr.add("observe", "문안 형식이 맞지 않음", str(exc), "fail")
                fix_notes = [f"형식 오류({exc})"]
                continue
            except Exception as exc:  # noqa: BLE001 - GenerationError(과부하·키 오류 등). 내부에서 이미 2번 재시도함
                tr.add("observe", "AI 호출 실패", getattr(exc, "code", type(exc).__name__), "fail")
                tr.add("replan", "대체 도구로 전환", "AI 없이 표 형식 초안을 만들어요", "warn")
                break
            tr.add("act", "도구 3 · 사실 대조 검사", "문안 속 날짜·금액·D-day를 원본과 비교")
            common, per_item = find_problems(draft, facts)
            if not common and not per_item:
                tr.add("observe", "검사 통과", "원본에 없는 값 0개")
                texts, mode = draft, "ai"
                break
            bad = [p for ps in common.values() for p in ps] + [p for ps in per_item.values() for p in ps]
            tr.add("observe", f"검사 실패: 원본에 없는 값 {len(bad)}개", ", ".join(bad[:6]), "fail")
            fix_notes = bad
            if calls >= MAX_AI_CALLS:
                # 고쳐 쓰기 한도: 틀린 장학금은 빼고, 틀린 공통 문구는 템플릿 문구로 바꾼다
                keep = [i for i in range(len(items)) if i not in per_item]
                if not keep:
                    tr.add("replan", "모든 요약에 오류", "표 형식 초안으로 바꿔요", "warn")
                    break
                fallback = template_texts([items[i] for i in keep])
                removed = [items[i]["name"] for i in per_item]
                if removed:
                    warnings.append("사실 대조에 실패해 뺀 장학금: " + ", ".join(removed) + " (관리자 확인 필요)")
                items, facts = [items[i] for i in keep], [facts[i] for i in keep]
                # 장학금을 뺐으면 AI 제목·배너 속 개수가 틀려지므로 공통 문구도 원본 값 문구로 바꾼다
                texts = {k: (fallback[k] if (k in common or removed) else draft[k])
                         for k in ("title", "intro", "banner", "cover", "closing")}
                texts["summaries"] = [draft["summaries"][i] for i in keep]
                mode = "ai"
                tr.add("replan", "고쳐 쓰기 한도 도달", f"틀린 장학금 {len(removed)}개는 빼고, 틀린 공통 문구 "
                       f"{len(common)}개는 원본 값 문구로 바꿔요", "warn")
                break
            tr.add("replan", "틀린 값을 알려 주고 다시 생성", f"남은 AI 호출 {MAX_AI_CALLS - calls}번", "info")
    else:
        tr.add("replan", "AI를 쓸 수 없음", "Gemini가 설정되지 않아 표 형식 초안을 만들어요", "info")

    if texts is None:
        texts, mode = template_texts(items), "template"
        tr.add("act", "대체 도구 · 표 형식 초안", "원본 값만 넣어 만들어요 (사실 대조 필요 없음)")

    payload = build_payload(items, texts, today, mode, warnings, data_note)
    tr.add("finish", f"콘텐츠 1세트 완성 (장학금 {len(items)}개)",
           f"게시글 · 배너 문구{' · 카드뉴스 ' + str(len(payload['cards'])) + '장' if payload['cards'] else ''}"
           f" · {'AI 문안' if mode == 'ai' else '표 형식'} · {tr.elapsed():.1f}초")
    tr.add("wait", "관리자 승인 대기", "승인하면 공지 배너에 반영돼요. 승인 전에는 학생에게 보이지 않아요.", "info")
    return finish("pending", mode, payload, f"장학금 {len(items)}개로 콘텐츠를 만들었어요. 확인 후 승인해 주세요.",
                  len(items))


# ---------------------------------------------------------------- 사람 승인
def approve(svc, post_id: int, admin: str) -> dict:
    """승인: 배너 문구를 공지 배너에 반영하고 '게시'로 바꾼다."""
    from .service import NotFoundError, UserInputError

    post = svc.store.get_content_post(post_id)
    if not post:
        raise NotFoundError("콘텐츠를 찾을 수 없어요.")
    if post["status"] != "pending":
        raise UserInputError("이미 처리됐거나 승인할 수 없는 콘텐츠예요.")
    banner = (post["payload"].get("banner") or "").strip()
    if not banner:
        raise UserInputError("배너 문구가 없어 게시할 수 없어요.")
    svc.set_notice(banner, "info", True, admin)
    svc.store.decide_content_post(post_id, "published", admin, "공지 배너에 반영")
    log.info("관리자 %s: 콘텐츠 #%d 승인 (공지 배너 반영)", admin, post_id)
    return svc.store.get_content_post(post_id)


# ---------------------------------------------------------------- 학생 화면: 공지 배너 → 게시글
def linked_post_id(store, notice_text: str) -> int | None:
    """지금 공지 문구가 승인(게시)된 콘텐츠의 배너 문구와 같으면 그 콘텐츠 id.
    관리자가 공지를 직접 고치면 문구가 달라지므로 연결이 자연스럽게 풀린다."""
    text = (notice_text or "").strip()
    if not text:
        return None
    try:
        posts = store.list_content_posts(limit=20)
    except Exception:   # 저장 표가 없거나 DB 오류여도 공지 자체는 보여야 한다
        return None
    for p in posts:
        if p["status"] == "published" and (p["payload"].get("banner") or "").strip() == text:
            return p["id"]
    return None


def _post_summaries(post_text: str, count: int) -> list[str]:
    """게시글 본문에서 장학금별 한 줄 요약('1. 이름 (기관)' 다음 줄)을 꺼낸다."""
    lines = post_text.splitlines()
    out = []
    for i in range(1, count + 1):
        summary = ""
        for j, line in enumerate(lines):
            if line.startswith(f"{i}. ") and j + 1 < len(lines) and lines[j + 1].startswith("- "):
                summary = lines[j + 1][2:].strip()
                break
        out.append(summary)
    return out


def public_view(post: dict | None, today: date | None = None) -> dict:
    """학생에게 보여 줄 게시글 (승인된 것만). D-day는 오늘 기준으로 다시 계산한다."""
    from .service import NotFoundError

    if not post or post["status"] != "published":
        raise NotFoundError("게시된 장학금 소식이 없어요.")
    today = today or datetime.now(KST).date()
    p = post["payload"]
    text = p.get("post") or ""
    items = p.get("items") or []
    blocks = text.split("\n\n")
    intro = blocks[0].strip() if blocks else ""
    note = next((ln.strip() for ln in text.splitlines() if ln.startswith("※")), "")
    view_items = []
    for it, summary in zip(items, _post_summaries(text, len(items))):
        end = _as_date(it.get("apply_end"))
        dday = (end - today).days if end else None
        view_items.append({
            "name": it.get("name", ""), "provider": it.get("provider", ""), "summary": summary,
            "start_text": it.get("start_text", ""), "deadline_text": it.get("deadline_text", ""),
            "dday": dday, "closed": dday is not None and dday < 0,
            "homepage": it.get("homepage", "") if str(it.get("homepage", "")).startswith("http") else "",
        })
    return {"id": post["id"], "title": p.get("title", ""), "intro": intro, "items": view_items, "note": note,
            "published_at": post.get("decided_at")}


# ---------------------------------------------------------------- 매일 자동 실행 (자동 게시)
SCHEDULE_ADMIN = "자동(매일)"


def daily_run(svc, writer, *, now: datetime | None = None) -> dict:
    """매일 1번: 새 콘텐츠를 만들고, 검사를 경고 없이 통과하면 바로 공지 배너에 게시한다.
    - 같은 날 두 번 불려도(재시도) 한 번만 실행한다.
    - 관리자가 직접 쓴 공지가 떠 있으면 덮어쓰지 않고 승인 대기로 남긴다.
    - 게시하지 못했고, 지금 배너가 Agent 글인데 모집 중인 장학금이 없거나 그 글의 장학금이 모두 마감됐으면 배너를 내린다."""
    now = now or datetime.now(timezone.utc)
    today = now.astimezone(KST).date()
    day_start = datetime.combine(today, datetime.min.time(), KST)
    if svc.store.count_content_runs_since(day_start, "schedule") > 0:
        return {"action": "already_ran", "message": "오늘은 이미 자동 실행했어요."}

    notice = svc.notice()
    linked = linked_post_id(svc.store, notice["text"]) if notice["enabled"] else None
    admin_notice = notice["enabled"] and linked is None

    result = run(svc.store, writer, admin=SCHEDULE_ADMIN, trigger="schedule", today=today, now=now)
    payload = result.get("payload") or {}
    summary = {"id": result.get("id"), "status": result["status"], "mode": result.get("mode"),
               "item_count": result.get("item_count", 0), "warnings": payload.get("warnings") or [],
               "message": result.get("message", "")}

    ok = result["status"] == "pending" and result.get("id") and not summary["warnings"]
    if ok and not admin_notice:
        try:
            approve(svc, result["id"], SCHEDULE_ADMIN)
            summary.update(status="published", action="published", banner=payload.get("banner"),
                           message=f"장학금 {summary['item_count']}개로 콘텐츠를 만들어 검사를 통과했고, 공지 배너에 게시했어요.")
            log.info("자동 실행: 콘텐츠 #%s 게시", result["id"])
            return summary
        except Exception as exc:  # noqa: BLE001 - 게시 실패는 승인 대기로 남긴다
            log.warning("자동 게시 실패: %s", exc)
            summary["action"] = "publish_failed"
    elif ok:
        summary["action"] = "kept_admin_notice"      # 관리자 공지 우선. 초안은 승인 대기
    else:
        summary["action"] = "not_published"          # 경고·실패·장학금 없음 → 사람이 확인

    if linked:   # 지금 배너가 Agent 글: 더 보여 줄 게 없으면 내린다
        post = svc.store.get_content_post(linked)
        ends = [_as_date(it.get("apply_end")) for it in ((post or {}).get("payload") or {}).get("items") or []]
        all_closed = bool(ends) and all(e is None or e < today for e in ends)
        if result["status"] == "skipped" or all_closed:
            svc.set_notice(notice["text"], notice["level"], False, SCHEDULE_ADMIN)
            summary["banner_off"] = True
            log.info("자동 실행: 마감된 장학금 배너를 내림 (#%s)", linked)
    return summary


def reject(svc, post_id: int, admin: str, note: str | None) -> dict:
    from .service import NotFoundError, UserInputError

    post = svc.store.get_content_post(post_id)
    if not post:
        raise NotFoundError("콘텐츠를 찾을 수 없어요.")
    if not svc.store.decide_content_post(post_id, "rejected", admin, (note or "").strip()[:200] or None):
        raise UserInputError("이미 처리된 콘텐츠예요.")
    log.info("관리자 %s: 콘텐츠 #%d 반려", admin, post_id)
    return svc.store.get_content_post(post_id)
