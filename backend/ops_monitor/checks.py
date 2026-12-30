"""점검 항목 3개. 서비스가 이미 쌓고 있는 데이터(chat_logs, collect_runs)를 읽어 정상인지 판정한다.

- 읽기 전용이다. DB에 아무것도 쓰지 않는다.
- 질문·답변 원문, 사용자 ID, 오류 원문은 읽어도 결과에 넣지 않는다 (오류는 종류만 센다).
- 데이터가 적거나 읽지 못하면 '정상'으로 넘기지 않고 '판단 불가'로 알린다.
"""

from __future__ import annotations

import logging
import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from app.db_common import p95_position

log = logging.getLogger("ops_monitor")

OK, WARN, UNKNOWN = "ok", "warn", "unknown"


@dataclass(frozen=True)
class Thresholds:
    """경고 기준. 2026-12-30 실제 서비스 값(누적 329건: 오류율 0.6%, p95 8.6초, 수집 성공률 100%)을 보고 정했다."""

    window_hours: int = 24           # 질문 지표를 보는 기간 (하루 23~52건이라 1시간으로는 판단할 수 없음)
    min_questions: int = 10          # 이보다 적으면 비율·p95를 믿기 어려움
    max_error_rate: float = 0.05     # AI 답변 실패율
    min_errors: int = 3              # 질문이 적어도 실패가 이만큼 쌓이면 경고
    max_p95_ms: int = 10_000         # 응답 시간 p95 (AI 제한 시간 20초의 절반)
    max_data_age_hours: float = 3    # 장학금 수집은 매시간. 연속으로 두 번 넘게 놓치면 경고


# ---------------------------------------------------------------- 원인 → 개선 방법
# (이름, 오류 문구에서 찾을 표현, 원인, 개선 방법). 위에서부터 먼저 맞는 것을 쓴다.
_AI_ERRORS = [
    ("설정 문제", r"HTTP 40[0134]", "Gemini API 키나 모델 이름, 요청 형식에 문제가 있어요.",
     "Render 환경변수 GEMINI_API_KEY와 GEMINI_MODEL을 확인하고, Google AI Studio에서 키가 살아 있는지 확인하세요."),
    ("한도·과부하", r"HTTP (429|5\d\d)", "Gemini 사용 한도를 넘었거나 AI 서버가 붐벼요.",
     "Google AI Studio에서 사용량을 확인하세요. 한도에 가까우면 관리자 화면에서 하루 질문 제한을 낮추거나 유료 등급을 검토하세요."),
    ("시간 초과", r"시간 초과", "AI가 제한 시간 안에 답하지 못했어요.",
     "잠시 뒤에도 계속되면 GEMINI_THINKING_LEVEL이 low인지, AI에 넘기는 자료 수(TOP_K_LLM)가 늘지 않았는지 확인하세요."),
    ("연결 실패", r"연결 실패", "서버가 Gemini에 연결하지 못했어요.",
     "Google Cloud와 Render의 상태 페이지를 확인하고, 양쪽이 정상이면 Render에서 서버를 다시 시작하세요."),
    ("안전 필터", r"만들지 않았습니다", "AI 안전 필터가 답변을 막았어요.",
     "대시보드의 최근 질문에서 정상적인 질문이 막혔는지 확인하고, 그렇다면 프롬프트 표현을 조정하세요."),
    ("답변 형식 오류", r"해석할 수 없|빈 답", "AI가 빈 답이나 읽을 수 없는 답을 보냈어요.",
     "최근에 바꾼 프롬프트나 모델이 있으면 이전 버전으로 되돌려 비교하세요."),
]
_AI_OTHER = ("기타 오류", "정해진 종류에 없는 오류예요.", "Render의 Logs에서 '답변 생성 실패'를 검색해 원인을 확인하세요.")

_COLLECT_ERRORS = [
    (r"SERVICE_KEY|HTTP 40[13]|인증", "공공데이터포털 인증키가 없거나 거부됐어요.",
     "Supabase Edge Function Secret의 DATA_GO_KR_SERVICE_KEY와 공공데이터포털의 활용 기간을 확인하세요."),
    (r"HTTP (429|5\d\d)|시간 초과|timeout|timed out", "공공데이터포털이 느리거나 응답하지 않아요.",
     "포털 공지에서 점검 여부를 확인하고, 복구된 뒤 대시보드에서 '지금 다시 수집'을 누르세요."),
]
_COLLECT_OTHER = ("수집이 실패했어요.", "대시보드의 수집 기록에서 오류 내용을 확인한 뒤 '지금 다시 수집'을 누르세요.")
_COLLECT_STOPPED = ("예약 수집이 실행되지 않고 있어요.",
                    "Supabase의 cron.job에서 collect-scholarships-hourly가 켜져 있는지, 프로젝트가 일시 정지되지 않았는지 확인하세요.")


def _ai_error_kind(text: str) -> tuple[str, str, str]:
    for name, pattern, cause, action in _AI_ERRORS:
        if re.search(pattern, text):
            return name, cause, action
    return _AI_OTHER


# ---------------------------------------------------------------- 데이터 읽기
def read_ai_logs(store, since: datetime) -> list[tuple[int, str | None]]:
    """기간 안에 AI를 부른 질문의 (응답 ms, 오류). 정해진 문장으로 답한 질문(generator='rule')은 뺀다.

    질문 원문은 조회하지 않는다. 저장소의 연결을 함께 써서 DB 연결을 늘리지 않는다.
    """
    sql = "SELECT latency_ms, error FROM chat_logs WHERE created_at >= {p} AND generator <> 'rule'"
    if hasattr(store, "_pool"):    # Supabase(PostgreSQL)
        rows = store._all(sql.format(p="%s"), (since,))
    else:                          # SQLite: created_at이 UTC ISO 문자열
        rows = store._all(sql.format(p="?"), (since.astimezone(timezone.utc).isoformat(timespec="seconds"),))
    return [(int(r[0]), r[1]) for r in rows]


# ---------------------------------------------------------------- 판정 (순수 함수)
def _result(key, title, normal, warning, status, value, detail, cause="", action="") -> dict:
    return {"key": key, "title": title, "normal": normal, "warning": warning, "status": status,
            "value": value, "detail": detail, "cause": cause, "action": action}


def check_ai_errors(rows: list[tuple[int, str | None]], th: Thresholds) -> dict:
    limit = f"{th.max_error_rate:.0%}"
    base = ("ai_errors", "AI 답변 실패율", f"{limit} 이하", f"{limit} 초과")
    total, errors = len(rows), [e for _, e in rows if e]
    detail = f"최근 {th.window_hours}시간 질문 {total}건 중 실패 {len(errors)}건"
    enough = total >= th.min_questions
    if not enough and len(errors) < th.min_errors:
        return _result(*base, UNKNOWN, "판단 불가", detail,
                       f"질문이 {th.min_questions}건보다 적어 비율로 판단하기 어려워요.",
                       "직접 질문을 몇 개 해 보고 답이 정상으로 나오는지 확인하세요.")
    rate = len(errors) / total
    if enough and rate <= th.max_error_rate:
        return _result(*base, OK, f"{rate:.1%}", detail)
    (name, cause, action), count = Counter(_ai_error_kind(e) for e in errors).most_common(1)[0]
    return _result(*base, WARN, f"{rate:.1%}", f"{detail}. 가장 많은 오류는 {name} {count}건", cause, action)


def check_latency(rows: list[tuple[int, str | None]], th: Thresholds) -> dict:
    limit = f"{th.max_p95_ms / 1000:g}초"
    base = ("latency", "응답 시간 (p95)", f"{limit} 이하", f"{limit} 초과")
    times = sorted(ms for ms, _ in rows)
    if len(times) < th.min_questions:
        return _result(*base, UNKNOWN, "판단 불가", f"최근 {th.window_hours}시간 질문 {len(times)}건",
                       f"질문이 {th.min_questions}건보다 적어 응답 시간을 판단하기 어려워요.",
                       "직접 질문을 몇 개 해 보고 걸린 시간을 확인하세요.")
    p95, median = times[p95_position(len(times))], times[len(times) // 2]
    detail = f"질문 {len(times)}건의 중앙값 {median / 1000:.1f}초, 가장 느린 답 {times[-1] / 1000:.1f}초"
    value = f"{p95 / 1000:.1f}초"
    if p95 <= th.max_p95_ms:
        return _result(*base, OK, value, detail)
    if any(e and _ai_error_kind(e)[0] in ("한도·과부하", "시간 초과") for ms, e in rows if ms > th.max_p95_ms):
        cause = "느린 답변에 AI 과부하나 시간 초과가 섞여 있어요. 다시 시도하는 동안 시간이 길어졌을 수 있어요."
        action = "'AI 답변 실패율' 항목의 개선 방법을 먼저 처리하세요."
    elif median > th.max_p95_ms / 2:
        cause = "일부가 아니라 대부분의 답변이 느려요. AI 응답이나 서버 전체가 느려졌을 수 있어요."
        action = "GEMINI_THINKING_LEVEL이 low인지, 최근에 모델이나 프롬프트를 바꿨는지, Render의 CPU·메모리가 가득 찼는지 확인하세요."
    else:
        cause = "대부분은 빠르고 일부 답변만 느려요. 앞 대화를 다시 풀어 쓰거나 번역하느라 AI를 여러 번 불렀을 수 있어요."
        action = "대시보드의 최근 질문에서 느린 질문의 공통점(이어진 질문, 영어 질문, 긴 PDF)을 찾아보세요."
    return _result(*base, WARN, value, detail, cause, action)


def _parse(value) -> datetime | None:
    if not value:
        return None
    dt = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def check_collector(status: dict, now: datetime, th: Thresholds) -> dict:
    limit = f"{th.max_data_age_hours:g}시간"
    base = ("collector", "장학금 데이터 최신성", f"마지막 수집 성공 후 {limit} 이내", f"{limit} 초과")
    if not status.get("enabled"):
        return _result(*base, UNKNOWN, "판단 불가", "수집 기록을 찾을 수 없어요.",
                       "장학금 수집은 Supabase를 쓰는 배포 서버에서만 동작해요.",
                       "배포 서버에서 보이면 DB_BACKEND가 supabase인지, collect_runs 표가 있는지 확인하세요.")
    runs, last = status.get("runs") or [], _parse(status.get("last_success_at"))
    age = (now - last).total_seconds() / 3600 if last else None
    value = "성공 기록 없음" if age is None else f"{age * 60:.0f}분 전" if age < 1 else f"{age:.1f}시간 전"
    rate = status.get("success_rate_24h")
    detail = f"최근 24시간 {status.get('runs_24h') or 0}번 실행" + (f", 성공률 {rate:.0%}" if rate is not None else "")
    if age is not None and age <= th.max_data_age_hours:
        return _result(*base, OK, value, detail)

    newest = _parse(runs[0].get("started_at")) if runs else None
    if newest is None or (now - newest).total_seconds() / 3600 > th.max_data_age_hours:
        cause, action = _COLLECT_STOPPED
    else:
        error = next((r["error"] for r in runs if r.get("status") == "failed" and r.get("error")), "")
        cause, action = next(((c, a) for p, c, a in _COLLECT_ERRORS if re.search(p, error, re.I)), _COLLECT_OTHER)
    return _result(*base, WARN, value, detail, cause, action)


# ---------------------------------------------------------------- 전체 점검
def _failed_to_read(key: str, title: str) -> dict:
    return _result(key, title, "", "", UNKNOWN, "판단 불가", "데이터를 읽지 못했어요.",
                   "DB에 연결하지 못했거나 표 구조가 달라요.",
                   "Supabase 프로젝트가 켜져 있는지 확인하고, Render의 Logs에서 'ops_monitor'를 검색하세요.")


def run_checks(store, *, now: datetime | None = None, thresholds: Thresholds = Thresholds()) -> dict:
    """세 항목을 점검한다. 한 항목의 데이터를 못 읽어도 나머지는 계속 점검한다."""
    now = now or datetime.now(timezone.utc)
    checks: list[dict] = []
    try:
        rows = read_ai_logs(store, now - timedelta(hours=thresholds.window_hours))
        checks += [check_ai_errors(rows, thresholds), check_latency(rows, thresholds)]
    except Exception as exc:  # noqa: BLE001 - DB가 죽어도 화면에는 상태를 보여 줘야 한다
        log.warning("질문 기록을 읽지 못함: %s", type(exc).__name__)
        checks += [_failed_to_read("ai_errors", "AI 답변 실패율"), _failed_to_read("latency", "응답 시간 (p95)")]
    try:
        checks.append(check_collector(store.collector_status(), now, thresholds))
    except Exception as exc:  # noqa: BLE001
        log.warning("수집 기록을 읽지 못함: %s", type(exc).__name__)
        checks.append(_failed_to_read("collector", "장학금 데이터 최신성"))

    states = {c["status"] for c in checks}
    overall = WARN if WARN in states else UNKNOWN if UNKNOWN in states else OK
    return {"overall": overall, "checked_at": now.isoformat(timespec="seconds"), "checks": checks}
