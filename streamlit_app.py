"""Streamlit 화면 (Streamlit Community Cloud 배포용 메인 파일).

실행:  streamlit run streamlit_app.py

FastAPI 서버(backend/app/main.py)와 같은 QAService를 직접 호출한다.
검색·답변·저장 로직은 backend/app에만 두고, 이 파일은 화면만 맡는다.
비밀 값은 코드에 쓰지 않고 Streamlit Secrets(환경변수)로만 받는다.

디자인: frontend/index.html 리디자인 버전과 같은 톤. 남색(#1e40af) 강조 하나, Pretendard 글꼴,
둥근 카드와 옅은 그림자, 그라데이션 히어로. 색은 아래 CSS 맨 위 --primary 만 바꾸면 된다.

보안: 문서·질문·AI 답변처럼 밖에서 들어온 글은 html.escape()를 거친 뒤에만 HTML로 그린다.
"""

from __future__ import annotations

import html
import logging
import sys
import uuid
from pathlib import Path

import streamlit as st

BACKEND_DIR = str(Path(__file__).resolve().parent / "backend")
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from app.config import load_settings  # noqa: E402
from app.llm import build_generator  # noqa: E402
from app.retriever import BM25Index  # noqa: E402
from app.service import NotFoundError, QAService, UserInputError  # noqa: E402
from app.store import open_store  # noqa: E402

log = logging.getLogger("app.streamlit")

SCOPE_LABELS = {"all": "전체", "school": "학교 자료", "mine": "내 자료"}
ALL_SCHOOLS = "__all__"
DEFAULT_SCHOOL = "대구가톨릭대"
SCHOOL_NAMES = {  # 파일명 앞부분 -> 화면에 보일 정식 이름
    "대구가톨릭대": "대구가톨릭대학교",
    "계명대": "계명대학교",
    "대구대": "대구대학교",
    "경북대": "경북대학교",
    "영남대": "영남대학교",
    "금오공대": "금오공과대학교",
}
DATA_CHECKED = "2026-12-16"  # data/schools/src 원문을 공식 홈페이지와 대조한 날짜
# 학교마다 실제 자료로 답이 나오는 질문만 넣는다 (자료가 많은 대구가톨릭대는 규정 위주).
TAG_COLORS = {"학적": "orange", "수강": "blue", "일정": "violet", "장학": "green", "성적": "red"}
FAQ_BY_SCHOOL: dict[str, list[tuple[str, str]]] = {
    "대구가톨릭대": [
        ("학적", "휴학은 최대 몇 학기까지 할 수 있어?"),
        ("수강", "한 학기 최대 몇 학점 신청 가능해?"),
        ("성적", "학사경고 기준이 뭐야?"),
        ("장학", "학과 장학금 받으려면 몇 점 이상이야?"),
        ("일정", "기말고사 언제야?"),
    ],
    "계명대": [("학적", "휴학 신청 기간 언제야?"), ("학적", "1차 복학 신청 언제야?"),
              ("학적", "자퇴하면 등록금 얼마 돌려받아?"), ("장학", "계명행복우수장학A 기준이 뭐야?"),
              ("일정", "2학기 기말고사 언제야?")],
    "대구대": [("학적", "휴학은 최대 몇 학기까지 할 수 있어?"), ("학적", "제대하고 언제까지 복학해야 돼?"),
              ("장학", "성적우수장학금 기준이 뭐야?"), ("장학", "형제자매 장학금 있어?"),
              ("일정", "2학기 기말고사 언제야?")],
    "경북대": [("학적", "휴학은 최대 몇 학기까지 할 수 있어?"), ("학적", "신입생도 첫 학기에 휴학할 수 있어?"),
              ("장학", "성적우수장학금 기준이 뭐야?"), ("장학", "비전장학금 대상이 누구야?"),
              ("일정", "2학기 기말고사 언제야?")],
    "영남대": [("학적", "휴학은 최대 몇 학기까지 할 수 있어?"), ("학적", "군휴학은 언제 신청해?"),
              ("장학", "성적우수장학금 기준이 뭐야?"), ("장학", "천마가족장학금은 얼마야?"),
              ("일정", "2학기 기말고사 언제야?")],
    "금오공대": [("학적", "휴학 신청 어떻게 해?"), ("성적", "성적 열람 기간 언제야?"),
                ("장학", "성적우수장학금 기준이 뭐야?"), ("장학", "지방 국립대 전액 장학금 받을 수 있어?"),
                ("수강", "2027학년도 1학기 수강신청 언제야?")],
}
FAQ_DEFAULT = [("수강", "2학기 수강신청 언제야?"), ("일정", "2학기 기말고사 언제야?"), ("수강", "1학기 수강신청 언제야?")]

CSS = """
<link rel="stylesheet" href="https://cdn.jsdelivr.net/gh/orioncactus/pretendard@v1.3.9/dist/web/static/pretendard.min.css">
<style>
/* 1. 디자인 토큰: 테마 색은 --primary 만 바꾸면 전체가 바뀐다 */
:root {
  --bg: #f7f8fb; --card: #ffffff; --text: #0f172a; --muted: #64748b; --line: #e7eaf0;
  --primary: #1e40af; --primary-dark: #172f80; --primary-weak: #eef2ff; --primary-line: #c7d2fe;
  --accent-weak: #fff7e6; --ok: #15803d; --warn: #b45309; --bad: #b91c1c;
  --radius: 16px; --radius-lg: 24px; --shadow: 0 1px 2px rgba(15,23,42,.04), 0 4px 16px rgba(15,23,42,.05);
  --font: "Pretendard", system-ui, -apple-system, "Noto Sans KR", sans-serif;
}
html, body, .stApp, .stMarkdown, button, input, textarea, [class*="st-"] { font-family: var(--font) !important; }
.stApp { background: var(--bg); color: var(--text); -webkit-font-smoothing: antialiased; }
#MainMenu, footer, [data-testid="stDecoration"] { visibility: hidden; }
.block-container { max-width: 1080px; padding-top: 1.2rem; padding-bottom: 4rem; }
/* 2. 헤더 */
.topbar { display:flex; align-items:center; justify-content:space-between; gap:16px; padding: 8px 0 14px; border-bottom:1px solid var(--line); margin-bottom: 22px; }
.brand { display:flex; align-items:center; gap:10px; }
.logo { width:38px; height:38px; border-radius:11px; background: var(--primary); color:#fff; display:grid; place-items:center; }
.brand strong { display:block; font-size:16px; font-weight:800; letter-spacing:-.02em; }
.brand small { display:block; font-size:12px; color: var(--muted); }
.top-badge { font-size:12px; font-weight:700; color: var(--primary); background: var(--primary-weak); border:1px solid #dbe3ff; padding:6px 12px; border-radius:999px; }
/* 3. 히어로 */
.hero { border-radius: var(--radius-lg); padding: 38px 34px 30px; margin-bottom: 18px; border:1px solid var(--line);
  background: radial-gradient(120% 140% at 100% 0%, #dbe4ff 0%, transparent 55%), linear-gradient(180deg, #ffffff, #f3f6ff); }
.eyebrow { display:inline-flex; align-items:center; gap:6px; font-size:12px; font-weight:700; color: var(--primary); background:#fff; border:1px solid #dbe3ff; padding:5px 11px; border-radius:999px; }
.stMarkdown h1.hero-title, h1.hero-title { margin: 16px 0 10px !important; padding:0 !important; font-size: clamp(28px, 5vw, 44px) !important; line-height:1.22 !important; font-weight:800 !important; letter-spacing:-.035em !important; color: var(--text); }
.hero-title em { font-style:normal; color: var(--primary); }
.hero p.desc { margin:0; max-width: 600px; color: var(--muted); font-size:15px; line-height:1.7; }
.hero-stats { display:flex; gap:10px; flex-wrap:wrap; margin-top: 22px; }
.hstat { background:#fff; border:1px solid var(--line); border-radius: 14px; padding: 10px 16px; min-width: 120px; box-shadow: var(--shadow); }
.hstat b { display:block; font-size: 22px; font-weight:800; letter-spacing:-.02em; color: var(--text); }
.hstat span { font-size:12px; color: var(--muted); }
/* 4. 기능 카드 */
.features { display:grid; grid-template-columns: repeat(3, 1fr); gap: 12px; margin: 0 0 26px; }
.feature { background: var(--card); border:1px solid var(--line); border-radius: var(--radius); padding: 18px; box-shadow: var(--shadow); }
.feature .ic { width:34px; height:34px; border-radius:10px; background: var(--primary-weak); color: var(--primary); display:grid; place-items:center; margin-bottom: 10px; }
.feature h3 { margin: 0 0 4px; font-size: 16px; font-weight: 800; letter-spacing:-.02em; }
.feature p { margin: 0 0 10px; font-size: 13px; color: var(--muted); line-height: 1.6; }
.state { display:inline-block; font-size:11px; font-weight:700; padding:3px 8px; border-radius:6px; }
.state.ok { color: var(--ok); background:#e9f8ee; } .state.soon { color: var(--warn); background: var(--accent-weak); }
/* 5. 탭 (Streamlit 1.4x 이후 구조와 이전 구조 모두) */
[role="tablist"], .stTabs [data-baseweb="tab-list"] { background:#eef1f6; padding:4px; border-radius: 14px; gap: 2px; border-bottom: 0 !important; width: max-content; max-width:100%; }
[data-testid="stTab"], .stTabs [data-baseweb="tab"] { padding: 8px 18px !important; border-radius: 10px; margin:0 !important; color: var(--muted); }
[data-testid="stTab"] p, .stTabs [data-baseweb="tab"] p { font-size: 14px !important; font-weight: 700 !important; }
[data-testid="stTab"][aria-selected="true"], .stTabs [aria-selected="true"] { background:#fff !important; color: var(--primary) !important; box-shadow: 0 1px 3px rgba(15,23,42,.1); }
.react-aria-SelectionIndicator, .stTabs [data-baseweb="tab-highlight"], .stTabs [data-baseweb="tab-border"] { display:none !important; }
[role="tabpanel"], .stTabs [data-baseweb="tab-panel"] { padding-top: 22px; }
/* 6. 카드 제목 */
.card-title { display:flex; align-items:center; justify-content:space-between; gap:8px; margin: 0 0 10px; font-size: 15px; font-weight: 700; color: var(--text); }
.card-title small { font-size: 12px; font-weight: 500; color: var(--muted); }
/* 7. 입력 상자 (Streamlit 1.68 구조 + 이전 구조) */
[data-testid="stForm"] { background: var(--card); border:1px solid var(--line) !important; border-radius: var(--radius) !important; padding: 16px 18px 8px !important; box-shadow: var(--shadow); }
[data-testid="stTextInputRootElement"], [data-testid="stTextAreaRootElement"], .stTextInput [data-baseweb="input"] { border-radius: 12px !important; border: 1px solid var(--line) !important; background: #fbfcfe !important; transition: border-color .15s, box-shadow .15s; overflow:hidden; }
[data-testid="stTextInputRootElement"]:focus-within, [data-testid="stTextAreaRootElement"]:focus-within, .stTextInput [data-baseweb="input"]:focus-within { border-color: var(--primary) !important; box-shadow: 0 0 0 4px var(--primary-weak) !important; background:#fff !important; }
.stTextInput input, .stTextArea textarea { border:0 !important; background: transparent !important; font-size: 15px !important; padding: 14px !important; }
[data-testid="InputInstructions"] { display:none; }
.stSelectbox .react-aria-ComboBox > div, .stSelectbox [data-baseweb="select"] > div { border-radius: 12px !important; border:1px solid var(--line) !important; background:#fff !important; min-height: 46px; font-weight: 700; box-shadow: var(--shadow); }
.stSelectbox .react-aria-ComboBox > div:focus-within { border-color: var(--primary) !important; box-shadow: 0 0 0 4px var(--primary-weak) !important; }
/* 자료 범위: 세그먼트 버튼 */
.stRadio [role="radiogroup"] { background:#f1f5f9; padding:4px; border-radius:12px; gap:2px; width:max-content; max-width:100%; flex-wrap:wrap; }
.stRadio [role="radiogroup"] label { border-radius: 9px; padding: 6px 12px; margin:0 !important; }
.stRadio [role="radiogroup"] label:has(input:checked) { background:#fff; box-shadow: 0 1px 3px rgba(15,23,42,.1); }
.stRadio [role="radiogroup"] label:has(input:checked) p { color: var(--primary); }
.stRadio [role="radiogroup"] label p { font-size: 13px; font-weight: 600; color: var(--muted); }
/* 버튼 */
.stButton button, .stFormSubmitButton button, .stDownloadButton button { border-radius: 12px; font-weight: 700; border: 1px solid var(--line); background:#fff; color: var(--text); min-height: 42px; transition: background .15s, transform .05s; }
.stButton button:hover, .stFormSubmitButton button:hover { background:#f8fafc; border-color: var(--primary-line); color: var(--primary); }
.stFormSubmitButton button[kind="primaryFormSubmit"], .stButton button[kind="primary"] { background: var(--primary); color:#fff; border-color: var(--primary); min-height: 46px; }
.stFormSubmitButton button[kind="primaryFormSubmit"]:hover, .stButton button[kind="primary"]:hover { background: var(--primary-dark); color:#fff; }
.stButton button:active, .stFormSubmitButton button:active { transform: translateY(1px); }
/* 8. 많이 묻는 질문 (태그 + 질문 + 화살표 목록) */
.st-key-faq { background: var(--card); border:1px solid var(--line); border-radius: var(--radius); padding: 16px 14px 8px; box-shadow: var(--shadow); gap: 0 !important; }
[class*="st-key-faq_"], [class*="st-key-faq_"] .stButton, [class*="st-key-faq_"] .stButton > div, [class*="st-key-faq_"] .stTooltipHoverTarget, [class*="st-key-faq_"] .stButton button { width: 100% !important; }
[class*="st-key-faq_"] .stButton button { justify-content:flex-start !important; text-align:left; border:0; border-top: 1px solid var(--line); border-radius: 0; background: transparent; padding: 11px 2px; min-height: 0; font-weight: 500; box-shadow:none; }
.st-key-faq_1 .stButton button { border-top: 0; }
[class*="st-key-faq_"] .stButton button:hover { background: transparent; color: var(--primary); }
[class*="st-key-faq_"] .stButton button > div { justify-content:flex-start !important; width:100%; }
[class*="st-key-faq_"] .stButton button p { font-size: 14px; text-align:left; }
[class*="st-key-faq_"] .stButton button [data-testid="stMarkdownContainer"], [class*="st-key-faq_"] .stButton button p { width: 100%; }
[class*="st-key-faq_"] .stButton button p::after { content: "›"; float:right; color:#cbd5e1; font-size: 18px; line-height: 1; }
[class*="st-key-faq_"] .stButton button:hover p::after { color: var(--primary); }
/* TIP 상자 */
.tip { background: var(--accent-weak); border:1px solid #fde3b0; border-radius: var(--radius); padding: 16px 18px; margin-top: 14px; }
.tip b { font-size: 12px; color: var(--warn); letter-spacing:.04em; }
.tip h4 { margin: 6px 0 4px; font-size: 15px; font-weight: 700; }
.tip p { margin:0; font-size: 13px; color: #78530f; line-height: 1.6; }
.stMarkdown p.disclaimer, .disclaimer { font-size: 12px !important; color: var(--muted); line-height: 1.6; margin: 12px 4px 0; }
/* 9. 질문 말풍선 / 답변 / 근거 */
.empty { text-align:center; color: var(--muted); font-size: 14px; padding: 34px 16px; border: 1.5px dashed var(--line); border-radius: var(--radius); background:#fff; margin-top: 14px; }
.msg-q { text-align:right; margin: 18px 0 8px; }
.msg-q span { display:inline-block; background: var(--primary); color:#fff; padding: 10px 14px; border-radius: 16px 16px 4px 16px; max-width: 85%; text-align:left; line-height:1.5; font-size: 14px; }
.answer-card { background: var(--card); border:1px solid var(--line); border-radius: var(--radius); padding: 18px; box-shadow: var(--shadow); }
.answer { line-height: 1.75; font-size: 15px; white-space: pre-wrap; }
.answer.miss { color: var(--warn); background: var(--accent-weak); border-radius: 10px; padding: 10px 12px; }
.general-badge { display:inline-block; font-size:11px; font-weight:600; color:#64748b; background:#f1f5f9; border:1px solid var(--line); border-radius:999px; padding:2px 9px; margin-bottom:8px; }
.source { border:1px solid var(--line); border-left: 3px solid var(--primary); background:#fafbff; border-radius: 10px; padding: 10px 12px; margin-top: 10px; font-size: 13px; }
.source b { display:block; margin-bottom: 3px; color: var(--primary); }
.source small { color: var(--muted); line-height: 1.5; }
.meta { font-size: 11px; color: var(--muted); margin-top: 10px; }
.school-note { font-size: 12.5px; color: var(--muted); line-height: 1.6; }
.school-note b { color: var(--text); }
/* 10. 내 자료 */
.doc { display:flex; align-items:center; gap:10px; padding: 10px 0; border-bottom: 1px solid var(--line); font-size: 14px; }
.doc-icon { width:34px; height:34px; border-radius:9px; background:#fef2f2; color:#dc2626; display:grid; place-items:center; font-size:10px; font-weight:800; flex-shrink:0; }
.doc .fname { font-weight: 600; display:block; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
.badge { font-size: 11px; padding: 2px 7px; border-radius: 6px; background:#f1f5f9; color: var(--muted); margin-right: 4px; }
.badge.school { background: var(--primary-weak); color: var(--primary); }
[data-testid="stFileUploaderDropzone"] { border: 1.5px dashed var(--primary-line) !important; background:#fafbff !important; border-radius: 14px !important; }
[data-testid="stProgress"] > div > div > div > div { background: var(--primary) !important; }
/* 11. 대시보드 */
[data-testid="stMetric"] { background:#fff; border:1px solid var(--line); border-radius: var(--radius); box-shadow: var(--shadow); padding: 16px; }
[data-testid="stMetricValue"] { font-size: 28px !important; font-weight: 800 !important; letter-spacing:-.02em; }
[data-testid="stMetricLabel"] p { font-size: 12px !important; font-weight: 600 !important; color: var(--muted) !important; }
/* 12. 푸터 */
.foot { margin-top: 56px; border-top:1px solid var(--line); padding-top: 18px; display:flex; justify-content:space-between; gap: 20px; flex-wrap: wrap; }
.foot strong { font-size: 14px; }
.foot p { margin: 6px 0 0; font-size: 12px; color: var(--muted); max-width: 520px; line-height: 1.6; }
@media (max-width: 760px) {
  .features { grid-template-columns: 1fr; }
  .hero { padding: 26px 20px; border-radius: 20px; }
  .top-badge { display:none; }
}
</style>
"""


def esc(text: object) -> str:
    """밖에서 들어온 글을 HTML로 그리기 전에 반드시 거친다 (스크립트 삽입 방지).

    st.markdown은 HTML 안의 글자도 마크다운으로 읽어 '_복학_'을 기울임으로 바꾸고 밑줄을 지운다
    (파일명 '계명대_복학_자퇴_안내.pdf'가 '계명대복학자퇴안내.pdf'로 보이던 문제). 그래서 _ * 도 문자 코드로 바꾼다.
    """
    return html.escape(str(text), quote=True).replace("_", "&#95;").replace("*", "&#42;")


@st.cache_resource(show_spinner="자료를 준비하는 중입니다...")
def get_service() -> QAService:
    """서버 전체에서 한 번만 만든다. Streamlit은 클릭마다 파일을 다시 실행하기 때문이다."""
    settings = load_settings()
    # DB_BACKEND=supabase 이면 Supabase(PostgreSQL), 기본은 로컬 SQLite
    service = QAService(settings, open_store(settings), BM25Index(), build_generator(settings))
    if settings.school_data_dir and settings.school_data_dir.is_dir():
        service.ingest_school_dir(settings.school_data_dir)
    else:
        service.reindex()
    return service


def current_user() -> str:
    """접속 세션마다 임의 ID를 발급해 자료를 구분한다. 로그인(인증)은 아니다."""
    return st.session_state.setdefault("user_id", str(uuid.uuid4()))


# ---------------------------------------------------------------- 상단 · 소개
ICON_BOOK = ('<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" '
             'stroke-linecap="round" stroke-linejoin="round"><path d="M4 19.5V5a2 2 0 0 1 2-2h12v16H6a2 2 0 0 0-2 2.5Z"/>'
             '<path d="M9 8h5M9 12h4"/></svg>')
ICON_CHECK = ('<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" '
              'stroke-linecap="round" stroke-linejoin="round"><path d="M20 6 9 17l-5-5"/></svg>')
ICON_CHAT = ('<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" '
             'stroke-linecap="round" stroke-linejoin="round"><path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/></svg>')
ICON_FILE = ('<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" '
             'stroke-linecap="round" stroke-linejoin="round"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/>'
             '<path d="M14 2v6h6"/></svg>')
ICON_LIST = ('<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" '
             'stroke-linecap="round" stroke-linejoin="round"><path d="M9 11l3 3L22 4"/><path d="M21 12v7a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h11"/></svg>')


# ---------------------------------------------------------------- 상단 · 소개
def render_intro(service: QAService, user: str) -> None:
    stats = service.store.stats()
    school_docs = [d for d in service.store.list_documents(user) if d.scope == "school"]
    n_schools = len(service.schools()) or 1
    found = stats["found_rate"]
    st.markdown(
        '<div class="topbar"><div class="brand">'
        f'<span class="logo">{ICON_BOOK}</span>'
        '<span><strong>근거형 학사 도우미</strong><small>학교 자료 · 내 PDF 기반 질의응답</small></span></div>'
        f'<span class="top-badge">대구·경북 {n_schools}개 대학 자료</span></div>'
        '<div class="hero">'
        f'<span class="eyebrow">{ICON_CHECK} 근거 파일과 쪽 번호까지 함께 보여 드려요</span>'
        '<h1 class="hero-title">헷갈리는 학사 정보,<br><em>자료에서 바로</em> 찾기.</h1>'
        '<p class="desc">휴학, 수강신청, 장학금처럼 자주 묻는 내용을 학교 공식 자료와 내가 올린 PDF 안에서만 찾아 답합니다. '
        '자료에 없으면 지어내지 않고 "찾지 못함"으로 안내합니다.</p>'
        '<div class="hero-stats">'
        f'<div class="hstat"><b>{len(school_docs)}</b><span>학교 자료</span></div>'
        f'<div class="hstat"><b>{stats["questions"]}</b><span>누적 질문</span></div>'
        f'<div class="hstat"><b>{"-" if found is None else f"{found:.0%}"}</b><span>답변 성공률</span></div>'
        '</div></div>'
        '<div class="features">'
        f'<div class="feature"><div class="ic">{ICON_CHAT}</div><h3>학사 Q&amp;A</h3>'
        '<p>학교를 고르면 그 학교의 휴학·수강·장학·일정 자료에서만 답합니다.</p><span class="state ok">운영 중</span></div>'
        f'<div class="feature"><div class="ic">{ICON_FILE}</div><h3>내 PDF 질문</h3>'
        '<p>강의계획서·공지 PDF를 올리고 그 파일 안에서만 질문합니다. 내 자료는 나만 봅니다.</p><span class="state ok">운영 중</span></div>'
        f'<div class="feature"><div class="ic">{ICON_LIST}</div><h3>성적표 대조</h3>'
        '<p>성적표와 졸업요건을 비교해 부족한 학점을 계산합니다. 계산은 코드, 설명은 AI.</p><span class="state soon">준비 중</span></div>'
        '</div>',
        unsafe_allow_html=True,
    )


# ---------------------------------------------------------------- 질문하기
def school_label(key: str) -> str:
    return "전체 학교" if key == ALL_SCHOOLS else SCHOOL_NAMES.get(key, key)


def pick_school(service: QAService, user: str) -> str | None:
    """학교 선택 상자. 학교 이름이 붙은 자료가 없으면(가상 자료) 상자를 숨기고 None을 돌려준다."""
    schools = service.schools()
    if not schools:
        return None
    order = list(SCHOOL_NAMES)
    ordered = sorted(schools, key=lambda k: (k != DEFAULT_SCHOOL, order.index(k) if k in order else 99))
    # 질문에서 학교를 알아들었으면("난 대가대야") 선택 상자를 그 학교로 바꾼다. 위젯을 그리기 전에만 바꿀 수 있다.
    switched = st.session_state.pop("school_switch", None)
    if switched in schools:
        st.session_state["school"] = switched
        st.session_state["school_prev"] = switched  # 방금 받은 답변은 지우지 않는다
    col, note_col = st.columns([1, 1.7], gap="large", vertical_alignment="center")
    with col:
        choice = st.selectbox("학교", ordered + [ALL_SCHOOLS], format_func=school_label, key="school",
                              label_visibility="collapsed")
    docs = [d for d in service.store.list_documents(user) if d.scope == "school"]
    if choice != ALL_SCHOOLS:
        docs = [d for d in docs if d.filename.startswith(f"{choice}_")]
    with note_col:
        st.markdown(
            f'<div class="school-note"><b>{esc(school_label(choice))}</b> 자료 {len(docs)}종을 기준으로 답합니다. '
            f'각 대학 공식 홈페이지에서 {DATA_CHECKED}에 확인한 내용입니다.</div>',
            unsafe_allow_html=True,
        )
    if st.session_state.get("school_prev") not in (None, choice):
        st.session_state.pop("result", None)  # 학교를 바꾸면 이전 학교 답변은 지운다
        st.session_state["history"] = []      # 앞 대화 맥락도 버린다
    st.session_state["school_prev"] = choice
    return None if choice == ALL_SCHOOLS else choice


def _client_ip() -> str | None:
    """하루 질문 제한용 접속 IP (Streamlit 1.45 이상에서만 제공. 없으면 사용자·전체 한도만 적용)."""
    try:
        return getattr(st.context, "ip_address", None)
    except Exception:
        return None


def run_ask(service: QAService, user: str, question: str, scope: str, school: str | None = None) -> None:
    st.session_state.pop("result", None)
    try:
        with st.spinner("자료에서 근거를 찾는 중입니다..."):
            history = st.session_state.setdefault("history", [])
            result = service.ask(user, question, scope, school, limit=True, client_ip=_client_ip(),
                                 history=history[-6:])
            st.session_state["result"] = result
            st.session_state["asked"] = question.strip()
            # 이어지는 질문("27년도거는?")을 이해하도록 최근 6개 대화를 기억한다. 상담·표현 안내는 빼고.
            if result.get("mode") not in ("crisis", "moderated", "error"):
                history.append({"q": question.strip(), "a": (result.get("answer") or "")[:800]})
                del history[:-6]
        if result.get("school") and result["school"] != school:
            st.session_state["school_switch"] = result["school"]
            st.rerun()  # 선택 상자에 바뀐 학교를 보여 주기 위해 다시 그린다
    except UserInputError as exc:
        st.warning(str(exc))


def render_ask(service: QAService, user: str) -> None:
    school = pick_school(service, user)
    main_col, side_col = st.columns([1.75, 1], gap="large")

    with side_col:
        st.markdown('<div class="card-title">많이 묻는 질문 <small>누르면 바로 질문</small></div>',
                    unsafe_allow_html=True)
        with st.container(key="faq"):  # .st-key-faq 로 이 목록만 카드 스타일 적용
            for i, (tag, question) in enumerate(FAQ_BY_SCHOOL.get(school or "", FAQ_DEFAULT), start=1):
                color = TAG_COLORS.get(tag, "blue")
                if st.button(f":{color}-background[{tag}]　{question}", key=f"faq_{i}"):
                    st.session_state["pending"] = question
        st.markdown(
            '<div class="tip"><b>TIP</b><h4>학교와 범위를 먼저 골라 보세요</h4>'
            '<p>위에서 학교를 고르면 그 학교 자료만 찾습니다. 강의계획서 같은 PDF를 올린 뒤 범위를 '
            '"내 자료"로 바꾸면 그 파일 안에서만 답해요.</p></div>'
            '<p class="disclaimer">등록금 납부, 신청 마감처럼 중요한 일정은 학교 공지에서 한 번 더 확인하세요.</p>',
            unsafe_allow_html=True,
        )

    with main_col:
        st.markdown('<div class="card-title">무엇이 궁금한가요? <small>Enter로 전송</small></div>',
                    unsafe_allow_html=True)
        with st.form("ask_form"):
            scope = st.radio("자료 범위", list(SCOPE_LABELS), format_func=SCOPE_LABELS.get,
                             horizontal=True, label_visibility="collapsed")
            input_col, button_col = st.columns([4, 1], vertical_alignment="center")
            with input_col:
                question = st.text_input("질문", max_chars=service.settings.max_question_chars,
                                         placeholder="예) 휴학은 최대 몇 학기까지 할 수 있어?",
                                         label_visibility="collapsed")
            with button_col:
                submitted = st.form_submit_button("질문", type="primary", width="stretch")

        pending = st.session_state.pop("pending", None)
        if submitted:
            run_ask(service, user, question, scope, school)
        elif pending:
            run_ask(service, user, pending, "all", school)

        result = st.session_state.get("result")
        if not result:
            st.markdown('<div class="empty">아직 질문이 없어요. 오른쪽(모바일은 아래) 많이 묻는 질문을 눌러 시작해 보세요.<br>'
                        '답과 함께 근거 파일·쪽 번호가 여기에 나옵니다.</div>', unsafe_allow_html=True)
            return
        render_result(service, user, result)


def render_result(service: QAService, user: str, result: dict) -> None:
    asked = st.session_state.get("asked", "")
    # mode: grounded(자료 근거) / general(일반 대화, 프롬프트 v2) / not_found / error
    general = result.get("mode") == "general"
    css_class = "answer" if result["found"] or general else "answer miss"
    badge = ('<span class="general-badge" title="학교 학사 자료를 찾아서 한 답변이 아닙니다.">'
             '💬 일반 답변 · 학교 자료 근거 없음</span>') if general else ""
    sources = "".join(
        (f'<div class="source"><b>🔗 {esc(s["file"])}</b><small>{esc(s["excerpt"])}</small></div>' if s.get("url") else
         f'<div class="source"><b>{esc(s["file"])} · {esc(s["page"])}쪽</b><small>{esc(s["excerpt"])}</small></div>')
        for s in result["sources"]
    )
    st.markdown(
        f'<div class="msg-q"><span>{esc(asked)}</span></div>'
        f'<div class="answer-card">{badge}<div class="{css_class}">{esc(result["answer"])}</div>{sources}'
        f'<div class="meta">{result["latency_ms"] / 1000:.2f}초 · 프롬프트 {esc(result["prompt_version"])}'
        f' · 기록 #{result["log_id"]}</div></div>',
        unsafe_allow_html=True,
    )
    render_feedback(service, user, result["log_id"])


def render_feedback(service: QAService, user: str, log_id: int) -> None:
    with st.form(f"feedback_{log_id}"):
        rate_col, comment_col, send_col = st.columns([1.9, 2, 0.9], vertical_alignment="center")
        with rate_col:
            rating = st.radio("평가", [1, -1], horizontal=True, label_visibility="collapsed",
                              format_func=lambda v: "도움이 됨" if v == 1 else "아쉬움")
        with comment_col:
            comment = st.text_input("이유", max_chars=500, placeholder="이유 (선택)",
                                    label_visibility="collapsed")
        with send_col:
            sent = st.form_submit_button("보내기", width="stretch")
        if sent:
            try:
                service.feedback(user, log_id, rating, comment)
                st.success("의견을 저장했습니다.")
            except (UserInputError, NotFoundError) as exc:
                st.warning(str(exc))


# ---------------------------------------------------------------- 내 자료
def render_documents(service: QAService, user: str) -> None:
    limits = service.settings
    docs = service.store.list_documents(user)
    mine = [d for d in docs if d.scope == "user"]

    up_col, list_col = st.columns([1, 1.4], gap="large")
    with up_col:
        st.markdown('<div class="card-title">PDF 올리기 <small>텍스트가 있는 PDF</small></div>', unsafe_allow_html=True)
        st.progress(len(mine) / limits.max_files_per_user,
                    text=f"내 자료 {len(mine)} / {limits.max_files_per_user}개")
        with st.form("upload_form", clear_on_submit=True):
            uploaded = st.file_uploader("PDF 파일", type=["pdf"], label_visibility="collapsed")
            if st.form_submit_button("올리기 →", type="primary"):
                if uploaded is None:
                    st.warning("파일을 먼저 선택해 주세요.")
                else:
                    try:
                        doc = service.upload(user, uploaded.name, uploaded.getvalue())
                        st.success(f"올렸습니다: {doc.filename} ({doc.pages}쪽)")
                        st.rerun()
                    except UserInputError as exc:
                        st.warning(str(exc))
        st.caption(f"텍스트 PDF만 · {limits.max_upload_mb}MB · {limits.max_pages}쪽 이하. "
                   "새로고침하면 새 사용자로 바뀌어 올린 자료가 보이지 않습니다. 개인정보가 든 파일은 올리지 마세요.")

    with list_col:
        st.markdown(f'<div class="card-title">자료 목록 <small>{len(docs)}개</small></div>', unsafe_allow_html=True)
        for doc in docs:
            name_col, action_col = st.columns([5, 1])
            badge = ('<span class="badge school">학교 자료</span>' if doc.scope == "school"
                     else '<span class="badge">내 자료</span>')
            name_col.markdown(f'<div class="doc"><span class="doc-icon">PDF</span><div style="min-width:0">'
                              f'<span class="fname" title="{esc(doc.filename)}">{esc(doc.filename)}</span>'
                              f'{badge}<span class="badge">{doc.pages}쪽</span></div></div>', unsafe_allow_html=True)
            if doc.scope == "user" and action_col.button("삭제", key=f"delete_{doc.id}"):
                try:
                    service.delete(user, doc.id)
                except NotFoundError as exc:
                    st.warning(str(exc))
                else:
                    st.rerun()


# ---------------------------------------------------------------- 대시보드
def render_stats(service: QAService) -> None:
    stats = service.store.stats()

    def percent(value: float | None) -> str:
        return "-" if value is None else f"{value:.0%}"

    st.markdown('<div class="card-title">서비스 품질 지표 <small>질문 수, 응답 속도, 만족도</small></div>', unsafe_allow_html=True)
    columns = st.columns(4)
    columns[0].metric("질문 수", stats["questions"])
    columns[1].metric("평균 응답", f"{stats['avg_latency_ms']}ms")
    columns[2].metric("도움이 됨", percent(stats["helpful_rate"]))
    columns[3].metric("찾지 못함", percent(stats["not_found_rate"]))
    if stats["daily"]:
        st.markdown('<div class="card-title" style="margin-top:24px">날짜별 질문 수</div>',
                    unsafe_allow_html=True)
        st.bar_chart(stats["daily"], x="date", y="questions", x_label="날짜", y_label="질문 수", color="#1e40af", height=240)
    if stats["by_prompt_version"]:
        st.markdown('<div class="card-title" style="margin-top:18px">프롬프트 버전별 비교</div>',
                    unsafe_allow_html=True)
        st.dataframe(stats["by_prompt_version"], hide_index=True, width="stretch")
    st.caption("표본이 적을 때는 비율을 조심해서 해석하세요. 질문 원문은 대시보드에 표시하지 않습니다.")


def main() -> None:
    st.set_page_config(page_title="근거형 학사 도우미", page_icon="📄", layout="wide")
    # 빈 줄이 있으면 Streamlit이 마크다운 문단으로 끊어 읽어 <style>이 깨지므로 빈 줄을 뺀다.
    st.markdown("\n".join(line for line in CSS.splitlines() if line.strip()), unsafe_allow_html=True)
    try:
        service = get_service()
    except Exception:  # 설정 오류의 상세 내용은 화면이 아니라 서버 로그에만 남긴다.
        log.exception("서비스 초기화 실패")
        st.error("서비스를 시작하지 못했습니다. 관리자는 앱 로그와 Secrets 설정을 확인해 주세요.")
        st.stop()

    user = current_user()
    render_intro(service, user)
    ask_tab, documents_tab, stats_tab = st.tabs(["질문하기", "내 자료", "대시보드"])
    with ask_tab:
        render_ask(service, user)
    with documents_tab:
        render_documents(service, user)
    with stats_tab:
        render_stats(service)
    st.markdown(
        '<div class="foot"><div><strong>근거형 학사 도우미</strong>'
        '<p>학교 공식 서비스가 아닙니다. 학교 자료는 각 대학 공식 홈페이지 내용을 옮긴 것이며(확인일 '
        f'{DATA_CHECKED}), 학사 기준은 바뀔 수 있습니다. 답변은 올라온 자료 안에서만 만들어집니다.</p></div>'
        '<p>AI 프로덕트 과정 팀 프로젝트</p></div>',
        unsafe_allow_html=True,
    )


main()
