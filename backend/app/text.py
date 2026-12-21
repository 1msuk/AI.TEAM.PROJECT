"""한국어 검색용 텍스트 처리.

형태소 분석기 없이도 조사·어미 변화에 강하도록 '어절 + 글자 2-gram'을 함께 토큰으로 쓴다.
예: "수강신청은" -> ["수강신청은", "수강", "강신", "신청", "청은"]
"""

from __future__ import annotations

import re

_TOKEN_RE = re.compile(r"[0-9a-zA-Z가-힣]+")
# "2027. 3. 4." 같은 날짜의 마침표에서 끊기지 않도록, 한국어 종결어미 뒤의 마침표와 줄바꿈에서만 나눈다.
_SENTENCE_RE = re.compile(r"(?<=[다요죠음함임됨]\.)\s+|(?<=[!?])\s+|\n+")

# 질문에만 자주 나오고 문서 내용과 무관한 말. 검색 범위(coverage) 계산에서 뺀다.
QUESTION_STOPWORDS = {
    "언제", "언제야", "언제예요", "언제인가요", "어떻게", "어떻게해", "뭐야", "뭐예요", "무엇", "무엇인가요",
    "알려줘", "알려주세요", "있어", "있나요", "있어요", "해야", "해야돼", "해야해", "되나요", "돼", "돼요",
    "인가요", "이야", "야", "요", "좀", "나", "저", "제가", "내가", "거", "것", "수", "몇", "얼마", "어디",
    "할", "하나요", "하면", "하려면", "받으려면", "받을", "누가", "왜",
}


WRAP_MIN_CHARS = 30  # 이보다 긴 줄이 문장 끝 없이 끝나면 PDF 자동 줄바꿈으로 보고 다음 줄과 잇는다


def normalize(text: str) -> str:
    """PDF 줄바꿈·공백을 정리한다.

    본문은 PDF가 폭에 맞춰 줄을 바꾸므로 이어 붙이고, 제목·표의 행처럼 짧은 줄은 그대로 둔다.
    그래야 제목이 본문 문장에 섞이지 않고, 표의 각 행이 하나의 문장으로 검색된다.
    """
    text = text.replace(" ", " ")
    lines = [re.sub(r"[ \t]{2,}", " ", ln).strip() for ln in text.splitlines()]
    out: list[str] = []
    for line in lines:
        if not line:
            continue
        prev = out[-1] if out else ""
        if prev and len(prev) >= WRAP_MIN_CHARS and not re.search(r"[.!?:)]$", prev):
            out[-1] = f"{prev} {line}"
        else:
            out.append(line)
    return "\n".join(out)


def words(text: str) -> list[str]:
    return _TOKEN_RE.findall(text.lower())


# 흔한 조사·어미. 긴 것부터 확인해 한 번만 뗀다. ("휴학하려면" -> "휴학", "서류는" -> "서류")
_SUFFIXES = sorted(
    [
        "하려면", "하면은", "하려고", "하는데", "해야돼", "해야해", "해야", "하나요", "하면", "할때", "하는", "하고", "해서",
        "합니다", "입니다", "됩니다", "해요", "해",
        "으로", "에서", "까지", "부터", "에게", "이랑", "이야", "인가", "이에요", "예요",
        "려면", "은", "는", "이", "가", "을", "를", "에", "의", "도", "로", "와", "과", "만", "한", "야",
    ],
    key=len,
    reverse=True,
)
QUESTION_STOPWORDS |= {"때", "할때", "뭘", "뭐", "어떤", "무슨", "누구", "누구랑", "누구와", "어디서", "어디에서", "받아야", "들어야", "필요해", "되나", "알고"}
# 학교 자료 어디에나 나오거나 질문에서만 쓰는 말 ("우리학교 전과 관련된거 알려줘 언제부터 가능해?")
# 이런 말이 점수를 차지하면 핵심어(전과)가 있는 자료가 밀려난다.
QUESTION_STOPWORDS |= {
    "우리", "우리학교", "학교", "관련", "관련된", "관련된거", "관련해서", "관련한", "가능", "가능해", "가능한지",
    "가능한가요", "언제부터", "알려줄래", "설명해줘", "설명해", "궁금해", "궁금한데", "아니야",
    "내", "제", "올린", "올린거", "업로드한", "자료", "파일", "문서", "요약", "요약해줘", "정리해줘",
}


def strip_suffix(word: str, rounds: int = 2) -> str:
    """조사·어미를 최대 두 번 뗀다. ("언제까지야" -> "언제까지" -> "언제")"""
    if word.isascii():
        return word
    for _ in range(rounds):
        for suffix in _SUFFIXES:
            if word.endswith(suffix) and len(word) - len(suffix) >= 2:
                word = word[: -len(suffix)]
                break
        else:
            break
    return word


# 학교마다 같은 제도를 다르게 부르는 말. 문서와 질문 모두에서 왼쪽 표준어 토큰을 함께 만들어
# "군휴학"으로 물어도 "입영휴학", "군입대휴학"이라고 쓴 학교 자료를 찾게 한다.
# 표준어와 이름이 같은 말은 넣지 않는다(이미 같은 토큰이 나온다).
SYNONYMS: dict[str, tuple[str, ...]] = {
    "군휴학": ("입영휴학", "군입대휴학", "군입휴학", "입대휴학", "군입영"),
    "전역": ("제대",),
    "일반휴학": ("가사휴학",),
    "기말고사": ("기말시험", "정기시험", "학기말고사"),
    "중간고사": ("중간시험",),
    "성적장학": ("성적우수장학", "학업성적우수장학", "학기성적우수장학", "성적장학금"),
    "형제자매": ("한가정재학생", "천마가족"),
    "수강포기": ("수강취소", "수강철회"),
    "진로": ("취업", "취직", "일자리"),
    "통학버스": ("셔틀", "셔틀버스", "스쿨버스", "순환버스"),
    "기숙사": ("생활관", "긱사"),
    "해외연수": ("어학연수", "교환학생", "해외파견", "교환유학"),
    "분할납부": ("분납", "할부납부", "등록금할부"),
    "계절학기": ("계절수업", "여름학기", "겨울학기", "썸머스쿨", "윈터스쿨"),
    "증명서": ("증명발급", "서류발급"),
    "심리상담": ("상담센터", "고민상담", "심리검사"),
    "국가근로": ("근로장학", "교내근로", "교외근로"),
}
_VARIANT_TO_CANON = {v: canon for canon, variants in SYNONYMS.items() for v in variants}


# 질문 표현 → 학교 자료의 말. 낱말 하나가 아니라 '무엇을 하려는지'로 판단해야 하는 경우라 질문에만 적용한다.
# 예) "내 학점 어디서 봐"의 '학점'은 졸업학점이 아니라 성적 조회를 뜻한다 (장학금 자료만 찾던 문제, 2026-12-18 로그).
QUERY_EXPANSIONS: list[tuple[re.Pattern, str]] = [
    (re.compile(r"(학점|성적|점수).{0,8}(어디|조회|확인|보는|봐|볼\s*수|열람)"), "성적조회 성적 확인"),
    (re.compile(r"등록금.{0,8}(언제|기간|납부|내야|내는|마감)"), "등록금 납부 기간 등록 기간"),
    (re.compile(r"졸업.{0,8}(학점|몇)"), "졸업학점"),
    (re.compile(r"휴학.{0,8}(몇\s*번|몇\s*학기|최대|얼마나|몇\s*년)"), "휴학 기간 통산"),
]


def expand_query(question: str) -> str:
    """검색어에 학교 자료가 쓰는 말을 덧붙인다. 해당 없으면 그대로."""
    extras = [terms for pattern, terms in QUERY_EXPANSIONS if pattern.search(question)]
    return " ".join([question, *extras]) if extras else question


def _canonical_extras(word: str) -> list[str]:
    """어절에 다른 이름(동의어)이 들어 있으면 표준어 토큰과 그 2-gram을 돌려준다."""
    extras: list[str] = []
    for variant, canon in _VARIANT_TO_CANON.items():
        if variant in word and canon not in word:
            extras.append(canon)
            extras.extend(canon[i : i + 2] for i in range(len(canon) - 1))
    return extras


def tokenize(text: str, drop_stopwords: bool = False) -> list[str]:
    """어절(조사·어미 제거)과 글자 2-gram을 함께 만든다. 문서와 질문에 같은 규칙을 쓴다."""
    tokens: list[str] = []
    for raw in words(text):
        if drop_stopwords and raw in QUESTION_STOPWORDS:
            continue
        word = strip_suffix(raw)
        # 질문의 한 글자 말("해", "돼", "시")은 대부분 의미 없는 말이라 검색에서 뺀다.
        if drop_stopwords and (word in QUESTION_STOPWORDS or (len(word) < 2 and not word.isdigit())):
            continue
        tokens.append(word)
        if len(word) >= 3 and not word.isdigit():
            tokens.extend(word[i : i + 2] for i in range(len(word) - 1))
        # '과'·'와'는 조사이기도 하고 명사의 끝 글자이기도 하다 (전과, 결과, 효과).
        # "일반전과(는)"에서 '과'를 조사로 떼면 "일반전"이 되어 "전과"로 검색이 안 되므로, 떼어 낸 자리의
        # 두 글자("전"+"과")를 함께 넣는다. 모든 어절에 끝 2글자를 넣으면 "휴학하려면"의 "려면" 같은
        # 잡음이 섞여 검색 정확도가 떨어진다 (2026-12-21 평가 76% → 71%로 확인).
        suffix = raw[len(word):] if raw.startswith(word) else ""
        if word and suffix[:1] in ("과", "와") and not word.isdigit():
            tokens.append(word[-1] + suffix[0])
        tokens.extend(_canonical_extras(word))
    return tokens


def split_sentences(text: str) -> list[str]:
    parts = [p.strip() for p in _SENTENCE_RE.split(text) if p and p.strip()]
    return [p for p in parts if len(p) >= 2]


def numbers_in(text: str) -> set[str]:
    """날짜·학점처럼 틀리면 안 되는 숫자를 비교하기 위해 추출한다."""
    return set(re.findall(r"\d+(?:\.\d+)?", text))


_HANGUL_RE = re.compile(r"[가-힣ㄱ-ㅎㅏ-ㅣ]")
_LATIN_RE = re.compile(r"[A-Za-z]")


def is_english(text: str) -> bool:
    """영어 질문인지 판단한다. 한글이 한 글자도 없고 영문자가 3자 이상이면 영어로 본다.

    "휴학 deadline 언제야"처럼 섞인 질문은 한국어로 본다 (답도 한국어가 자연스럽다).
    """
    text = text or ""
    return not _HANGUL_RE.search(text) and len(_LATIN_RE.findall(text)) >= 3
