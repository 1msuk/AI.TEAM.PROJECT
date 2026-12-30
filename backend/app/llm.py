"""답변 생성기.

- ExtractiveGenerator: API 키 없이 근거 조각에서 질문과 가장 맞는 문장을 그대로 골라 답한다.
  지어낼 수 없으므로 평가의 기준선과 키 없는 시연에 쓴다.
- AnthropicGenerator: Claude API로 근거 조각만 보고 답을 쓴다. 키는 서버 환경변수에서만 읽는다.
- GeminiGenerator: Gemini API로 같은 일을 한다. 프롬프트·답변 형식([번호] 인용, NOT_FOUND)은 같다.
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Protocol

import httpx

from .retriever import SearchHit
from .text import split_sentences, tokenize

log = logging.getLogger("app.llm")

META_MARKS = ("문서:", "출처:", "확인일:", "주의:")
# "2. 처리 상태"처럼 번호로 시작하고 문장으로 끝나지 않는 줄은 소제목이다.
_HEADING_RE = re.compile(r"^\d+\.\s+\D")

NOT_FOUND_TOKEN = "NOT_FOUND"
GENERAL_TAG = "[일반]"  # 프롬프트 v2: 학교 자료와 무관한 일반 대화 답변 표시

# 답변 종류
GROUNDED, GENERAL, NOT_FOUND = "grounded", "general", "not_found"
ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"

# 영어 질문을 한국어 학교 자료에서 찾기 위한 검색어 번역 지시문. 답변이 아니라 검색어만 만든다.
TRANSLATE_PROMPT = """You turn a student's English question about a Korean university into a short Korean search query.
Output only the Korean query on one line. No explanation, no quotes, no English.
Use the Korean terms the university documents use: 휴학, 복학, 군휴학, 자퇴, 수강신청, 수강정정, 장학금, 성적우수장학,
학사일정, 중간고사, 기말고사, 성적, 졸업, 등록금, 문의처, 전화번호.
Write school names in Korean: Keimyung=계명대, Kyungpook=경북대, Yeungnam=영남대, Daegu University=대구대,
Daegu Catholic=대구가톨릭대, Kumoh=금오공대.
If the message is a greeting or not about a university, output it translated into natural Korean."""

REWRITE_PROMPT = """학사 챗봇의 대화 기록과 마지막 질문을 받는다. 마지막 질문이 앞 대화에 기대고 있으면
("그거", "27년도거는?", "아까 그거", "전과 아니야?") 앞 대화를 참고해 혼자서도 뜻이 통하는 한국어 질문 한 문장으로 바꾼다.
학교 이름, 학년도·학기, 주제(휴학, 장학금, 전과 등)를 빠뜨리지 말고 넣는다.
앞 대화의 답변 내용(날짜, 학점, 금액)은 질문에 넣지 않는다. 새로운 사실을 지어내지 않는다.
이미 혼자서 뜻이 통하면 그대로 쓴다. 설명이나 따옴표 없이 질문 한 줄만 출력한다."""


def format_history(history: list[dict], question: str) -> str:
    """질문 재작성용 입력: [이전 대화] 사용자/도우미 줄 + [마지막 질문]."""
    lines = ["[이전 대화]"]
    for turn in history:
        lines.append(f"사용자: {turn.get('q', '')}")
        if turn.get("a"):
            lines.append(f"도우미: {turn['a']}")
    lines += ["[마지막 질문]", question]
    return "\n".join(lines)


# 영어 질문에 붙이는 답변 언어 지시. 형식 표시([1], NOT_FOUND, [일반])는 그대로 두어 서버가 해석할 수 있게 한다.
ENGLISH_DIRECTIVE = (
    "\n\n[답변 언어] 학생이 영어로 질문했다. 답변 본문은 자연스러운 영어로 쓴다. "
    "근거 번호 [1], NOT_FOUND, [일반] 표시는 형식 그대로 쓴다. 날짜·학점·금액 숫자는 자료 표기의 숫자를 그대로 쓴다."
    "\n(검색용 한국어 번역: {ko})"
)
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

# 생각 수준 minimal을 받는 모델 (공식 문서 확인 12-28). 지원하지 않는 모델에 보내면 400 오류가 날 수 있다.
MINIMAL_THINKING_MODELS = {"gemini-3.5-flash-lite", "gemini-3.1-flash-lite"}


class GenerationError(RuntimeError):
    """AI 호출 실패. 로그에는 원인만 남기고 키·요청 본문은 남기지 않는다.

    code: 화면 안내를 고르는 값 (schemas.AiErrorOut.code). 원문 메시지는 화면에 보내지 않는다.
    """

    def __init__(self, message: str, code: str = "ai_unavailable") -> None:
        super().__init__(message)
        self.code = code


def _status_code(status: int) -> str:
    """AI 서버의 HTTP 상태 → 오류 종류."""
    if status == 429 or status >= 500:
        return "ai_busy"
    if status in (400, 401, 403, 404):   # 키·모델 이름·요청 형식 문제: 사용자가 다시 눌러도 해결되지 않는다
        return "ai_config"
    return "ai_unavailable"


@dataclass(frozen=True)
class Generated:
    text: str          # 사용자에게 보여 줄 답변 (근거 없음이면 빈 문자열)
    found: bool
    cited: list[int]   # 답변이 인용한 근거 번호 (1부터)
    mode: str = GROUNDED  # grounded(자료 근거) / general(일반 대화) / not_found
    understood: str = ""            # 프롬프트 v3: AI가 정리한 질문 ("[질문] …" 줄). 화면에 "이렇게 이해했어요"로 보여 준다
    followups: tuple[str, ...] = ()  # 프롬프트 v3: 이어서 물을 만한 질문 ("[추천] a | b | c" 줄)


class Generator(Protocol):
    name: str

    def generate(self, question: str, hits: list[SearchHit]) -> Generated: ...


def load_prompt(prompts_dir: Path, version: str) -> str:
    path = prompts_dir / f"{version}.txt"
    if not path.is_file():
        raise FileNotFoundError(f"프롬프트 파일이 없습니다: {path}")
    return path.read_text(encoding="utf-8")


def format_context(hits: list[SearchHit]) -> str:
    if not hits:
        return "(관련 자료 없음)"
    return "\n\n".join(
        f"[{i}] 파일: {h.chunk.filename} / {h.chunk.page}쪽\n{h.chunk.text}" for i, h in enumerate(hits, start=1)
    )


class ExtractiveGenerator:
    name = "extractive"

    def __init__(self, max_sentences: int = 2) -> None:
        self.max_sentences = max_sentences

    def generate(self, question: str, hits: list[SearchHit]) -> Generated:
        q = set(tokenize(question, drop_stopwords=True))
        scored: list[tuple[float, int, int, str]] = []  # (점수, 근거 번호, 문장 순서, 문장)
        for i, hit in enumerate(hits, start=1):
            for order, sentence in enumerate(split_sentences(hit.chunk.text)):
                # 안내 문구, 마침표 없이 끝나는 짧은 줄(제목)은 답변 문장에서 뺀다
                if sentence.startswith("※") or len(sentence) < 8 or (len(sentence) < 25 and not sentence.endswith(".")):
                    continue
                # 자료 머리말의 출처·확인일 줄은 근거 표시용이지 답이 아니다
                if any(mark in sentence for mark in META_MARKS):
                    continue
                if _HEADING_RE.match(sentence) and not sentence.endswith("."):
                    continue
                s_tokens = set(tokenize(sentence))
                overlap = len(q & s_tokens) / (len(q) or 1)
                # 앞 순위 근거를 약간 우대해 질문과 가장 관련 있는 조각의 문장을 고른다
                scored.append((overlap - 0.05 * (i - 1), i, order, sentence))
        scored.sort(key=lambda s: s[0], reverse=True)
        if not scored or scored[0][0] < 0.3:
            return Generated("", False, [], NOT_FOUND)
        best = scored[0][0]
        picked = [s for s in scored if s[0] >= best * 0.7][: self.max_sentences]
        picked.sort(key=lambda s: (s[1], s[2]))  # 원문 순서대로 읽히게
        return Generated(" ".join(s[3] for s in picked), True, sorted({s[1] for s in picked}))


class AnthropicGenerator:
    name = "anthropic"

    def __init__(self, api_key: str, model: str, system_prompt: str, timeout_s: float = 20.0,
                 client: httpx.Client | None = None) -> None:
        if not api_key:
            raise ValueError("ANTHROPIC_API_KEY가 설정되지 않았습니다.")
        self._headers = {"x-api-key": api_key, "anthropic-version": "2023-06-01", "content-type": "application/json"}
        self.model, self.system_prompt = model, system_prompt
        self._client = client or httpx.Client(timeout=timeout_s)

    def generate(self, question: str, hits: list[SearchHit]) -> Generated:
        text = self._complete(self.system_prompt, f"[참고 자료]\n{format_context(hits)}\n\n[질문]\n{question}", 700)
        return parse_model_answer(text, len(hits))

    def translate_query(self, question: str) -> str:
        """영어 질문 → 한국어 검색어 (한 줄)."""
        return _first_line(self._complete(TRANSLATE_PROMPT, question, 120))

    def rewrite_query(self, question: str, history: list[dict]) -> str:
        """이어지는 질문 → 혼자서도 뜻이 통하는 질문 (한 줄)."""
        return _first_line(self._complete(REWRITE_PROMPT, format_history(history, question), 120))

    def _complete(self, system: str, user: str, max_tokens: int) -> str:
        body = {
            "model": self.model,
            "max_tokens": max_tokens,
            "temperature": 0,
            "system": system,
            "messages": [{"role": "user", "content": user}],
        }
        resp = _post_with_retry(self._client, ANTHROPIC_URL, self._headers, body)
        if resp.status_code != 200:
            raise GenerationError(f"AI 서버 오류: HTTP {resp.status_code}", _status_code(resp.status_code))
        try:
            return "".join(b.get("text", "") for b in resp.json().get("content", []) if b.get("type") == "text").strip()
        except ValueError as exc:
            raise GenerationError("AI 응답을 해석할 수 없습니다.", "ai_bad_response") from exc


class GeminiGenerator:
    name = "gemini"

    def __init__(self, api_key: str, model: str, system_prompt: str, timeout_s: float = 20.0,
                 client: httpx.Client | None = None, thinking_level: str | None = "low") -> None:
        if not api_key:
            raise ValueError("GEMINI_API_KEY가 설정되지 않았습니다.")
        if not model:
            raise ValueError("GEMINI_MODEL이 설정되지 않았습니다.")
        # 키는 주소(쿼리)가 아니라 헤더로 보낸다. 주소는 서버·프록시 로그에 남을 수 있다.
        self._headers = {"x-goog-api-key": api_key, "content-type": "application/json"}
        self.model, self.system_prompt = model, system_prompt
        self.thinking_level = (thinking_level or "").strip().lower() or None
        self._client = client or httpx.Client(timeout=timeout_s)

    def generate(self, question: str, hits: list[SearchHit]) -> Generated:
        text = self._complete(self.system_prompt, f"[참고 자료]\n{format_context(hits)}\n\n[질문]\n{question}", 2048,
                              self.thinking_level)
        return parse_model_answer(text, len(hits))

    def translate_query(self, question: str) -> str:
        """영어 질문 → 한국어 검색어 (한 줄). 생각 토큰도 한도에 들어가므로 넉넉히 둔다.

        답변 전에 한 번 더 부르는 호출이라 그만큼 느려진다. 짧은 번역이므로 생각을 최소로 줄인다.
        minimal을 지원하는지 확인한 모델(MINIMAL_THINKING_MODELS)이 아니면 설정값을 그대로 쓴다.
        """
        level = "minimal" if self.thinking_level and self.model in MINIMAL_THINKING_MODELS else self.thinking_level
        return _first_line(self._complete(TRANSLATE_PROMPT, question, 512, level))

    def rewrite_query(self, question: str, history: list[dict]) -> str:
        """이어지는 질문 → 혼자서도 뜻이 통하는 질문 (한 줄)."""
        return _first_line(self._complete(REWRITE_PROMPT, format_history(history, question), 512, self.thinking_level))

    def write(self, system: str, user: str, max_tokens: int = 2048) -> str:
        """일반 글 쓰기 (콘텐츠 제작 Agent, 12-30). 재시도·오류 처리는 질문 답변과 같다 (GenerationError)."""
        return self._complete(system, user, max_tokens, self.thinking_level)

    def _complete(self, system: str, user: str, max_tokens: int, thinking_level: str | None) -> str:
        config: dict = {"temperature": 0, "maxOutputTokens": max_tokens}
        # Gemini 3 이후 모델은 답하기 전에 '생각'을 하고, 생각 토큰도 출력 한도에 들어간다.
        # 기본값(동적)이면 느리고 답이 잘릴 수 있어 low로 줄인다. GEMINI_THINKING_LEVEL= (빈 값)이면 모델 기본값.
        if thinking_level:
            config["thinkingConfig"] = {"thinkingLevel": thinking_level}
        body = {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": user}]}],
            "generationConfig": config,
        }
        resp = _post_with_retry(self._client, GEMINI_URL.format(model=self.model), self._headers, body)
        if resp.status_code != 200:
            raise GenerationError(f"AI 서버 오류: HTTP {resp.status_code}{_gemini_error_hint(resp)}",
                                  _status_code(resp.status_code))
        try:
            data = resp.json()
        except ValueError as exc:
            raise GenerationError("AI 응답을 해석할 수 없습니다.", "ai_bad_response") from exc
        candidates = data.get("candidates") or []
        if not candidates:  # 안전 필터 등으로 답이 막힌 경우
            reason = (data.get("promptFeedback") or {}).get("blockReason", "빈 응답")
            raise GenerationError(f"AI가 답을 만들지 않았습니다: {reason}", "ai_blocked")
        parts = (candidates[0].get("content") or {}).get("parts") or []
        # thought=True 인 부분은 모델의 생각 요약이라 답변에서 뺀다.
        text = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
        finish = candidates[0].get("finishReason", "")
        if not text:
            # 빈 답을 '찾지 못함'으로 숨기지 않고 오류로 남겨 원인을 알 수 있게 한다.
            raise GenerationError(f"AI가 빈 답을 보냈습니다 (finishReason={finish or '없음'})", "ai_bad_response")
        usage = data.get("usageMetadata") or {}
        log.info("Gemini 응답: finishReason=%s, 글자 수=%d, 생각 토큰=%s, 답변 토큰=%s", finish, len(text),
                 usage.get("thoughtsTokenCount", 0), usage.get("candidatesTokenCount", "?"))
        return text


# 잠깐 몰리거나 서버가 바쁠 때(503 high demand, 429, 500) 돌려주는 상태. 몇 초 뒤 다시 보내면 대개 된다.
RETRY_STATUSES = {429, 500, 502, 503, 504}
RETRY_WAITS = (1.0, 2.5)   # 첫 시도 실패 후 기다릴 시간 (최대 두 번 더 시도)


def _post_with_retry(client, url: str, headers: dict, body: dict, waits: tuple[float, ...] = RETRY_WAITS):
    """AI 서버가 일시적으로 바쁘면(503 등) 잠깐 기다렸다 다시 보낸다. 끝내 실패하면 GenerationError."""
    for attempt in range(len(waits) + 1):
        try:
            resp = client.post(url, headers=headers, json=body)
        except httpx.TimeoutException as exc:
            # 이미 제한 시간(LLM_TIMEOUT_S)만큼 기다렸다. 더 기다리게 하지 않고 화면의 '다시 시도'에 맡긴다.
            raise GenerationError(f"AI 서버 응답 시간 초과: {type(exc).__name__}", "ai_timeout") from exc
        except httpx.HTTPError as exc:
            if attempt < len(waits):
                log.warning("AI 서버 연결 실패, %.1f초 뒤 다시 시도: %s", waits[attempt], type(exc).__name__)
                time.sleep(waits[attempt])
                continue
            raise GenerationError(f"AI 서버 연결 실패: {type(exc).__name__}") from exc
        if resp.status_code in RETRY_STATUSES and attempt < len(waits):
            log.warning("AI 서버 HTTP %s, %.1f초 뒤 다시 시도", resp.status_code, waits[attempt])
            time.sleep(waits[attempt])
            continue
        return resp
    return resp


def _first_line(text: str) -> str:
    """번역 결과에서 첫 줄만 쓰고 따옴표를 벗긴다. 검색어가 길어지지 않게 100자로 자른다."""
    line = next((ln.strip() for ln in (text or "").splitlines() if ln.strip()), "")
    return line.strip("\"'“”‘’`")[:150]


def _gemini_error_hint(resp: httpx.Response) -> str:
    """오류 응답의 메시지 앞부분만 붙인다 (키·요청 본문은 남기지 않음)."""
    try:
        msg = (resp.json().get("error") or {}).get("message", "")
    except ValueError:
        return ""
    return f" ({msg[:120]})" if msg else ""


_CITE_RE = re.compile(r"\[(\d+(?:\s*,\s*\d+)*)\]")   # [1], [4, 5] 모두 인식


def _plain_markdown(text: str) -> str:
    """화면은 일반 글자로 보여 주므로 마크다운 기호를 정리한다. 굵게(**·__)는 벗기고, 목록 기호는 •로 바꾼다."""
    text = re.sub(r"\*\*(.+?)\*\*|__(.+?)__", lambda m: m.group(1) or m.group(2), text)
    text = re.sub(r"(?m)^[ \t]*[*\-+][ \t]+", "• ", text)
    text = re.sub(r"(?m)^[ \t]*#{1,6}[ \t]+", "", text)
    return re.sub(r"\n{3,}", "\n\n", text)


def _strip_citations(text: str) -> str:
    """근거 번호 [1]을 지운 자리에 남는 빈칸을 정리한다 ("충족합니다.  반면" → "충족합니다. 반면")."""
    text = _plain_markdown(_CITE_RE.sub("", text))
    text = re.sub(r"[ \t]+([.,!?])", r"\1", text)
    text = re.sub(r"[ \t]{2,}", " ", text)
    return re.sub(r"[ \t]+\n", "\n", text).strip()


_LEADING_MARKUP = re.compile(r"^[\s*_`'\"“”‘’>#-]+")


# 프롬프트 v3가 답 맨 끝에 붙이는 두 줄: "[질문] 정리한 질문", "[추천] a | b | c"
_TAIL_RE = re.compile(r"(?m)^[\s*_`#>-]*\[(질문|추천)\][*_`]*[ \t]*:?[ \t]*(.*)$")


def split_tail(text: str) -> tuple[str, str, tuple[str, ...]]:
    """답변에서 [질문]·[추천] 줄을 떼어 낸다 → (본문, 정리한 질문, 추천 질문들). 없으면 빈 값."""
    understood, followups = "", ()
    for m in _TAIL_RE.finditer(text or ""):
        value = _CITE_RE.sub("", m.group(2)).strip().strip("\"'“”")
        if m.group(1) == "질문":
            understood = value[:120]
        else:
            items = [x.strip().strip("\"'“”•-").strip() for x in re.split(r"\s*[|｜]\s*", value)]
            followups = tuple(x[:40] for x in items if 2 <= len(x) <= 60)[:3]
    body = _TAIL_RE.sub("", text or "").strip()
    return body, understood, followups


def parse_model_answer(text: str, n_hits: int) -> Generated:
    text, understood, followups = split_tail((text or "").strip())
    out = _parse_body(text, n_hits)
    return replace(out, understood=understood, followups=followups)


def _parse_body(text: str, n_hits: int) -> Generated:
    # 모델이 **[일반]** 처럼 꾸며서 보내도 알아보도록 앞쪽 마크다운 기호를 무시한다.
    head = _LEADING_MARKUP.sub("", text)
    # 모델이 [일반]을 맨 앞이 아니라 끝이나 중간에 붙이는 경우도 있다 ("...물어보세요. [일반]").
    if not head.startswith(GENERAL_TAG) and GENERAL_TAG in text and not _CITE_RE.search(text):
        head = GENERAL_TAG + " " + text.replace(GENERAL_TAG, " ")
    if head.startswith(GENERAL_TAG):
        text = head
        text = re.sub(r"^\[일반\][*_`]*", GENERAL_TAG, text)
        # 일반 대화 답변: 근거가 없으므로 인용 번호를 지우고 found=False로 둔다.
        clean = _strip_citations(text[len(GENERAL_TAG):].replace(GENERAL_TAG, " "))
        return Generated(clean, False, [], GENERAL) if clean else Generated("", False, [], NOT_FOUND)
    if not text or NOT_FOUND_TOKEN in text:
        return Generated("", False, [], NOT_FOUND)
    numbers = {int(n) for group in _CITE_RE.findall(text) for n in group.split(",")}
    cited = sorted(n for n in numbers if 1 <= n <= n_hits)
    clean = _strip_citations(text)
    return Generated(clean, True, cited)


def build_generator(settings) -> Generator:  # settings: config.Settings
    if settings.llm_provider == "anthropic":
        prompt = load_prompt(settings.prompts_dir, settings.prompt_version)
        return AnthropicGenerator(settings.anthropic_api_key or "", settings.anthropic_model, prompt,
                                  settings.llm_timeout_s)
    if settings.llm_provider == "gemini":
        prompt = load_prompt(settings.prompts_dir, settings.prompt_version)
        return GeminiGenerator(settings.gemini_api_key or "", settings.gemini_model, prompt, settings.llm_timeout_s,
                               thinking_level=settings.gemini_thinking_level)
    if settings.llm_provider in {"none", "extractive"}:
        return ExtractiveGenerator()
    raise ValueError(f"지원하지 않는 LLM_PROVIDER: {settings.llm_provider}")
