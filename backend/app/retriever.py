"""BM25 기반 검색기.

로컬 개발과 평가에서 API 키 없이 동작하는 기본 검색기다.
임베딩 + pgvector 검색(database/supabase_schema.sql의 match_chunks)으로 바꿀 때도
search()의 입력과 출력 형식만 지키면 나머지 코드는 그대로 쓸 수 있다.

시간 복잡도: 질의 토큰 q개, 후보 조각 n개일 때 O(q·n). 수천 조각까지는 충분하다.
그 이상은 역색인 또는 pgvector 근사 검색(ivfflat/hnsw)으로 바꾼다.
"""

from __future__ import annotations

import math
import threading
from collections import Counter
from dataclasses import dataclass

from .text import tokenize


@dataclass(frozen=True)
class IndexedChunk:
    chunk_id: int
    document_id: str
    filename: str
    page: int
    text: str


@dataclass(frozen=True)
class SearchHit:
    chunk: IndexedChunk
    score: float
    coverage: float  # 질문의 핵심 토큰이 조각에 얼마나 들어 있는지 (0~1, idf 가중)


# 질문 낱말이 파일 이름에도 있으면 점수를 조금 올린다 (12-22).
# 자료가 많아지면서 "휴학 신청" 질문에 '휴학복학_안내.pdf'보다 휴학을 한 줄 언급한 '등록금 분납' 같은 자료가
# 앞에 오던 문제를 막는다. 본문 점수가 0인 조각은 올리지 않는다 (파일 이름만으로는 검색되지 않음).
FILENAME_BOOST = 0.6


def _title_tokens(filename: str) -> set[str]:
    """'대구가톨릭대_휴학복학_안내.pdf' → 학교 이름·확장자를 뺀 낱말 토큰 {'휴학', '복학', '안내', ...}"""
    stem = filename.rsplit(".", 1)[0]
    parts = stem.split("_", 1)
    return set(tokenize((parts[1] if len(parts) == 2 else stem).replace("_", " ")))


class BM25Index:
    def __init__(self, k1: float = 1.5, b: float = 0.75) -> None:
        self.k1, self.b = k1, b
        self._lock = threading.Lock()
        self._chunks: list[IndexedChunk] = []
        self._tfs: list[Counter[str]] = []
        self._df: Counter[str] = Counter()
        self._avg_len = 0.0

    def rebuild(self, chunks: list[IndexedChunk]) -> None:
        tfs = [Counter(tokenize(c.text)) for c in chunks]
        df: Counter[str] = Counter()
        for tf in tfs:
            df.update(tf.keys())
        avg = sum(sum(tf.values()) for tf in tfs) / len(tfs) if tfs else 0.0
        with self._lock:
            self._chunks, self._tfs, self._df, self._avg_len = chunks, tfs, df, avg

    def document_pages(self, document_id: str, max_pages: int = 6) -> list[IndexedChunk]:
        """한 문서의 앞쪽 페이지들을 쪽 단위 글로 돌려준다 (내 자료 '요약해줘'처럼 검색어가 없는 질문용)."""
        with self._lock:
            chunks = [c for c in self._chunks if c.document_id == document_id]
        pages: dict[int, list[IndexedChunk]] = {}
        for c in chunks:
            pages.setdefault(c.page, []).append(c)
        out = []
        for page in sorted(pages)[:max_pages]:
            first = pages[page][0]
            out.append(IndexedChunk(first.chunk_id, document_id, first.filename, page,
                                    "\n".join(c.text for c in pages[page])))
        return out

    def page_text(self, document_id: str, page: int) -> str:
        """한 쪽에 속한 조각들을 원래 순서대로 이어 붙인 글 (AI에게 쪽 전체를 넘길 때 쓴다)."""
        with self._lock:
            parts = [c.text for c in self._chunks if c.document_id == document_id and c.page == page]
        return "\n".join(parts)

    def __len__(self) -> int:
        return len(self._chunks)

    def _idf(self, token: str, n: int) -> float:
        df = self._df.get(token, 0)
        return math.log(1 + (n - df + 0.5) / (df + 0.5))

    def search(self, query: str, allowed_document_ids: set[str], top_k: int = 3) -> list[SearchHit]:
        q_tokens = list(dict.fromkeys(tokenize(query, drop_stopwords=True)))
        if not q_tokens or not allowed_document_ids:
            return []
        with self._lock:
            chunks, tfs, avg_len = self._chunks, self._tfs, self._avg_len
            n = len(chunks)
            if n == 0:
                return []
            idf = {t: self._idf(t, n) for t in q_tokens}
        # 범위(coverage)는 2글자 단위 토큰으로 잰다. "개강일"처럼 어절이 문서와 조금 달라도
        # "개강"이 맞으면 관련 있다고 보기 위해서다. 어절 토큰은 점수(score)에만 쓴다.
        cov_tokens = [t for t in q_tokens if len(t) <= 2] or q_tokens
        total_idf = sum(idf[t] for t in cov_tokens) or 1.0

        hits: list[SearchHit] = []
        for chunk, tf in zip(chunks, tfs):
            if chunk.document_id not in allowed_document_ids:
                continue
            length = sum(tf.values()) or 1
            score = 0.0
            for token in q_tokens:
                freq = tf.get(token, 0)
                if not freq:
                    continue
                denom = freq + self.k1 * (1 - self.b + self.b * length / (avg_len or 1))
                score += idf[token] * freq * (self.k1 + 1) / denom
            matched_idf = sum(idf[t] for t in cov_tokens if t in tf)
            if score > 0:
                title = _title_tokens(chunk.filename)
                in_title = sum(idf[t] for t in cov_tokens if t in title)
                if in_title:
                    score *= 1 + FILENAME_BOOST * in_title / total_idf
                hits.append(SearchHit(chunk, score, matched_idf / total_idf))
        hits.sort(key=lambda h: h.score, reverse=True)
        return hits[:top_k]
