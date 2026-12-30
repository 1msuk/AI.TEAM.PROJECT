"""질의응답·업로드 핵심 로직. API 계층(main.py)과 평가 스크립트가 함께 쓴다."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import time
from datetime import date, datetime, timedelta, timezone
from collections import Counter, defaultdict
from decimal import Decimal, InvalidOperation
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

from .config import Settings
from .llm import ENGLISH_DIRECTIVE, GENERAL, GROUNDED, NOT_FOUND, GenerationError, Generator
from .pdf_loader import PdfError, chunk_pages, extract_pages
from .privacy import count_redactions, mask, public_contacts, redact, redact_turns, redact_user_hits, strip_personal
from .schools import SCHOOL_CONTACTS, contact_line, detect_school, strip_school_names
from .retriever import BM25Index, IndexedChunk, SearchHit
from . import safety
from . import scholarships
from .store import SCHOOL_OWNER, DocumentRow, Store
from .text import expand_query, is_english, numbers_in, split_sentences, tokenize
from .verifier import verify

log = logging.getLogger("app.service")

SCOPES = {"school", "mine", "all"}
EXCERPT_CHARS = 160


class UserInputError(ValueError):
    """사용자가 고칠 수 있는 입력 오류 (HTTP 400)."""


class RateLimitError(UserInputError):
    """하루 질문 수를 넘음 (API는 429로 돌려준다)."""


class NotFoundError(LookupError):
    """없는 자료이거나 권한이 없는 자료 (HTTP 404). 존재 여부를 알려 주지 않기 위해 둘을 구분하지 않는다."""


KST = timezone(timedelta(hours=9))


@dataclass
class QAService:
    settings: Settings
    store: Store
    index: BM25Index
    generator: Generator
    _ip_counts: dict = field(default_factory=dict, init=False, repr=False)
    _ip_lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)
    _sch_cache: tuple | None = field(default=None, init=False, repr=False)   # (날짜, 읽은 시각, 모집 중 장학금)
    # 학교 공개 자료에 있는 전화번호·이메일 (외부 AI로 보낼 때 가리지 않는 값)
    _public_contacts: frozenset = field(default=frozenset(), init=False, repr=False)

    # ---------- 색인 ----------
    def reindex(self) -> None:
        chunks = self.store.all_chunks()
        self.index.rebuild(chunks)
        school_ids = {d.id for d in self.store.list_documents(SCHOOL_OWNER) if d.scope == "school"}
        self._public_contacts = public_contacts(c.text for c in chunks if c.document_id in school_ids)

    def ingest_school_dir(self, directory: Path) -> list[str]:
        """학교 기본 자료를 폴더와 똑같이 맞춘다. 폴더가 기준이다.

        - 새 파일은 넣고, 같은 파일(해시)은 다시 넣지 않는다.
        - 내용이 바뀐 파일(이름은 같고 해시가 다름)과 폴더에서 빠진 파일은 DB에서 지운다.
          DB가 재시작 뒤에도 남는 Supabase에서는, 지우지 않으면 옛 버전 자료(예: 바뀌기 전 학사일정)도
          함께 검색되어 틀린 날짜로 답할 수 있다.
        - 폴더가 비어 있거나 없으면 아무것도 지우지 않는다 (설정 실수로 운영 DB를 비우지 않도록).
        """
        paths = sorted(directory.glob("*.pdf")) if directory.is_dir() else []
        if not paths:
            log.warning("학교 자료 폴더가 비어 있거나 없어 동기화를 건너뜁니다: %s", directory)
            self.reindex()
            return []
        wanted = {(p.name, hashlib.sha256(p.read_bytes()).hexdigest()) for p in paths}
        removed = [name for doc_id, name, sha in self.store.school_documents()
                   if (name, sha) not in wanted and self.store.delete_school_document(doc_id)]
        if removed:
            log.info("학교 자료 %d개 삭제(폴더에서 빠졌거나 내용이 바뀜): %s", len(removed), ", ".join(sorted(removed)))
        added: list[str] = []
        for path in paths:
            try:
                doc, created = self._add_pdf(SCHOOL_OWNER, "school", path.name, path.read_bytes(), reindex=False)
            except PdfError as exc:
                log.warning("학교 자료 적재 실패 %s: %s", path.name, exc)
                continue
            if created:
                added.append(doc.filename)
        self.reindex()
        return added

    # ---------- 업로드 ----------
    def upload(self, owner_id: str, filename: str, data: bytes) -> DocumentRow:
        if not filename.lower().endswith(".pdf"):
            raise UserInputError("PDF 파일만 올릴 수 있습니다.")
        if len(data) > self.settings.max_upload_bytes:
            raise UserInputError(f"파일은 {self.settings.max_upload_mb}MB 이하만 올릴 수 있습니다.")
        if self.store.count_user_documents(owner_id) >= self.settings.max_files_per_user:
            raise UserInputError(f"내 자료는 최대 {self.settings.max_files_per_user}개까지 올릴 수 있습니다.")
        try:
            doc, _ = self._add_pdf(owner_id, "user", Path(filename).name, data, reindex=True)
        except PdfError as exc:
            raise UserInputError(str(exc)) from exc
        return doc

    def _add_pdf(self, owner_id: str, scope: str, filename: str, data: bytes, *, reindex: bool) -> tuple[DocumentRow, bool]:
        sha = hashlib.sha256(data).hexdigest()
        existing = self.store.find_document_by_hash(owner_id, sha)
        if existing:
            return existing, False
        pages = extract_pages(data, self.settings.max_pages)
        chunks = chunk_pages(pages, self.settings.chunk_chars)
        doc = self.store.add_document(owner_id, scope, filename, len(pages), sha, chunks)
        self.settings.upload_dir.mkdir(parents=True, exist_ok=True)
        (self.settings.upload_dir / f"{doc.id}.pdf").write_bytes(data)
        if reindex:
            self.reindex()
        return doc, True

    def delete(self, owner_id: str, doc_id: str) -> None:
        if not self.store.delete_document(doc_id, owner_id):
            raise NotFoundError("자료를 찾을 수 없습니다.")
        (self.settings.upload_dir / f"{doc_id}.pdf").unlink(missing_ok=True)
        self.reindex()

    def file_path(self, owner_id: str, doc_id: str) -> tuple[Path, DocumentRow]:
        doc = self.store.get_document(doc_id)
        if not doc or doc.owner_id not in {owner_id, SCHOOL_OWNER}:
            raise NotFoundError("자료를 찾을 수 없습니다.")
        path = self.settings.upload_dir / f"{doc.id}.pdf"
        if path.is_file():
            return path, doc
        # 학교 자료 원본은 저장소의 학교 자료 폴더가 기준이다. Render 디스크는 재시작·재배포 때 비워지지만
        # DB(Supabase)에는 자료가 남아 다시 적재되지 않으므로, 업로드 폴더 사본이 없으면 폴더에서 바로 연다 (12-23 피드백).
        if doc.owner_id == SCHOOL_OWNER and self.settings.school_data_dir:
            folder = self.settings.school_data_dir.resolve()
            candidate = (folder / doc.filename).resolve()
            if candidate.parent == folder and candidate.is_file():
                return candidate, doc
        if doc.owner_id == SCHOOL_OWNER:
            raise NotFoundError("원본 파일이 없습니다.")
        raise NotFoundError("서버가 다시 시작되면서 올린 PDF 원본이 지워졌어요. 내 자료에서 다시 올려 주세요.")

    # ---------- 질문 ----------
    def schools(self) -> list[str]:
        """학교 자료 파일명 앞부분('대구가톨릭대_...')으로 등록된 학교 목록을 만든다."""
        names = {school_of(d.filename) for d in self.store.list_documents(SCHOOL_OWNER) if d.scope == "school"}
        return sorted(n for n in names if n)

    def _allowed_documents(self, owner_id: str, scope: str, school: str | None = None) -> set[str]:
        docs = self.store.list_documents(owner_id)
        if school:
            # 학교를 고르면 학교 자료는 그 학교 것만 남긴다. 내 자료는 그대로 둔다.
            docs = [d for d in docs if d.scope != "school" or school_of(d.filename) == school]
        if scope == "school":
            return {d.id for d in docs if d.scope == "school"}
        if scope == "mine":
            return {d.id for d in docs if d.scope == "user" and d.owner_id == owner_id}
        return {d.id for d in docs}

    def ask(self, owner_id: str, question: str, scope: str = "all", school: str | None = None, *,
            limit: bool = False, client_ip: str | None = None, history: list[dict] | None = None) -> dict:
        """limit=True(화면에서 온 질문)이면 하루 질문 제한을 적용한다. 넘으면 RateLimitError.

        history: 화면이 보내는 최근 대화 [{"q": 질문, "a": 답변}, ...] (오래된 것부터). 서버는 저장하지 않고,
        "27년도거는?"처럼 앞 대화에 기대는 질문일 때만 검색어를 완전한 질문으로 바꾸는 데 쓴다.
        """
        question = (question or "").strip()
        if not question:
            raise UserInputError("질문을 입력해 주세요.")
        if len(question) > self.settings.max_question_chars:
            raise UserInputError(f"질문은 {self.settings.max_question_chars}자 이내로 입력해 주세요.")
        if scope not in SCOPES:
            raise UserInputError("자료 범위는 school, mine, all 중 하나여야 합니다.")

        started = time.perf_counter()
        error: str | None = None
        ai_error: dict | None = None     # 화면용 오류 정보 {code, message, retryable}
        masked: set[str] = set()         # 외부 AI에 보내기 전에 가린 개인정보 종류
        verified: bool | None = None
        answer, found, sources, mode = "", False, [], NOT_FOUND
        understood, followups = "", []   # 화면용: AI가 이해한 질문, 이어서 물을 질문 (프롬프트 v3)

        # 1) 안전 점검: 자살·자해 신호는 상담 연락처, 욕설·비하는 정중한 안내. AI는 부르지 않는다.
        #    (AI가 이런 질문을 차단해 '오류'로 끝나던 문제도 함께 막는다)
        flagged = safety.check(question)
        if flagged:
            return self._fixed_reply(owner_id, scope, question, school, safety.message(flagged, is_english(question)),
                                     flagged, started)

        # 하루 질문 제한: 상담 안내는 제한보다 먼저 처리해, 한도를 넘은 사람도 항상 받게 한다.
        if limit:
            self._check_daily_limit(owner_id, client_ip)

        # 2) "내 자료 요약해줘", "내가 올린 PDF에서…"처럼 내 자료를 가리키면 범위를 '내 자료'로 바꾼다.
        my_docs = [d for d in self.store.list_documents(owner_id) if d.scope == "user" and d.owner_id == owner_id]
        if mentions_my_documents(question) or (my_docs and asks_about_upload(question)):
            scope = "mine"
        if scope == "mine" and not my_docs:
            return self._fixed_reply(owner_id, scope, question, school,
                                     "아직 올린 자료가 없어요. 자료 탭에서 PDF를 올린 뒤 다시 물어봐 주세요. "
                                     "올린 파일은 '내 자료' 범위로 질문하면 그 파일 안에서만 찾아 답해요.",
                                     NOT_FOUND, started)

        # 질문에 학교 이름("난 대가대야", "계대 장학금")이 있으면 그 학교로 검색한다. 화면에서 고른 학교보다 우선.
        # 돌려준 school 값으로 화면이 선택 상자를 바꿔, 다음 질문부터도 그 학교로 찾게 한다.
        mentioned = detect_school(question, set(self.schools()))
        if mentioned:
            school = mentioned

        # "더 최신 파일 있어?", "어떤 자료 있어?": AI가 둘러대지 않도록 실제 가진 파일 목록으로 답한다.
        if scope != "mine" and asks_about_catalog(question):
            return self._fixed_reply(owner_id, scope, question, school, self._catalog_answer(school), GENERAL, started)

        # 외부 장학금을 보다가 "다른거", "더 있어?": 아직 안 보여 준 장학금을 DB에서 바로 꺼내 보여 준다.
        # AI가 질문을 풀어 쓰는 문장에 따라 이미 본 장학금이 다시 잡히거나 '찾지 못함'이 되던 문제 (12-30 '다른거').
        if scope == "all" and history and scholarships.wants_only_more(question):
            more = self._more_scholarships(clean_history(history, MORE_TURNS))
            if more:
                answer, sources, followups = more
                return self._fixed_reply(owner_id, scope, question, school, answer,
                                         GROUNDED if sources else GENERAL, started, sources, followups)

        # 근거 인용 방식은 판단 능력이 없어 엄격한 기준, AI 생성기는 후보를 넉넉히 넘기고 판단을 맡긴다.
        is_llm = self.generator.name != "extractive"

        # 영어 질문: 학교 자료가 한국어라 영어 그대로는 검색되지 않는다. AI로 한국어 검색어를 만든 뒤
        # 검색하고, 답은 영어로 쓰게 지시한다. 번역에 실패하면 영어 원문으로 검색한다 (대개 '찾지 못함').
        english = is_english(question)
        # 외부 AI로 보내는 글은 개인정보(이메일·휴대전화·주민번호·학번 같은 긴 숫자)를 가린다 (privacy.py).
        # DB 기록은 원문으로 한다. 검색어에서는 아래에서 개인정보 부분을 뺀다 (strip_personal).
        keep = self._public_contacts   # 학교 공개 연락처는 가리지 않는다
        safe_question = redact(question, keep)
        if safe_question != question:
            log.info("외부 AI로 보내기 전 질문의 개인정보 %d곳을 가림", count_redactions(question, safe_question))
        search_query, ask_text = question, safe_question
        if english:
            translate = getattr(self.generator, "translate_query", None)
            if translate:
                try:
                    search_query = translate(safe_question) or question
                except GenerationError as exc:
                    log.warning("영어 질문 번역 실패, 원문으로 검색: %s", exc)
            ask_text = safe_question + ENGLISH_DIRECTIVE.format(ko=redact(search_query, keep))

        # 이어지는 질문("27년도거는?", "근데 아까 그거"): 앞 대화를 보고 혼자서도 뜻이 통하는 질문으로 바꿔 검색한다.
        turns = clean_history(history)
        safe_turns = redact_turns(turns, keep)   # 앞 대화도 AI로 보내기 전에 가린다
        rewritten = None
        # 앞 대화가 있을 때 아주 짧은 질문("다른건", "왜?")도 이어지는 질문으로 본다
        if turns and not english and (is_follow_up(question) or len(re.sub(r"\s", "", question)) <= 4):
            rewrite = getattr(self.generator, "rewrite_query", None)
            if rewrite:
                try:
                    rewritten = rewrite(safe_question, safe_turns) or None
                except GenerationError as exc:
                    log.warning("이어지는 질문 재작성 실패, 앞 질문과 합쳐 검색: %s", exc)
            # AI가 없거나 실패하면 바로 앞 질문의 낱말을 함께 검색한다.
            search_query = rewritten or f"{turns[-1]['q']} {question}"
            ask_text = safe_question + HISTORY_DIRECTIVE.format(
                history="\n".join(f"사용자: {t['q']}" + (f"\n도우미: {t['a']}" if t.get("a") else "") for t in safe_turns),
                meaning=redact(search_query, keep))
            log.info("이어지는 질문을 앞 대화로 풀어 검색 (AI 재작성: %s)", bool(rewritten))   # 질문 내용은 로그에 남기지 않는다
        elif turns:
            # 이어지는 질문이 아니어도 앞 대화를 함께 보낸다: "내가 방금 뭐라 했어?" 같은 대화 질문에 답하고,
            # "반말로 해 줘"처럼 앞에서 정한 말투를 이어 가게 한다. 검색어는 바꾸지 않는다.
            ask_text = ask_text + CONTEXT_DIRECTIVE.format(
                history="\n".join(f"사용자: {t['q']}" + (f"\n도우미: {t['a']}" if t.get("a") else "") for t in safe_turns))

        # 질문 표현을 학교 자료의 말로 보강한다 ("학점 어디서 봐" → 성적조회)
        search_query = expand_query(strip_personal(search_query, keep))

        top_k = self.settings.top_k_llm if is_llm else self.settings.top_k
        threshold = self.settings.min_coverage_llm if is_llm else self.settings.min_coverage
        allowed = self._allowed_documents(owner_id, scope, school)
        # 학교가 정해졌으면 검색 범위가 그 학교 자료뿐이므로, 검색어에서 학교 이름을 빼고 핵심 낱말로 순위를 매긴다
        search_terms = strip_school_names(search_query, school)
        # AI에는 쪽 단위로 넘기므로(_expand_to_pages) 같은 쪽 조각이 자리를 겹쳐 차지하지 않게, 서로 다른 쪽 top_k개를 고른다
        hits = self.index.search(search_terms, allowed, top_k * 3 if is_llm else top_k)
        if is_llm:
            hits = distinct_pages(hits, top_k)
        # 내 자료가 있으면 전체 범위에서도 내 자료 조각에 자리를 남겨 둔다.
        # 학교 자료가 훨씬 많아서 "전과" 같은 질문이 학교 자료에만 밀려 내 자료가 빠지던 문제를 막는다.
        if scope == "all" and my_docs:
            mine_ids = {d.id for d in my_docs}
            my_hits = [h for h in self.index.search(search_terms, mine_ids, 2) if h.coverage >= 0.5]
            if my_hits:
                keys = {(h.chunk.document_id, h.chunk.chunk_id) for h in my_hits}
                hits = my_hits + [h for h in hits if (h.chunk.document_id, h.chunk.chunk_id) not in keys]
                hits = hits[:top_k]
        relevant = [h for h in hits if h.coverage >= threshold]
        # "요약해줘·정리해줘·무슨 내용이야" + 내 자료 범위: 검색어가 문서 내용과 겹치지 않아 검색이 실패하므로
        # 가장 최근에 올린(또는 질문에 이름이 나온) 내 파일의 앞쪽 페이지를 그대로 넘겨 요약하게 한다.
        if scope == "mine" and is_llm and (asks_for_summary(question) or not relevant):
            doc = pick_my_document(question, my_docs)
            relevant = [SearchHit(c, 1.0, 1.0) for c in self.index.document_pages(doc.id, self.settings.summary_pages)]
            if asks_for_summary(question):
                ask_text += f"\n(참고 자료는 사용자가 올린 '{doc.filename}' 파일입니다. 이 파일의 핵심 내용을 요약해 주세요.)"
        if is_llm:
            relevant = self._expand_to_pages(relevant)
        # "지금 신청할 수 있는 장학금 있어?": 외부 API로 수집한 모집 중 장학금을 학교 자료 뒤에 최대 3개 덧붙인다
        # 이어지는 질문이면 풀어 쓴 검색어("재단에서 주는 다른 장학금")까지 함께 본다
        external = self._external_scholarship_hits(
            question if search_query == question else f"{question} {search_query}", scope, turns)
        if external:
            relevant = relevant + external
            ask_text += EXTERNAL_DIRECTIVE
        # 관련 자료가 없어도 AI 생성기라면 부른다: 인사·소개·일반 질문은 프롬프트가 [일반]으로 답하고,
        # 학교 질문이면 NOT_FOUND를 돌려준다. 근거 인용 방식은 자료 없이 답할 수 없으므로 부르지 않는다.
        call_without_hits = self.settings.general_chat and is_llm
        if relevant or call_without_hits:
            try:
                ai_text, ai_hits = ask_text, relevant
                if is_llm:   # 외부 API로 나가는 유일한 답변 요청. 여기서 개인정보를 가린다
                    ai_text, ai_hits, masked = self._prepare_for_ai(question, ask_text, relevant, my_docs)
                generated = self.generator.generate(ai_text, ai_hits)
                understood = getattr(generated, "understood", "") or ""
                followups = list(getattr(generated, "followups", ()) or ())
                # 자료가 하나도 없는데 근거형 답을 냈다면 지어낸 것이므로 버린다.
                found = generated.found and bool(relevant)
                if generated.mode == GENERAL:
                    answer, mode = generated.text, GENERAL
                    # 일반 대화 답변은 근거 자료가 없으므로 학점·날짜·금액 같은 학사 숫자를 말하면 안 된다.
                    # ("졸업은 보통 130학점이에요"처럼 학교마다 다른 값을 일반 지식인 척 답하는 것을 막는다)
                    guessed = general_fact_numbers(answer, question)
                    if guessed:
                        log.warning("일반 대화 답변에 근거 없는 학사 숫자가 있어 버림: %s", sorted(guessed))
                        answer, mode = "", NOT_FOUND
                if found:
                    answer = generated.text
                    # AI가 [n] 번호를 빠뜨리면 예전에는 1번 자료를 출처로 붙였다 (엉뚱한 파일이 근거로 보이던 원인).
                    # 이제는 답변 단어가 실제로 많이 겹치는 자료만 출처로 쓰고, 그런 자료가 없으면 답을 버린다.
                    used = [relevant[i - 1] for i in generated.cited] or sources_by_overlap(answer, relevant)
                    if not used:
                        log.warning("출처 번호도 없고 답변과 겹치는 자료도 없어 답변을 버림")
                        found = False
                    # AI 답변 안전장치: 자료와 질문 어디에도 없는 숫자(학점, 날짜, 금액)가 있으면 지어낸 것으로 본다.
                    # 기준을 느슨하게 해 관련 낮은 자료가 넘어갈 때 "졸업 130학점 [1]" 같은 답을 막는다.
                    if found and is_llm:
                        invented = unsupported_numbers(answer, [h.chunk.text for h in relevant],
                                                       f"{question} {search_query}")
                        if invented:
                            log.warning("근거에 없는 숫자가 있어 답변을 버림: %s", sorted(invented))
                            found = False
                    if found and self.settings.verify_answers:
                        verified = verify(answer, [h.chunk.text for h in used]).passed
                        found = verified
                    if found:
                        mode = GROUNDED
                        sources = [self._source(h, answer) for h in used]
            except GenerationError as exc:
                error = str(exc)
                ai_error = ai_error_info(exc.code, english)
                log.warning("답변 생성 실패: %s", exc)

        if error:
            mode = "error"
        if not found and mode != GENERAL:
            answer = ai_error["message"] if ai_error else self._fallback_message(school, english=english)
            sources = []
            followups = []   # 찾지 못한 질문의 추천은 또 '찾지 못함'으로 이어지기 쉬워서 보여 주지 않는다
        # 이어지는 질문은 앞 대화로 다시 쓴 질문이 더 정확하다. 원래 질문과 사실상 같으면 보여 주지 않는다.
        understood = rewritten or understood
        if _same_question(understood, question) or len(understood) > 60:   # 너무 긴 풀이는 오히려 읽기 어렵다
            understood = ""

        latency_ms = int((time.perf_counter() - started) * 1000)
        log_id = self.store.add_log(
            owner_id=owner_id, scope=scope, user_input=question, ai_output=answer, found=found,
            sources=sources, latency_ms=latency_ms, prompt_version=self.settings.prompt_version,
            generator=self.generator.name, verified=verified, error=error, answer_mode=mode,
            school=school or None,
        )
        return {
            "answer": answer,
            "sources": sources,
            "found": found,
            "mode": mode,  # grounded(자료 근거) / general(일반 대화, 근거 없음) / not_found / error
            "school": school or None,  # 이번 질문에 적용한 학교 (질문에서 알아들은 학교 포함). 없으면 전체
            "lang": "en" if english else "ko",
            "log_id": log_id,
            "latency_ms": latency_ms,
            "prompt_version": self.settings.prompt_version,
            "understood": understood,   # "💡 이렇게 이해했어요" (없으면 빈 문자열)
            "followups": followups,     # 이어서 물어보기 버튼 (최대 3개)
            "masked": sorted(masked),   # AI에 보내기 전에 가린 개인정보 종류 (값은 없음)
            "error": ai_error,          # mode가 error일 때만 {code, message, retryable}
        }

    # ---------- 외부 AI로 보내기 전 개인정보 가림 ----------
    def _prepare_for_ai(self, question: str, ask_text: str, hits: list[SearchHit], my_docs: list[DocumentRow],
                        ) -> tuple[str, list[SearchHit], set[str]]:
        """AI에 보낼 질문·자료 사본과 가린 종류를 만든다. 원본 hits는 화면 근거 표시와 답변 검사에 그대로 쓴다.

        내가 올린 자료가 개인 문서로 보이면(파일 이름이나 본문에 학번·이름 등이 있으면)
        "홍길동_20231234_성적표.pdf" 같은 파일 이름을 별명으로 바꾼다.
        """
        keep = self._public_contacts
        mine = {d.id: d.filename for d in my_docs}
        _, kinds = mask(question, keep)
        personal = {doc_id for doc_id, name in mine.items() if mask(name, keep)[1]}
        for h in hits:
            if h.chunk.document_id in mine:
                found = mask(h.chunk.text, keep)[1]
                kinds |= found
                if found:
                    personal.add(h.chunk.document_id)
        alias = {doc_id: f"내가 올린 자료 {i}.pdf" for i, doc_id in enumerate(mine, start=1) if doc_id in personal}
        text = ask_text
        for doc_id, name in alias.items():
            text = text.replace(mine[doc_id], name)
        text = redact(text, keep)   # 앞 대화·검색어까지 합쳐진 최종 글을 한 번 더 확인한다
        if kinds:
            text += MASKED_DIRECTIVE
        return text, redact_user_hits(hits, set(mine), keep, alias), kinds

    # ---------- 관리자 설정 (공지 배너, 하루 질문 제한) ----------
    LIMIT_KEYS = ("daily_question_limit", "daily_ip_limit", "daily_total_limit")
    NOTICE_LEVELS = ("info", "warn")

    def _setting_json(self, key: str) -> dict:
        try:
            value = json.loads(self.store.get_setting(key) or "{}")
            return value if isinstance(value, dict) else {}
        except (ValueError, TypeError):
            return {}

    def limits(self) -> dict:
        """하루 질문 제한. 관리자 화면에서 정한 값이 있으면 그것, 없으면 환경변수 값. 0 = 제한 없음."""
        saved = self._setting_json("limits")
        out = {}
        for k in self.LIMIT_KEYS:
            v = saved.get(k)
            out[k] = int(v) if isinstance(v, int) and v >= 0 else getattr(self.settings, k)
        return out

    def set_limits(self, values: dict, admin: str) -> dict:
        new = self.limits()
        for k in self.LIMIT_KEYS:
            if k in values and values[k] is not None:
                v = values[k]
                if not isinstance(v, int) or isinstance(v, bool) or not 0 <= v <= 100_000:
                    raise UserInputError("질문 제한은 0~100000 사이 정수로 입력해 주세요 (0 = 제한 없음).")
                new[k] = v
        self.store.set_setting("limits", json.dumps(new), admin)
        log.info("관리자 %s: 하루 질문 제한 변경 %s", admin, new)
        return new

    def notice(self) -> dict:
        """공지 배너. 꺼져 있거나 문구가 없으면 enabled=False."""
        saved = self._setting_json("notice")
        text = str(saved.get("text") or "").strip()
        level = saved.get("level") if saved.get("level") in self.NOTICE_LEVELS else "info"
        return {"enabled": bool(saved.get("enabled")) and bool(text), "text": text, "level": level,
                "updated_at": saved.get("updated_at")}

    def set_notice(self, text: str, level: str, enabled: bool, admin: str) -> dict:
        text = (text or "").strip()
        if len(text) > 300:
            raise UserInputError("공지는 300자 이내로 써 주세요.")
        if enabled and not text:
            raise UserInputError("공지 문구를 입력해 주세요.")
        value = {"text": text, "level": level if level in self.NOTICE_LEVELS else "info", "enabled": bool(enabled),
                 "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        self.store.set_setting("notice", json.dumps(value, ensure_ascii=False), admin)
        log.info("관리자 %s: 공지 %s", admin, "켬" if value["enabled"] else "끔")
        return self.notice()

    def delete_log(self, log_id: int, admin: str) -> None:
        if not self.store.delete_log(log_id):
            raise NotFoundError("이미 지워졌거나 없는 질문 기록이에요.")
        log.info("관리자 %s: 질문 기록 #%d 삭제", admin, log_id)

    def _check_daily_limit(self, owner_id: str, client_ip: str | None) -> None:
        cfg = SimpleNamespace(**self.limits())
        now = datetime.now(KST)
        day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        if cfg.daily_total_limit and self.store.count_questions_since(day_start) >= cfg.daily_total_limit:
            raise RateLimitError("오늘 서비스 전체 질문 수가 한도에 도달했어요. 내일 다시 이용해 주세요.")
        if cfg.daily_question_limit and \
                self.store.count_questions_since(day_start, owner_id) >= cfg.daily_question_limit:
            raise RateLimitError(f"질문은 하루 {cfg.daily_question_limit}개까지 할 수 있어요. "
                                 "내일(자정 이후) 다시 물어봐 주세요.")
        if cfg.daily_ip_limit and client_ip:
            # IP별 횟수는 서버 메모리에만 센다 (재시작하면 초기화). 브라우저 ID를 바꿔 가며 묻는 것을 막는 용도.
            with self._ip_lock:
                key = (day_start.date().isoformat(), client_ip)
                if self._ip_counts.get(key, 0) >= cfg.daily_ip_limit:
                    raise RateLimitError("이 네트워크에서 오늘 질문할 수 있는 수를 넘었어요. 내일 다시 이용해 주세요.")
                if key[0] not in {k[0] for k in self._ip_counts}:
                    self._ip_counts.clear()   # 날짜가 바뀌면 어제 기록은 버린다
                self._ip_counts[key] = self._ip_counts.get(key, 0) + 1

    def _catalog_answer(self, school: str | None) -> str:
        docs = sorted((d for d in self.store.list_documents(SCHOOL_OWNER) if d.scope == "school"),
                      key=lambda d: d.filename)
        if school:
            mine = [d for d in docs if school_of(d.filename) == school]
            if not mine:
                return f"{school} 자료는 아직 등록되어 있지 않아요."
            lines = [f"• {document_title(d.filename)} ({d.pages}쪽)" for d in mine]
            return (f"{school} 자료는 지금 {len(mine)}종이 있어요. 각 대학 공식 홈페이지에서 확인해 옮긴 자료예요.\n"
                    + "\n".join(lines)
                    + "\n여기 없는 학기·학년도 일정은 아직 등록되지 않은 거예요. 최신 공지는 학교 홈페이지 학사공지에서 "
                      "확인해 주세요. " + contact_line(school, fallback=self.settings.not_found_contact))
        known = set(SCHOOL_CONTACTS)
        counts = Counter(school_of(d.filename) for d in docs if school_of(d.filename) in known)
        if not counts:   # 학교 이름 없는 자료(가상 자료 등): 파일 목록을 그대로 보여 준다
            return (f"지금 등록된 자료는 {len(docs)}종이에요.\n"
                    + "\n".join(f"• {d.filename.rsplit('.', 1)[0].replace('_', ' ')} ({d.pages}쪽)" for d in docs))
        return ("지금 등록된 학교 자료예요. 학교를 고르고 다시 물어보면 파일 목록을 보여 드려요.\n"
                + "\n".join(f"• {name}: {n}종" for name, n in sorted(counts.items())))

    def _fixed_reply(self, owner_id: str, scope: str, question: str, school: str | None, answer: str, mode: str,
                     started: float, sources: list[dict] | None = None, followups: list[str] | None = None) -> dict:
        """AI를 부르지 않고 정해진 문장으로 답한다 (위기 안내, 부적절한 표현 안내, 올린 자료 없음)."""
        latency_ms = int((time.perf_counter() - started) * 1000)
        log_id = self.store.add_log(
            owner_id=owner_id, scope=scope, user_input=question, ai_output=answer, found=bool(sources), sources=sources or [],
            latency_ms=latency_ms, prompt_version=self.settings.prompt_version, generator="rule", verified=None,
            error=None, answer_mode=mode, school=school or None,
        )
        return {"answer": answer, "sources": sources or [], "found": bool(sources), "mode": mode,
                "school": school or None, "followups": followups or [],
                "lang": "en" if is_english(question) else "ko", "log_id": log_id, "latency_ms": latency_ms,
                "prompt_version": self.settings.prompt_version}

    def _fallback_message(self, school: str | None, *, english: bool) -> str:
        """찾지 못함 안내. 학교를 알면 그 학교 학사 담당 부서 전화번호를 알려 준다."""
        if english:
            return ("I couldn't find this in the registered university documents. "
                    + contact_line(school, english=True))
        return "등록된 자료에서 관련 내용을 찾지 못했습니다. " + contact_line(
            school, fallback=self.settings.not_found_contact)

    # ---------- 많이 묻는 질문 ----------
    def recent_logs(self, limit: int = 30) -> list[dict]:
        """대시보드용 최근 질문·답변·피드백. 누구나 보는 화면이므로 질문·의견 속 긴 숫자(학번·전화번호)와 이메일은 가린다."""
        items = self.store.recent_logs(limit)
        school_ids = {d.id for d in self.store.list_documents(SCHOOL_OWNER) if d.scope == "school"}
        for it in items:
            # 사용자가 올린 자료로 답한 질문(내 자료 범위이거나 근거가 학교 자료가 아님)은 질문·답변 모두 가린다.
            # 대시보드는 누구나 보므로, 남의 PDF 요약이 그대로 보이면 개인 자료가 새어 나간다.
            private = it.pop("scope", None) == "mine" or any(
                s.get("document_id") and s["document_id"] not in school_ids
                and not str(s["document_id"]).startswith("ext:")   # 외부 공개 자료(수집한 장학금)는 공개
                for s in it["sources"])
            for s in it["sources"]:
                s.pop("document_id", None)
            it["sources"] = it["sources"][:3]
            if private:
                it["question"] = PRIVATE_QUESTION
                it["answer"] = PRIVATE_ANSWER
                it["sources"] = []
                it["feedback"]["comments"] = []
                continue
            if it["mode"] == safety.CRISIS:   # 위기 신호가 담긴 글은 공개 화면에 내용을 보이지 않는다
                it["question"] = "(상담 연락처를 안내한 질문 · 내용 비공개)"
                it["feedback"]["comments"] = []
                continue
            if it["mode"] == safety.MODERATED:
                it["question"] = "(부적절한 표현이 포함된 질문 · 내용 비공개)"
            it["question"] = mask_private(it["question"])
            it["answer"] = it["answer"][:800]   # 답변은 학교 공식 자료(문의처 전화번호 등)라 가리지 않음
            it["feedback"]["comments"] = [mask_private(c)[:300] for c in it["feedback"]["comments"]]
        return items

    def popular_questions(self, school: str | None = None, limit: int = 5) -> list[dict]:
        """최근 질문을 모아 많이 물은 순서로 돌려준다.

        다른 사용자에게 보이는 목록이므로 아래 조건을 모두 만족한 질문만 쓴다.
          - 학교 자료를 근거로 답한 질문 (일반 대화·찾지 못함·오류 제외: 장난·개인 사정 질문이 걸러짐)
          - 서로 다른 사용자 POPULAR_MIN_USERS명 이상이 물은 질문 (한 사람이 반복해서 순위를 올릴 수 없음)
          - 전화번호·학번처럼 긴 숫자나 이메일이 없는 질문, 길이 4~60자
        같은 질문은 띄어쓰기·물음표를 무시하고 묶고, 가장 많이 쓰인 표현을 보여 준다.
        """
        rows = self.store.recent_questions(self.settings.popular_days)
        users: dict[str, set[str]] = defaultdict(set)
        texts: dict[str, Counter] = defaultdict(Counter)
        for owner, text, row_school in rows:
            if school and row_school != school:
                continue
            text = (text or "").strip()
            if not _shareable(text):
                continue
            key = _question_key(text)
            users[key].add(owner)
            texts[key][text] += 1
        ranked = sorted(
            (k for k in users if len(users[k]) >= self.settings.popular_min_users),
            key=lambda k: (len(users[k]), sum(texts[k].values())), reverse=True,
        )
        return [
            {"question": texts[k].most_common(1)[0][0], "users": len(users[k]),
             "tag": question_tag(texts[k].most_common(1)[0][0])}
            for k in ranked[:limit]
        ]

    def _expand_to_pages(self, hits: list[SearchHit]) -> list[SearchHit]:
        """조각 대신 그 조각이 있는 쪽 전체를 넘긴다. 같은 쪽은 한 번만, 검색 순위는 유지한다.

        표나 목록이 조각 경계에서 잘려 답의 일부만 전달되는 문제를 막고, 근거 표시(파일·쪽)와 단위를 맞춘다.
        """
        seen: set[tuple[str, int]] = set()
        pages: list[SearchHit] = []
        for h in hits:
            key = (h.chunk.document_id, h.chunk.page)
            if key in seen:
                continue
            seen.add(key)
            text = self.index.page_text(*key) or h.chunk.text
            pages.append(SearchHit(IndexedChunk(h.chunk.chunk_id, h.chunk.document_id, h.chunk.filename,
                                                h.chunk.page, text), h.score, h.coverage))
        return pages

    def _open_scholarships(self) -> tuple[list[dict], date]:
        """모집 중인 외부 장학금과 오늘 날짜 (DB 조회는 10분마다 한 번)."""
        today = datetime.now(KST).date()
        cached = self._sch_cache
        if not cached or cached[0] != today or time.monotonic() - cached[1] > 600:
            try:
                rows = self.store.open_scholarships(today)
            except Exception as exc:   # 수집 표 문제로 질문 답변이 막히면 안 된다
                log.warning("수집한 장학금을 읽지 못함: %s", exc)
                rows = []
            self._sch_cache = cached = (today, time.monotonic(), rows)
        return cached[2], today

    def _more_scholarships(self, turns: list[dict]) -> tuple[str, list[dict], list[str]] | None:
        """앞에서 외부 장학금을 이야기했으면 (답변, 근거, 추천 질문). 다른 주제였으면 None (원래 흐름으로)."""
        topic = scholarships.topic_before(turns)
        if topic is None:
            return None
        rows, today = self._open_scholarships()
        shown = "\n".join(t["a"] for t in turns)
        seen = [r for r in rows if scholarships.shown_in(r, shown)]
        about = scholarships.asks_open_scholarship(topic) or bool(scholarships.mentioned(rows, topic))
        if not seen or (topic and not about):
            return None
        left = [r for r in rows if not scholarships.shown_in(r, shown)]
        picked = scholarships.rank(left, topic, today)
        note = ""
        if not picked and left:   # "이공계 장학금" 다음의 "다른거"인데 조건에 맞는 게 더 없음
            picked, note = scholarships.rank(left, "", today), "조건에 맞는 장학금은 앞에서 보여 드린 게 전부예요. "
        if not picked:
            return ("지금 모집 중인 외부 장학금은 앞에서 보여 드린 게 전부예요. 자료는 한국장학재단이 새 목록을 올리면 "
                    "자동으로 바뀌어요. 교내 장학금이 궁금하면 \"교내 장학금 종류는?\"이라고 물어봐 주세요."), [], []
        rest = len(left) - len(picked)
        answer = (note + "아직 안 보여 드린 모집 중 장학금이에요.\n\n"
                  + "\n\n".join(scholarships.describe(r) for r in picked)
                  + "\n\n신청 전에 운영기관 홈페이지에서 최신 공고를 꼭 확인하세요."
                  + (f" 이 밖에 {rest}건이 더 있어요." if rest else ""))
        sources = [self._source(scholarships.to_hit(r), str(r.get("name") or "")) for r in picked]
        return answer, sources, (["다른 장학금 더 있어?"] if rest else [])

    def _external_scholarship_hits(self, question: str, scope: str, turns: list[dict] | None = None) -> list[SearchHit]:
        """전체 범위에서 모집 중인 장학금을 묻거나 수집한 장학금을 이름으로 물으면, 맞는 것 최대 3개.

        DB 조회는 10분마다 한 번. 이름으로 묻는 질문은 주로 '이어서 물어보기' 버튼에서 온다.
        """
        if scope != "all":
            return []
        rows, today = self._open_scholarships()
        # "다른 이공계 장학금은?": 앞 답변에서 이미 보여 준 장학금은 빼고 찾는다
        if turns and scholarships.asks_more(question):
            shown = "\n".join(t.get("a", "") for t in turns)
            rows = [r for r in rows if not scholarships.shown_in(r, shown)]
        picked = scholarships.mentioned(rows, question)
        if not picked and scholarships.asks_open_scholarship(question):
            picked = scholarships.rank(rows, question, today)
        return [scholarships.to_hit(r) for r in picked]

    @staticmethod
    def _source(hit: SearchHit, answer: str) -> dict:
        src = {"document_id": hit.chunk.document_id, "file": hit.chunk.filename,
               "page": hit.chunk.page, "excerpt": best_excerpt(hit.chunk.text, answer)}
        if hit.chunk.document_id == scholarships.EXTERNAL_DOC_ID:
            # 외부 자료는 PDF가 없으므로 장학금 홈페이지(없으면 공공데이터포털)로 연결한다
            m = re.search(r"^홈페이지: (https?://\S+)", hit.chunk.text, re.M)
            src["url"] = m.group(1) if m else scholarships.SOURCE_URL
        return src

    # ---------- 피드백 ----------
    def feedback(self, owner_id: str, log_id: int, rating: int, comment: str | None) -> None:
        if rating not in (1, -1):
            raise UserInputError("rating은 1(도움이 됨) 또는 -1(아쉬움)이어야 합니다.")
        if comment is not None and len(comment) > 500:
            raise UserInputError("의견은 500자 이내로 입력해 주세요.")
        if self.store.log_owner(log_id) != owner_id:
            raise NotFoundError("답변 기록을 찾을 수 없습니다.")
        self.store.upsert_feedback(log_id, owner_id, rating, (comment or "").strip() or None)


_LONG_NUMBER = re.compile(r"\d[\d\- ]{5,}\d")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")


_MY_DOCS_RE = re.compile(
    r"(내|제|나의|저의)\s*(가\s*)?(자료|파일|pdf|문서|글|업로드)"
    r"|(내가|제가)\s*(올린|업로드한|넣은|첨부한)"
    r"|(올린|업로드한|첨부한)\s*(자료|파일|pdf|문서|글)",
    re.IGNORECASE,
)
_SUMMARY_RE = re.compile(r"요약|정리해|핵심|간추|줄여|무슨\s*내용|어떤\s*내용|내용\s*(알려|설명|뭐)|summar", re.IGNORECASE)


# 이어지는 질문에 붙이는 맥락. 답은 여전히 [참고 자료]로만 하고, 이전 답변은 근거가 아니다.
HISTORY_DIRECTIVE = ("\n\n(이 질문은 앞 대화에 이어지는 질문입니다. 뜻: {meaning}\n"
                     "앞 대화는 질문의 뜻을 이해하는 데만 쓰고, 사실은 [참고 자료]로만 답하세요.\n"
                     "[앞 대화]\n{history})")
CONTEXT_DIRECTIVE = ("\n\n(참고용 앞 대화입니다. 사용자가 앞에서 한 말을 묻거나 앞에서 말투를 정했다면 이 기록을 쓰세요. "
                     "학교 사실은 [참고 자료]로만 답하세요.\n[앞 대화]\n{history})")
MASKED_DIRECTIVE = ("\n\n([전화번호], [숫자 가림]처럼 대괄호로 표시된 곳은 개인정보 보호를 위해 서버가 가린 값입니다. "
                    "가린 값을 추측하거나 다시 묻거나 언급하지 말고, 나머지 질문에만 참고 자료로 답하세요.)")

# AI 호출 실패 안내: 종류 → (다시 시도하면 될 수 있는지, 한국어, 영어). 내부 원인(HTTP 상태, 키 문제)은 로그에만 남긴다.
_AI_ERRORS = {
    "ai_timeout": (True, "AI 응답이 늦어져 멈췄어요. 다시 시도해 주세요.",
                   "The AI took too long to respond. Please try again."),
    "ai_busy": (True, "지금 AI에 질문이 몰려 답을 만들지 못했어요. 잠시 후 다시 시도해 주세요.",
                "The AI is busy right now. Please try again in a moment."),
    "ai_unavailable": (True, "AI 서버에 연결하지 못했어요. 잠시 후 다시 시도해 주세요.",
                       "Could not reach the AI server. Please try again in a moment."),
    "ai_bad_response": (True, "답변을 만드는 중 문제가 생겼어요. 다시 시도해 주세요.",
                        "Something went wrong while writing the answer. Please try again."),
    "ai_blocked": (False, "이 질문에는 AI가 답을 만들지 않았어요. 표현을 바꿔 다시 물어봐 주세요.",
                   "The AI could not answer this question. Please rephrase it."),
    "ai_config": (False, "지금은 AI 답변을 쓸 수 없어요. 문제가 계속되면 운영팀에 알려 주세요.",
                  "AI answers are unavailable right now. Please let the team know if this continues."),
}


def ai_error_info(code: str, english: bool = False) -> dict:
    code = code if code in _AI_ERRORS else "ai_unavailable"
    retryable, ko, en = _AI_ERRORS[code]
    return {"code": code, "message": en if english else ko, "retryable": retryable}


HISTORY_TURNS = 3          # AI에게 맥락으로 넘기는 최근 대화 수
MORE_TURNS = 6             # "다른거"에서 이미 보여 준 장학금을 확인할 때 보는 대화 수 (화면이 최대 6개를 보냄)
HISTORY_ANSWER_CHARS = 800  # 앞 답변은 앞부분만 (장학금 3개 목록이 다 들어갈 만큼)

# 앞 대화에 기대는 질문의 표시: 지시어, '아까', '~거는?', '~도?', 짧은 되묻기
_FOLLOW_UP_RE = re.compile(
    r"^(근데|그럼|그러면|그러니까|그리고|그건|그거|그것|저거|그때|거기|또|아니)\b|^(그|저)\s|"
    r"^(다른|딴|나머지|그\s*외|그\s*밖)|^(더|또)\s*(있|없|알려|보여|추천|말해|뭐)|"   # "다른건", "더 있어?", "나머지는?" (2026-12-30: '다른건'이 전공 안내로 샌 문제)
    r"아까|방금|위에서|그거|그건|그것|저거|거기서|그 ?(파일|자료|기간|날짜|학교|장학금|조건)|"
    r"\S+(거|것)(는|은|도)\s*[?？]?\s*$|"
    r"\S+거는|\S+것도|"
    r"(아니야|아니고|아닌가|말고|맞아|맞지|맞나)\s*[?？]?\s*$|"
    r"^\S{1,12}(은|는|도|이랑|하고)\s*(요)?\s*[?？]\s*$"
)


# 가진 자료를 묻는 질문 ("더 최신 파일 있어?", "어떤 자료 있어?", "자료는 언제 기준이야?"). 주제가 붙은 질문
# ("휴학 관련 자료 있어?")은 검색으로 답해야 하므로 걸리지 않게 한다.
_CATALOG_RE = re.compile(
    r"(어떤|무슨|뭔|어느)\s*(자료|파일|문서)|(자료|파일|문서)\s*(목록|리스트)|"
    r"(더\s*)?(최신|새로운|새|업데이트된?)\s*(자료|파일|문서)|"
    r"(자료|파일|문서)\S*\s*(언제|몇\s*학기|몇\s*년도?)\s*(기준|거|까지)"
)


# "어떤 문서를 제출해야 해?"처럼 제출 서류를 묻는 말은 자료 목록 질문이 아니다.
_PAPERWORK_RE = re.compile(r"제출|내야|필요|준비|첨부|챙겨|떼야|발급|서류")


def asks_about_catalog(question: str) -> bool:
    q = question or ""
    return bool(_CATALOG_RE.search(q)) and not _PAPERWORK_RE.search(q)


def document_title(filename: str) -> str:
    """'계명대_학사업무_세부일정_2026-2.pdf' → '학사업무 세부일정 2026-2'."""
    stem = filename.rsplit(".", 1)[0]
    return stem.split("_", 1)[1].replace("_", " ") if "_" in stem else stem


def is_follow_up(question: str) -> bool:
    """'27년도거는 아직 없지?', '근데 왜 아까…', '전과 아니야?', '2학기는?' 같은 이어지는 질문인지."""
    return bool(_FOLLOW_UP_RE.search((question or "").strip()))


def clean_history(history: list[dict] | None, limit: int = HISTORY_TURNS) -> list[dict]:
    """화면이 보낸 대화 기록을 최근 limit개, 길이 제한한 {q, a} 목록으로 정리한다."""
    turns = []
    for t in history or []:
        if not isinstance(t, dict):
            continue
        q = str(t.get("q") or "").strip()[:300]
        a = str(t.get("a") or "").strip()[:HISTORY_ANSWER_CHARS]
        if q:
            turns.append({"q": q, "a": a})
    return turns[-limit:]


# 외부 장학금 근거를 붙였을 때 AI에게 덧붙이는 지시
EXTERNAL_DIRECTIVE = ("\n(참고 자료 중 '[외부 장학금]'은 한국장학재단이 공개한 학자금 지원정보입니다. 모집기간·자격·금액은 "
                      "자료에 적힌 그대로만 안내하고, 신청 전에 운영기관 홈페이지에서 최신 공고를 확인하라고 덧붙이세요.)")

PRIVATE_QUESTION = "(내 자료에 대한 질문 · 내용 비공개)"
PRIVATE_ANSWER = "(사용자가 올린 자료를 바탕으로 한 답변이라 공개하지 않아요)"


# 학교마다 값이 다른 학사 숫자: 학점·점수·금액·날짜·기간·비율·횟수
_FACT_NUMBER_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:학점|점|원|만\s*원|천\s*원|월|일|%|퍼센트|학기|학년도|년|회|주|시간)")


def general_fact_numbers(answer: str, question: str) -> set[str]:
    """일반 대화 답변 속 학사 숫자 중 질문에 없는 것. 비어 있으면 통과."""
    asked = {_norm_number(n) for n in numbers_in(question)}
    return {n for n in _FACT_NUMBER_RE.findall(answer) if _norm_number(n) not in asked}


def distinct_pages(hits: list[SearchHit], limit: int) -> list[SearchHit]:
    """검색 순위를 지키면서 서로 다른 쪽의 조각만 limit개 남긴다."""
    best: dict[tuple[str, int], SearchHit] = {}
    for h in hits:
        best.setdefault((h.chunk.document_id, h.chunk.page), h)
    return list(best.values())[:limit]


def sources_by_overlap(answer: str, hits: list[SearchHit], min_ratio: float = 0.5, limit: int = 2) -> list[SearchHit]:
    """출처 번호 없는 답변의 근거 찾기: 답변 단어의 min_ratio 이상이 들어 있는 자료만, 많이 겹치는 순으로."""
    words = set(tokenize(answer))
    if not words:
        return []
    scored = []
    for h in hits:
        ratio = len(words & set(tokenize(h.chunk.text))) / len(words)
        if ratio >= min_ratio:
            scored.append((ratio, h))
    scored.sort(key=lambda x: x[0], reverse=True)
    return [h for _, h in scored[:limit]]


def mentions_my_documents(question: str) -> bool:
    """'내 자료', '내가 올린 PDF', '업로드한 파일'처럼 사용자가 올린 자료를 가리키는지."""
    return bool(_MY_DOCS_RE.search(question or ""))


# "올린거", "이 파일", "방금 업로드한 거"처럼 대상을 가리키는 말. "등록금 올린 거 사실이야?" 같은 질문과
# 섞이지 않도록, 요약·내용 요청과 함께 나올 때만 내 자료로 본다 (asks_about_upload).
_POINT_AT_UPLOAD_RE = re.compile(
    r"(올린|업로드\s*한|첨부한|넣은)\s*(거|것|게|걸)"
    r"|(이|그|방금|아까)\s*(파일|pdf|문서|자료)"
    r"|(방금|아까)\s*(올린|업로드|첨부)",
    re.IGNORECASE,
)
# 대상 없이 요약만 부탁하는 말 ("요약해줘", "이거 요약 좀", "정리해 주세요")
_BARE_SUMMARY_RE = re.compile(
    r"\s*(이거|그거|이것|그것|저거)?\s*(좀\s*)?(요약|정리|핵심|간추려|줄여)\S*"
    r"\s*(좀|만)?\s*(해\s*줘|해\s*주세요|해\s*봐|부탁해|부탁)?\s*(좀)?\s*[?.!~]*\s*",
)


def asks_about_upload(question: str) -> bool:
    """올린 자료가 있을 때만 쓴다. '올린거 요약해줘', '이 파일 무슨 내용이야', 대상 없는 '요약해줘'."""
    q = question or ""
    if not asks_for_summary(q):
        return False
    return bool(_POINT_AT_UPLOAD_RE.search(q) or _BARE_SUMMARY_RE.fullmatch(q))


def asks_for_summary(question: str) -> bool:
    return bool(_SUMMARY_RE.search(question or ""))


def pick_my_document(question: str, docs: list[DocumentRow]):
    """질문에 파일 이름의 낱말(2글자 이상)이 나오면 그 파일, 아니면 가장 최근에 올린 파일."""
    q = (question or "").lower()
    best, best_hits = None, 0
    for d in docs:
        stem = re.sub(r"\.pdf$", "", d.filename, flags=re.IGNORECASE).lower()
        hits = sum(1 for w in re.findall(r"[0-9a-z가-힣]{2,}", stem) if w in q)
        if hits > best_hits:
            best, best_hits = d, hits
    return best or max(docs, key=lambda d: d.created_at or "")


def _same_question(a: str, b: str) -> bool:
    """띄어쓰기·문장부호·물음표만 다른 같은 질문인지."""
    norm = lambda t: re.sub(r"[\s?.!~,·]+", "", t or "")
    return not a or norm(a) == norm(b)


def mask_private(text: str | None) -> str:
    """공개 대시보드에 보여 주기 전에 학번·전화번호 같은 긴 숫자와 이메일을 가린다."""
    text = _EMAIL.sub("[이메일]", text or "")
    return _LONG_NUMBER.sub("[숫자 가림]", text)


def _shareable(text: str) -> bool:
    """많이 묻는 질문에 보여 줘도 되는지 (개인정보가 섞였을 만한 질문은 뺀다)."""
    return 4 <= len(text) <= 60 and "@" not in text and not _LONG_NUMBER.search(text)


def _question_key(text: str) -> str:
    """띄어쓰기·문장부호·대소문자를 무시한 비교용 값 ("휴학 신청 언제야?" == "휴학신청 언제야")."""
    return re.sub(r"[\s?!.,~…·'\"]+", "", text.lower())


_TAG_RULES = (
    ("장학", ("장학", "scholarship")),
    ("학적", ("휴학", "복학", "자퇴", "제적", "군", "전역", "leave", "return")),
    ("성적", ("성적", "학사경고", "평점", "grade", "gpa")),
    ("수강", ("수강", "학점", "course", "credit")),
    ("일정", ("일정", "시험", "고사", "언제", "기간", "exam", "when")),
    ("문의", ("문의", "전화", "연락", "contact", "phone")),
)


def question_tag(text: str) -> str:
    """질문 분류 표시(화면의 색 꼬리표). 앞의 규칙이 우선한다."""
    low = text.lower()
    for tag, words in _TAG_RULES:
        if any(w in low for w in words):
            return tag
    return "기타"


def school_of(filename: str) -> str:
    """'대구가톨릭대_휴학복학_안내.pdf' -> '대구가톨릭대'. 구분자가 없으면 빈 문자열."""
    head, sep, _rest = filename.partition("_")
    return head if sep else ""


def _norm_number(n: str) -> str:
    """3.0과 3, 03과 3을 같은 숫자로 본다."""
    try:
        d = Decimal(n).normalize()
    except InvalidOperation:
        return n
    return format(d, "f")


def unsupported_numbers(answer: str, source_texts: list[str], question: str) -> set[str]:
    allowed = {_norm_number(n) for n in numbers_in(" ".join(source_texts) + " " + question)}
    return {n for n in numbers_in(answer) if _norm_number(n) not in allowed}


def best_excerpt(chunk_text: str, answer: str, limit: int = EXCERPT_CHARS) -> str:
    """근거 카드에 보여 줄 원문 일부: 답변과 가장 많이 겹치는 문장을 고른다."""
    answer_tokens = set(tokenize(answer))
    sentences = split_sentences(chunk_text)
    if not sentences:
        return chunk_text[:limit]
    best = max(sentences, key=lambda s: len(set(tokenize(s)) & answer_tokens) / (len(set(tokenize(s))) or 1))
    return best if len(best) <= limit else best[:limit].rstrip() + "…"
