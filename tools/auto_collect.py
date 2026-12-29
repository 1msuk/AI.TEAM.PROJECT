"""6개 대학 학사정보 자동 수집기.

매일 새벽 GitHub Actions(.github/workflows/auto-collect.yml)가 실행한다.

| 수집 대상 | 반영 방식 |
|---|---|
| 학사일정 | 아래 검사를 모두 통과하면 바로 반영, 하나라도 걸리면 승인 대기 |
| 학사공지·장학공지 새 글 | 항상 승인(PR) 후 반영 |
| 지금 쓰는 출처 페이지의 변경 | 알림만. 자료는 사람이 고친다 |

틀린 날짜 하나가 학생의 신청 기간을 놓치게 하므로, 애매하면 반영하지 않는 쪽을 고른다.
AI로 내용을 해석하지 않는다. 규칙으로 읽은 값만 쓴다.

사용법:
    python tools/auto_collect.py probe                      # 접속·게시판 주소 진단 (파일을 바꾸지 않음)
    python tools/auto_collect.py schedule --report r.md     # 학사일정
    python tools/auto_collect.py review --report r.md       # 공지·변경 감지 (승인용)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import ssl
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qsl, urldefrag, urlencode, urljoin, urlsplit, urlunsplit

import certifi
import httpx

ROOT = Path(__file__).resolve().parents[1]
AUTO_DIR = ROOT / "data" / "auto"
SRC_DIR = ROOT / "data" / "schools" / "src"
KST = timezone(timedelta(hours=9))
BOT = "HaksatokBot"
USER_AGENT = f"{BOT}/1.0 (+https://github.com/1msuk/AI.TEAM.PROJECT; student education project)"
MAX_BYTES = 5 * 1024 * 1024
MAX_NOTICES = 15          # 게시판마다 자료에 남겨 둘 최근 글 수
NOTICE_DAYS = 120         # 이보다 오래된 글은 새 글로 보지 않는다


class CollectError(Exception):
    """한 페이지를 수집하지 못한 이유. 다른 학교 수집은 계속한다."""


# ---------------------------------------------------------------- robots.txt
class Robots:
    """robots.txt 규칙. 표준 라이브러리는 '/article/*' 같은 와일드카드를 글자로 취급해
    금지된 주소를 허용으로 판단하므로, RFC 9309의 '가장 긴 규칙 우선'과 *, $ 를 직접 처리한다."""

    def __init__(self, text: str, agent: str = BOT):
        groups: list[tuple[list[str], list[tuple[bool, str]]]] = []
        agents: list[str] = []
        rules: list[tuple[bool, str]] = []
        for raw in text.lstrip("\ufeff").splitlines():
            key, sep, value = raw.split("#", 1)[0].partition(":")
            key, value = key.strip().lower(), value.strip()
            if not sep:
                continue
            if key == "user-agent":
                if rules:
                    groups.append((agents, rules))
                    agents, rules = [], []
                agents.append(value.lower())
            elif key in ("allow", "disallow") and agents:
                rules.append((key == "allow", value))
        groups.append((agents, rules))
        mine = [r for names, r in groups if agent.lower() in names] or [r for names, r in groups if "*" in names]
        self.rules = [rule for group in mine for rule in group if rule[1]]

    def allowed(self, url: str) -> bool:
        parts = urlsplit(url)
        target = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        best = (-1, True)
        for allow, pattern in self.rules:
            regex = re.escape(pattern).replace(r"\*", ".*")
            if regex.endswith(r"\$"):
                regex = regex[:-2] + "$"
            if re.match(regex, target):
                best = max(best, (len(pattern), allow))
        return best[1]


# ---------------------------------------------------------------- 내려받기
def complete_chain(host: str, context: ssl.SSLContext) -> bool:
    """서버가 중간 인증서를 빠뜨렸을 때(계명대) 채워 넣는다. 인증서 검사는 끄지 않는다.

    브라우저처럼 서버 인증서에 적힌 발급 기관 주소에서 중간 인증서를 받는다. 받은 것이 이미 신뢰하는
    최상위 기관이 서명한 진짜인지 openssl로 확인한 뒤에만 쓰므로, 가짜 인증서는 여기서 걸러진다.
    """
    try:
        leaf = ssl.get_server_certificate((host, 443), timeout=20)
        info = subprocess.run(["openssl", "x509", "-noout", "-text"], input=leaf, capture_output=True, text=True, timeout=20).stdout
        found = re.search(r"CA Issuers - URI:(http://\S+)", info)
        if not found:
            return False
        raw = httpx.get(found[1], timeout=20).content
        pem = raw.decode("ascii") if raw.startswith(b"-----") else ssl.DER_cert_to_PEM_cert(raw)
        with tempfile.NamedTemporaryFile("w", suffix=".pem") as fh:
            fh.write(pem)
            fh.flush()
            checked = subprocess.run(["openssl", "verify", "-CAfile", certifi.where(), fh.name], capture_output=True, timeout=20)
        if checked.returncode != 0:
            return False
        context.load_verify_locations(cadata=pem)
        return True
    except (OSError, ValueError, httpx.HTTPError, subprocess.SubprocessError):
        return False


class Fetcher:
    """학교 서버를 배려하는 내려받기: robots.txt 확인, 요청 간격, 크기 제한, 학교 주소 밖으로는 나가지 않음."""

    def __init__(self, client: httpx.Client | None = None, delay_s: float = 2.0):
        self.tls = ssl.create_default_context(cafile=certifi.where())
        self.client = client or httpx.Client(timeout=httpx.Timeout(30, connect=20), headers={"User-Agent": USER_AGENT}, verify=self.tls)
        self._chained: set[str] = set()
        self.delay_s = delay_s
        self._robots: dict[str, Robots | None] = {}
        self._last = 0.0
        self.why: dict[str, str] = {}

    def _get(self, url: str) -> httpx.Response:
        """접속이 잠깐 안 되는 경우가 있어 연결 실패만 두 번 더 시도한다."""
        for left in (2, 1, 0):
            try:
                return self._get_once(url)
            except httpx.ConnectError as exc:
                host = urlsplit(url).hostname or ""
                if "CERTIFICATE_VERIFY_FAILED" in str(exc) and host not in self._chained:
                    self._chained.add(host)
                    if complete_chain(host, self.tls):
                        continue
                    raise CollectError("서버 인증서를 확인할 수 없음") from exc
                error: httpx.HTTPError = exc
            except httpx.ConnectTimeout as exc:
                error = exc
            except httpx.HTTPError as exc:
                raise CollectError(f"접속 실패 ({type(exc).__name__})") from exc
            if left:
                time.sleep(self.delay_s * 3)
        raise CollectError(f"접속 실패 ({type(error).__name__}: {str(error)[:80]})") from error

    def _get_once(self, url: str) -> httpx.Response:
        wait = self.delay_s - (time.monotonic() - self._last)
        if wait > 0:
            time.sleep(wait)
        try:
            with self.client.stream("GET", url, follow_redirects=False) as resp:
                body = b""
                for chunk in resp.iter_bytes():
                    body += chunk
                    if len(body) > MAX_BYTES:
                        raise CollectError("파일이 너무 큼")
            headers = {k: v for k, v in resp.headers.items() if k.lower() not in ("content-encoding", "content-length", "transfer-encoding")}
            return httpx.Response(resp.status_code, headers=headers, content=body, request=resp.request)
        finally:
            self._last = time.monotonic()

    def robots(self, url: str) -> Robots | None:
        origin = "{0.scheme}://{0.netloc}".format(urlsplit(url))
        if origin not in self._robots:
            self._robots[origin] = None                    # 규칙을 모르면 수집하지 않는다
            target = origin + "/robots.txt"
            try:
                for _ in range(5):                         # 학교 안에서의 이동은 따라간다 (RFC 9309)
                    resp = self._get(target)
                    if resp.is_redirect and _domain(urljoin(target, resp.headers["location"])) == _domain(url):
                        target = urljoin(target, resp.headers["location"])
                        continue
                    if resp.status_code == 200:
                        # 없는 주소에도 안내 화면(HTML)을 200으로 주는 학교가 있다. 규칙 파일이 없는 것으로 본다
                        self._robots[origin] = Robots("" if resp.text.lstrip()[:1] == "<" else resp.text)
                    elif 400 <= resp.status_code < 500:
                        self._robots[origin] = Robots("")
                    self.why[origin] = f"HTTP {resp.status_code}"
                    break
            except CollectError as exc:
                self.why[origin] = str(exc)
        return self._robots[origin]

    def get(self, url: str) -> httpx.Response:
        domain = _domain(url)
        for _ in range(5):
            if urlsplit(url).scheme not in ("http", "https") or _domain(url) != domain:
                raise CollectError("학교 주소 밖으로 이동해 중단")
            rules = self.robots(url)
            if rules is None:
                reason = self.why.get("{0.scheme}://{0.netloc}".format(urlsplit(url)), "")
                raise CollectError(f"robots.txt를 확인하지 못해 수집하지 않음 ({reason})")
            if not rules.allowed(url):
                raise CollectError("robots.txt가 자동 수집을 막음")
            resp = self._get(url)
            if resp.is_redirect:
                url = urljoin(url, resp.headers["location"])
                continue
            if resp.status_code != 200:
                raise CollectError(f"HTTP {resp.status_code}")
            if len(resp.content) < 2000 and re.search(r"서비스가?\s*(?:일시\s*)?중단|점검\s*중", decode(resp)):
                raise CollectError("학교 서비스 점검 중")          # 점검 화면을 '내용이 바뀜'으로 보지 않는다
            return resp
        raise CollectError("이동이 너무 많음")

    def html(self, url: str) -> str:
        return decode(self.get(url))


def _domain(url: str) -> str:
    """www.yu.ac.kr, scholar.yu.ac.kr -> yu.ac.kr"""
    return ".".join((urlsplit(url).hostname or "").lower().split(".")[-3:])


def decode(resp: httpx.Response) -> str:
    """오래된 학교 페이지는 EUC-KR이 섞여 있어, 선언을 먼저 보고 차례로 시도한다."""
    head = resp.content[:3000].decode("ascii", "ignore")
    declared = re.search(r"charset=[\"']?([\w-]+)", resp.headers.get("content-type", "") + " " + head, re.I)
    for name in ([declared.group(1)] if declared else []) + ["utf-8", "cp949"]:
        try:
            return resp.content.decode("cp949" if name.lower() in ("euc-kr", "ks_c_5601-1987") else name)
        except (UnicodeDecodeError, LookupError):
            continue
    return resp.content.decode("utf-8", "replace")


# ---------------------------------------------------------------- HTML -> 줄
@dataclass
class Line:
    text: str
    links: list[tuple[str, str]] = field(default_factory=list)   # (글자, 주소)


class _Lines(HTMLParser):
    """화면에 보이는 글을 줄 단위로 바꾼다. 표의 한 행과 목록의 한 항목은 한 줄이 된다."""

    SKIP = {"script", "style", "noscript", "template", "svg", "select", "nav", "header", "footer"}
    ROW = {"tr", "li", "dl"}
    BLOCK = {"p", "div", "h1", "h2", "h3", "h4", "h5", "h6", "table", "ul", "ol", "section", "article", "br", "caption"}
    CELL = {"td", "th", "dt", "dd"}

    def __init__(self, skip: set[str]):
        super().__init__(convert_charrefs=True)
        self.skip_tags, self.lines, self.line = skip, [], Line("")
        self.skip = self.row = 0
        self.href: str | None = None
        self.anchor = ""

    def _flush(self) -> None:
        text = re.sub(r"(\s*\|\s*)+", " | ", re.sub(r"\s+", " ", self.line.text)).strip(" |")
        if text:
            self.lines.append(Line(text, self.line.links))
        self.line = Line("")

    def handle_starttag(self, tag, attrs):
        if tag in self.skip_tags:
            self.skip += 1
        if self.skip:
            return
        if tag in self.ROW:
            self._flush()
            self.row += 1
        elif tag in self.CELL:
            self.line.text += " | "
        elif tag in self.BLOCK:
            self.line.text += " " if self.row else ""
            if not self.row:
                self._flush()
        if tag == "a":
            self.href, self.anchor = dict(attrs).get("href"), ""

    def handle_endtag(self, tag):
        if tag in self.skip_tags:
            self.skip = max(0, self.skip - 1)
            return
        if self.skip:
            return
        if tag == "a" and self.href:
            self.line.links.append((re.sub(r"\s+", " ", self.anchor).strip(), self.href))
            self.href = None
        if tag in self.ROW:
            self.row = max(0, self.row - 1)
            self._flush()
        elif tag in self.BLOCK:
            self.line.text += " " if self.row else ""
            if not self.row:
                self._flush()

    def handle_data(self, data):
        if not self.skip:
            self.line.text += data
            if self.href is not None:
                self.anchor += data


def to_lines(html: str, *, keep_menu: bool = False) -> list[Line]:
    parser = _Lines(_Lines.SKIP - ({"nav", "header", "footer"} if keep_menu else set()))
    parser.feed(html)
    parser.close()
    parser._flush()
    return parser.lines


# ---------------------------------------------------------------- 학사일정 읽기
WEEK = "월화수목금토일"
_WD = rf"(?:\s*\(\s*([{WEEK}])(?:요일)?\s*\))?"
_SEP = r"\s*[.\-월]\s*"      # '/'는 '수업일수 1/3선'을 날짜로 읽게 만들어 뺀다
_DAY = rf"(?:(20\d\d)\s*[.\-/년]\s*)?(1[0-2]|0?[1-9]){_SEP}(3[01]|[12]\d|0?[1-9])(?!\d|\s*월)\s*[.일]?{_WD}"
RANGE = re.compile(rf"(?<![\d.\-/]){_DAY}(?:\s*[~∼〜～]\s*(?:{_DAY}|(3[01]|[12]\d|0?[1-9])(?!\d|\s*월)\s*[.일]?{_WD}))?")
YEAR = re.compile(r"(20\d\d)\s*(?:학년도|년도|년)")


@dataclass(frozen=True, order=True)
class Event:
    start: date
    end: date
    label: str

    def when(self) -> str:
        return f"{self.start}" if self.start == self.end else f"{self.start} ~ {self.end}"


def _clean_label(text: str) -> str:
    text = re.sub(r"^\s*(?:1[0-2]|0?[1-9])\s*월\s*(?=\||$)", " ", text)
    text = re.sub(r"[|]+|\(\s*\)", " ", text)
    return re.sub(r"\s+", " ", text).strip(" -·:~,.")


def parse_schedule(html: str, today: date) -> tuple[list[Event], list[str]]:
    """학사일정을 읽는다. 돌려주는 둘째 값은 의심스러운 점이며, 있으면 바로 반영하지 않는다.

    페이지에는 '2010년~2027년' 같은 연도 선택 목록이 섞여 있어 글자만 보고는 연도를 정할 수 없다.
    그래서 후보 연도로 각각 읽어 보고, 날짜 옆 요일이 가장 잘 맞는 연도를 고른다.
    """
    embedded = _embedded(html)
    if embedded is not None:
        return embedded, []
    lines = to_lines(html)
    shown = [int(y) for ln in lines for y in YEAR.findall(ln.text)]
    tries = [(y, *_read(lines, y)) for y in (today.year, today.year - 1, today.year + 1)]
    best = min(tries, key=lambda t: (t[3][1] - t[3][0], -shown.count(t[0])))
    events, problems, (right, total) = best[1], best[2], best[3]
    titles = {int(y) for ln in lines for y in re.findall(r"(20\d\d)\s*(?:학년도|년도?)?\s*(?:학부\s*)?학사(?:일정|력)", ln.text)}
    if total == 0 and len(titles) == 1 and titles <= {t[0] for t in tries}:
        best = next(t for t in tries if t[0] in titles)
        events, problems = best[1], best[2]
    elif total == 0 and not best[4]:
        problems = ["연도를 확인할 요일이나 연도 표시가 없음", *problems]
    return events, problems


def _embedded(html: str) -> list[Event] | None:
    """영남대처럼 일정을 페이지 안의 데이터(calData)로 넣어 둔 경우. 연도까지 적혀 있어 가장 정확하다."""
    found = re.search(r"\bcalData\s*=\s*(\[.*?\])\s*;", html, re.S)
    if not found:
        return None
    try:
        rows = json.loads(found[1])
        return sorted({Event(date.fromisoformat(r["startDt"][:10]), date.fromisoformat(r["endDt"][:10]),
                             _clean_label(r["text"].replace("_", " "))) for r in rows if r.get("text")})
    except (ValueError, KeyError, TypeError):
        return None


def _labels(text: str) -> list[str]:
    """대구대는 한 칸에 '대학▪ 일정A▪ 일정B'처럼 여러 일정을 적는다. 맨 앞 구분(대학)은 뺀다."""
    parts = [_clean_label(t) for t in re.split(r"[▪■●•]", text)]
    if len(parts) > 1 and parts[0] in ("대학", "학부", "공통", ""):
        parts = parts[1:]
    parts = [t for t in parts if not re.search(r"최종\s*수정|챗봇|담당\s*부서|저작권|copyright", t, re.I)]   # 화면 아래 안내 문구
    # 학부생 서비스이므로 '[대학원]'으로 시작하는 일정은 넣지 않는다
    return [t for t in parts if t and not t.startswith("[대학원]")]


def _read(lines: list[Line], base: int) -> tuple[list[Event], list[str], tuple[int, int], bool]:
    """돌려주는 값: 일정, 의심스러운 점, (맞은 요일, 전체 요일), 날짜에 연도가 적혀 있었는지"""
    problems: list[str] = []
    found: list[Event] = []
    right = total = 0
    dated = False
    seen: dict[tuple, int] = {}

    def add(first: date, last: date, label: str) -> None:
        """계명대는 같은 일정표가 한 페이지에 두 번(화면용·휴대폰용) 있다. 2월 다음에 다시 3월이 나온다고
        다음 해로 넘기면 발표되지 않은 1년 뒤 일정이 만들어지므로, 이미 읽은 일정이 다시 나오면 그 해로 되돌린다."""
        nonlocal year
        key = (label, first.month, first.day, last.month, last.day)
        if key in seen:
            year = seen[key]
            return
        seen[key] = first.year
        found.append(Event(first, last, label))

    year, prev_month = base, None
    pending: tuple[date, date] | None = None
    for ln in lines:
        match = RANGE.search(ln.text)
        if pending and match and ln.text[: match.start()].strip():
            match = None                                # 계명대 '노동절[5.1.]휴강에 대한 보강일'
        if not match:
            if pending and len(ln.text) <= 120:
                for label in _labels(ln.text):
                    add(*pending, label)
            pending = None
            continue
        y1, m1, d1, w1, y2, m2, d2, w2, only_day, w3 = match.groups()
        month = int(m1)
        if y1:
            year, dated = int(y1), True
        elif prev_month and month < prev_month - 6:
            year += 1                                   # 12월 다음에 1월이 나오면 다음 해
        prev_month = month
        try:
            start = date(year, month, int(d1))
            if only_day:
                end = date(year, month, int(only_day))
            elif m2:
                end_year = int(y2) if y2 else year + (1 if int(m2) < month else 0)
                end = date(end_year, int(m2), int(d2))
            else:
                end = start
        except ValueError:
            problems.append(f"없는 날짜: {match.group(0)}")
            continue
        for day, name in ((start, w1), (end, w2 or w3)):
            total += bool(name)
            right += bool(name) and WEEK[day.weekday()] == name
            if name and WEEK[day.weekday()] != name:    # 연도를 잘못 짚으면 요일이 어긋난다
                problems.append(f"요일이 맞지 않음: {match.group(0).strip()} (계산하면 {day} {WEEK[day.weekday()]})")
        rest = ln.text[: match.start()] + " | " + ln.text[match.end():]
        again = RANGE.search(rest)
        if again and (int(again[2]), int(again[3])) == (start.month, start.day) and start == end:
            # 경북대 '02.10(화)1학기 수강신청 (2.10.~2.12.)': 뒤에 같은 날로 시작하는 기간이 다시 적혀 있으면 그것이 전체 기간이다
            try:
                if again[6]:
                    end = date(year + (int(again[6]) < start.month), int(again[6]), int(again[7]))
                elif again[9]:
                    end = date(year, start.month, int(again[9]))
            except ValueError:
                problems.append(f"없는 날짜: {ln.text[:60]}")
                continue
            rest = (rest[: again.start()] + " " + rest[again.end():]).replace("()", "").replace("( )", "")
        if RANGE.search(rest):
            problems.append(f"한 줄에 날짜가 여러 개: {ln.text[:60]}")
            continue
        labels = _labels(rest)
        pending = None if labels else (start, end)
        for label in labels:
            add(start, end, label)
    return sorted(set(e for e in found if len(e.label) >= 2)), problems, (right, total), dated


# ---------------------------------------------------------------- 학사일정 검사
KEYS = {"개강": r"개강", "중간고사": r"중간\s*(?:고사|시험)", "기말고사": r"기말\s*(?:고사|시험)|학기말\s*고사|정기시험"}


def _semester(label: str, day: date) -> str | None:
    if re.search(r"계절|여름|겨울|대학원", label):
        return None
    found = re.search(r"([12])\s*학기", label)
    half = found.group(1) if found else ("1" if 2 <= day.month <= 7 else "2")
    return f"{day.year}-{half}"


def key_dates(events: list[Event]) -> dict[tuple[str, str], set[tuple[date, date]]]:
    out: dict[tuple[str, str], set[tuple[date, date]]] = {}
    for e in events:
        for key, pattern in KEYS.items():
            sem = _semester(e.label, e.start)
            if sem and re.search(pattern, e.label):
                out.setdefault((sem, key), set()).add((e.start, e.end))
    return out


ISO = re.compile(r"(20\d\d-\d\d-\d\d)(?:\s*~\s*(20\d\d-\d\d-\d\d))?")


def verified_events(school: str, src_dir: Path = SRC_DIR) -> list[Event]:
    """사람이 확인해 둔 자료에서 날짜를 꺼낸다. 자동 수집 결과를 채점하는 기준이다."""
    out = []
    for path in sorted(src_dir.glob(f"{school}_*.txt")):
        if "자동수집" in path.name or not re.search(r"학사일정|학사력|수강_학사안내", path.name):
            continue
        for ln in path.read_text(encoding="utf-8").splitlines():
            hits = list(ISO.finditer(ln))
            dotted = list(RANGE.finditer(ln))
            if not hits and len(dotted) == 1 and dotted[0][1] and dotted[0].start() > 3:
                y, m, d, _, y2, m2, d2, _, only, _ = dotted[0].groups()
                a = date(int(y), int(m), int(d))
                b = date(int(y2 or y) + (not y2 and int(m2) < a.month), int(m2), int(d2)) if m2 else a.replace(day=int(only)) if only else a
                out.append(Event(a, b, ln[: dotted[0].start()]))
            if len(hits) == 1:                         # 한 문장에 날짜 하나인 줄만 써야 짝이 확실하다
                a, b = hits[0].groups()
                out.append(Event(date.fromisoformat(a), date.fromisoformat(b or a), ln[: hits[0].start()]))
    return out


def _core(label: str) -> str:
    """'2027학년도 1학기 재학생 등록기간은' -> '재학생등록'. 같은 일정인지 비교할 때만 쓴다."""
    label = re.sub(r"\S*대학교|20\d\d\s*학?년도?|제?\s*[12]\s*학기|신청|접수|기간|일정|시작|\(.*?\)", " ", label)
    return re.sub(r"\W", "", re.sub(r"(?:은|는|이|가)\s*$", "", label.strip()))


def _alike(a: str, b: str) -> bool:
    x, y = ({t[i:i + 2] for i in range(len(t) - 1)} for t in (_core(a), _core(b)))
    return bool(x and y) and 2 * len(x & y) / (len(x) + len(y)) >= 0.75


def disagreements(new: list[Event], verified: list[Event]) -> list[str]:
    """확인해 둔 자료와 이름이 같은데 날짜가 다른 일정. 그대로 넣으면 답변에 날짜가 두 개 나온다."""
    out = []
    for v in verified:
        same = [e for e in new if abs((e.start - v.start).days) <= 60 and _alike(e.label, v.label)]
        # 영남대처럼 나흘짜리 기간을 하루씩 네 줄로 적은 것은 같은 내용이다
        split = same and min(e.start for e in same) == v.start and max(e.end for e in same) == v.end
        if same and not split and not any((e.start, e.end) == (v.start, v.end) for e in same):
            out.append(f"확인해 둔 자료와 다름: {same[0].label} 자료 {v.when()}, 학교 {same[0].when()}")
    return out


def check_schedule(new: list[Event], problems: list[str], old: list[Event], verified: list[Event], today: date) -> list[str]:
    """바로 반영해도 되는지 본다. 빈 목록이면 통과."""
    why = list(problems[:5])
    if len(new) < 10:
        why.append(f"읽은 일정이 {len(new)}개뿐임 (10개 이상이어야 함)")
    if new and max(e.end for e in new) < today:
        why.append("지난 일정만 있음")
    why += [f"기간이 이상함: {e.when()} {e.label}" for e in new
            if e.end < e.start or (e.end - e.start).days > 200 or abs((e.start - today).days) > 550][:3]
    if new and (max(e.start for e in new) - min(e.start for e in new)).days > 370:
        why.append("일정이 1년을 넘게 이어짐 (같은 표를 두 번 읽어 다음 해로 넘겼을 수 있음)")
    if not any("개강" in e.label for e in new):
        why.append("개강 일정이 없음")
    truth, mine = key_dates(verified), key_dates(new)
    for key in truth.keys() & mine.keys():
        if not truth[key] & mine[key]:
            why.append(f"확인해 둔 자료와 다름: {key[0]}학기 {key[1]} 자료 {_dates(truth[key])}, 학교 {_dates(mine[key])}")
    why += disagreements(new, verified)[:5]
    matched = {(e.start, e.end) for e in verified} & {(e.start, e.end) for e in new}
    if not old and len(matched) < 3:
        why.append(f"확인해 둔 자료와 같은 날짜가 {len(matched)}개뿐임 (처음 반영할 때는 3개 이상이어야 함)")
    if old:
        gone = [e for e in old if e.end >= today and e not in new]
        ahead = [e for e in old if e.end >= today]
        if len(gone) > max(3, len(ahead) * 0.3):
            why.append(f"앞으로 남은 일정 {len(ahead)}개 중 {len(gone)}개가 한꺼번에 바뀌거나 사라짐")
        before = key_dates(old)
        why += [f"핵심 일정이 바뀜: {k[0]}학기 {k[1]} {_dates(before[k])} -> {_dates(mine[k])}"
                for k in before.keys() & mine.keys() if before[k] != mine[k]]
    return why


def _dates(pairs: set[tuple[date, date]]) -> str:
    return ", ".join(Event(a, b, "").when() for a, b in sorted(pairs))


# ---------------------------------------------------------------- 자료 파일 쓰기
def _safe(text: str) -> str:
    """원문 형식(제목 '#', 쪽 나눔 '===쪽===')을 흉내 내는 줄이 자료 구조를 바꾸지 못하게 한다."""
    return re.sub(r"^[#=\s]+", "", re.sub(r"\s+", " ", text)).strip()


def _term(e: Event) -> str:
    """영남대는 '중간시험'처럼 학기 없이 적는다. 1학기 시험을 물었는데 2학기 날짜로 답하지 않게 학기를 덧붙인다."""
    if re.search(r"학기|계절|방학|입학|수시|정시", e.label) or e.start.month in (1, 2, 7, 8):
        return ""
    return f" ({e.start.year}학년도 {1 if e.start.month <= 6 else 2}학기)"


def schedule_doc(name: str, url: str, events: list[Event], today: date) -> str:
    out = [f"# {name} 학사일정 (학교 홈페이지 자동 수집)", f"출처: {name} 홈페이지 학사일정 ({url})", f"확인일: {today}"]
    months: dict[str, list[Event]] = {}
    for e in events:
        months.setdefault(f"{e.start.year}년 {e.start.month}월", []).append(e)
    for i, (month, items) in enumerate(months.items()):
        if i % 3 == 0:
            out.append("===쪽===")
        out.append(f"## {month}")
        out += [f"{name} {_safe(e.label)} 일정은 {e.when()}이다{_term(e)}." for e in items]
    return "\n".join(out) + "\n"


def read_schedule_doc(path: Path) -> list[Event]:
    if not path.is_file():
        return []
    out = []
    for ln in path.read_text(encoding="utf-8").splitlines():
        found = re.fullmatch(r"\S+ (.+) 일정은 (\S+?)(?: ~ (\S+?))?이다(?: \(\S+ [12]학기\))?\.", ln)
        if found:
            out.append(Event(date.fromisoformat(found[2]), date.fromisoformat(found[3] or found[2]), found[1]))
    return sorted(out)


# ---------------------------------------------------------------- 공지
@dataclass(frozen=True)
class Notice:
    posted: date
    title: str
    url: str


POSTED = re.compile(r"(?<!\d)(20\d\d)[.\-/]\s?(\d{1,2})[.\-/]\s?(\d{1,2})(?!\d)|\| (\d\d)-(\d\d)-(\d\d)(?= \||$)")   # 계명대는 26-12-28
# 합격자·선발자 명단처럼 개인정보가 실릴 수 있는 글은 본문을 가져오지 않는다
PERSONAL = re.compile(r"명단|합격자|선발자|선발\s*결과|선정\s*결과|수혜자|대상자\s*(?:발표|명부)")


def parse_board(html: str, base: str, today: date) -> list[Notice]:
    """게시판 목록에서 (작성일, 제목, 주소)를 읽는다. 링크와 작성일이 같은 행에 있는 것만 글로 본다."""
    out: dict[str, Notice] = {}
    for ln in to_lines(html):
        dates = POSTED.findall(ln.text)
        links = [(t, h) for t, h in ln.links if len(t) >= 5 and not h.lower().startswith(("javascript:", "#", "mailto:", "tel:")) and not re.search(r"download", h, re.I)]
        if not dates or not links:
            continue
        try:
            y, m, d, yy, mm, dd = dates[-1]
            posted = date(int(y or f"20{yy}"), int(m or mm), int(d or dd))
        except ValueError:
            continue
        if posted > today + timedelta(days=1):
            continue
        title, href = max(links, key=lambda p: len(p[0]))
        url = canonical(urljoin(base, href))
        if _domain(url) == _domain(base):
            out.setdefault(url, Notice(posted, _safe(re.sub(r"^\d{1,3}\s+(?=\D|20\d\d)|\s*(?:새\s*글|NEW|N)$", "", title)), url))
    return sorted(out.values(), key=lambda n: (n.posted, n.url), reverse=True)


def canonical(url: str) -> str:
    """쪽 번호·검색어처럼 볼 때마다 바뀌는 값을 빼서 같은 글을 다시 새 글로 보지 않게 한다."""
    parts = urlsplit(urldefrag(url)[0])
    drop = re.compile(r"page|offset|limit|search|keyword|srch|sort|jsessionid|^srYearMonth$|^ref$", re.I)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if v and not drop.search(k)]
    return urlunsplit((parts.scheme, parts.netloc, re.sub(r";jsessionid=[^/?]*", "", parts.path), urlencode(query), ""))


def mask_personal(text: str) -> str:
    text = re.sub(r"\b\d{6}\s*-\s*[1-4]\d{6}\b", "[가림]", text)
    text = re.sub(r"\b01[016-9][-.\s]?\d{3,4}[-.\s]?\d{4}\b", "[가림]", text)
    return re.sub(r"(?<![\d-])(?:19|20)\d{6,8}(?![\d-])", "[가림]", text)     # 학번 모양의 긴 숫자


def notice_body(html: str, title: str) -> list[str]:
    """본문 줄. 제목은 창 제목·메뉴·본문 위에 여러 번 나오므로, 뒤에서부터 보아 글이 충분한 자리를 고른다."""
    lines = to_lines(html)
    probe = re.sub(r"\W", "", title)[:20]
    bodies = []
    for i, ln in enumerate(lines):
        if not probe or probe not in re.sub(r"\W", "", ln.text):
            continue
        body = []
        for nxt in lines[i + 1:]:
            if re.match(r"(?:이전\s*글|다음\s*글|목록)(?:\s|$|\|)", nxt.text):
                break
            if any(re.sub(r"\s", "", t) == re.sub(r"\s", "", nxt.text) for t, _ in nxt.links):
                continue                                          # 메뉴처럼 링크뿐인 줄
            if re.match(r"작성자|작성일|등록일|조회|첨부파일|글번호|No\.\d+$", nxt.text) or "첨부파일 다운로드" in nxt.text:
                continue
            if re.match(r"(?:게시\s*)?기간\s*:?\s*20\d\d-\d\d-\d\d\s*~", nxt.text):
                continue                                          # 영남대의 게시 기간. 신청 기간으로 오해하면 안 된다
            text = mask_personal(_safe(nxt.text.replace("|", " ")))
            if len(text) >= 2:
                body.append(text[:400])
        bodies.append(body)
    size = [sum(map(len, b)) for b in bodies]
    best = next((b for b, n in zip(reversed(bodies), reversed(size)) if n and n >= max(size) * 0.5), [])
    return best if len(best) <= 60 else [*best[:60], "뒷부분은 길어서 옮기지 않았다. 원문 링크에서 확인한다."]


def _link_text(title: str) -> str:
    return re.sub(r"[\[\]<>`@]", " ", title).strip()      # 글 제목이 PR 본문의 링크나 멘션으로 바뀌지 않게 한다


def notice_doc(name: str, kind: str, url: str, items: list[dict], today: date) -> str:
    out = [f"# {name} {kind} (학교 홈페이지 자동 수집)", f"출처: {name} {kind} 게시판 ({url})", f"확인일: {today}",
           "주의: 게시판 글을 옮긴 것이다. 표와 첨부파일은 빠질 수 있어 원문 링크를 함께 확인한다."]
    for item in items:
        out += ["===쪽===", f"## {_safe(item['title'])}", f"{name} {kind} \"{_safe(item['title'])}\"의 작성일은 {item['posted']}이다.",
                f"원문 링크: {item['url']}"]
        out += item["body"] or ["본문은 개인정보가 있을 수 있거나 읽지 못해 옮기지 않았다. 원문 링크에서 확인한다."]
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------- 실행
def load_json(path: Path, default):
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else default


def save_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8")


class Collector:
    def __init__(self, fetcher: Fetcher, auto_dir: Path = AUTO_DIR, src_dir: Path = SRC_DIR, today: date | None = None):
        self.fetcher, self.auto_dir, self.src_dir = fetcher, auto_dir, src_dir
        self.today = today or datetime.now(KST).date()
        self.sources = load_json(auto_dir / "sources.json", {})
        self.changed: list[Path] = []
        self.report: list[str] = []
        self.failed = 0
        self.accept: set[str] = set()      # 사람이 원본을 확인하고 검사를 넘기기로 한 학교

    def _write(self, path: Path, text: str) -> bool:
        """확인일만 달라졌으면 쓰지 않는다. 매일 의미 없는 배포가 일어나지 않게 한다."""
        plain = lambda s: re.sub(r"^확인일: .*$", "", s, flags=re.M)
        if path.is_file() and plain(path.read_text(encoding="utf-8")) == plain(text):
            return False
        path.write_text(text, encoding="utf-8")
        self.changed.append(path)
        return True

    def _row(self, school: str, what: str, result: str) -> None:
        self.report.append(f"| {school} | {what} | {result.replace('|', '/')} |")
        print(f"[{school}] {what}: {result}")

    # 학사일정: 검사를 통과한 것만 자료 파일을 바꾼다
    def schedule(self) -> None:
        for school, src in self.sources.items():
            if not src.get("schedule"):
                self._row(school, "학사일정", "자동으로 읽을 수 있는 페이지가 없음 (변경 감지로 확인)")
                continue
            path = self.src_dir / f"{school}_학사일정_자동수집.txt"
            try:
                events, problems = parse_schedule(self.fetcher.html(src["schedule"]), self.today)
            except CollectError as exc:
                self.failed += 1
                self._row(school, "학사일정", f"실패: {exc}")
                continue
            old = read_schedule_doc(path)
            why = check_schedule(events, problems, old, verified_events(school, self.src_dir), self.today)
            if why and school not in self.accept:
                self._row(school, "학사일정", f"반영하지 않음, 확인 필요 ({len(events)}개 읽음): " + "; ".join(why))
                continue
            wrote = self._write(path, schedule_doc(src["name"], src["schedule"], events, self.today))
            added, removed = len(set(events) - set(old)), len(set(old) - set(events))
            self._row(school, "학사일정", f"{len(events)}개, 새로 {added}개, 빠짐 {removed}개" if wrote else f"{len(events)}개, 바뀐 것 없음")

    # 공지와 변경 감지: 결과는 PR로만 올라간다
    def review(self) -> None:
        state_path = self.auto_dir / "state.json"
        state = load_json(state_path, {"notices": {}, "pages": {}})
        for school, src in self.sources.items():
            for kind, url in src.get("notices", {}).items():
                if not url:
                    self._row(school, kind, "게시판 주소가 아직 없음")
                    continue
                self._board(school, src["name"], kind, url, state["notices"])
            for url in src.get("watch", []):
                self._watch(school, url, state["pages"])
        if state != load_json(state_path, None):
            save_json(state_path, state)
            self.changed.append(state_path)

    def _board(self, school: str, name: str, kind: str, url: str, state: dict) -> None:
        try:
            posts = parse_board(self.fetcher.html(url), url, self.today)
            if not posts:
                raise CollectError("글을 하나도 읽지 못함 (화면 구조가 바뀌었을 수 있음)")
        except CollectError as exc:
            self.failed += 1
            self._row(school, kind, f"실패: {exc}")
            return
        kept: list[dict] = state.get(f"{school}/{kind}", [])
        seen = {item["url"] for item in kept}
        fresh = [p for p in posts if p.url not in seen and (self.today - p.posted).days <= NOTICE_DAYS][:MAX_NOTICES]
        for post in fresh:
            body: list[str] = []
            if not PERSONAL.search(post.title):
                try:
                    body = notice_body(self.fetcher.html(post.url), post.title)
                except CollectError as exc:
                    print(f"  본문 실패 {post.url}: {exc}")
            kept.append({"url": post.url, "title": post.title, "posted": str(post.posted), "body": body})
        kept = sorted(kept, key=lambda n: (n["posted"], n["url"]), reverse=True)
        state[f"{school}/{kind}"] = kept[: MAX_NOTICES * 4]        # 자료에는 최근 글만, 기록은 더 길게
        if fresh:
            self._write(self.src_dir / f"{school}_{kind}_자동수집.txt",
                        notice_doc(name, kind, url, kept[:MAX_NOTICES], self.today))
        self._row(school, kind, f"새 글 {len(fresh)}개" + "".join(f"<br>[{_link_text(p.title)}]({p.url}) {p.posted}" for p in fresh))

    def _watch(self, school: str, url: str, pages: dict) -> None:
        try:
            resp = self.fetcher.get(url)
            if resp.content.startswith(b"%PDF"):
                lines = [hashlib.sha256(resp.content).hexdigest()]
            else:
                # 조회수처럼 날마다 바뀌는 숫자만 있는 줄은 비교에서 뺀다
                lines = [ln.text for ln in to_lines(decode(resp)) if re.search(r"[가-힣]{2}", ln.text) and "조회" not in ln.text]
                if not lines:
                    raise CollectError("읽을 글이 없음")
        except CollectError as exc:
            self.failed += 1
            self._row(school, f"출처 {url}", f"실패: {exc}")
            return
        now = [hashlib.sha256(t.encode()).hexdigest()[:12] for t in lines]
        before = pages.get(url)
        pages[url] = now
        if before is not None and before != now:
            added = [t for t, h in zip(lines, now) if h not in set(before)]
            self._row(school, f"출처 {url}", f"내용이 바뀜 (새 줄 {len(added)}개, 빠진 줄 {len(set(before) - set(now))}개)"
                      + "".join(f"<br>+ {t[:120]}" for t in added[:5]))

    # 진단: 접속되는지, 게시판 주소가 무엇인지 보고만 한다
    def probe(self) -> None:
        for school, src in self.sources.items():
            links: dict[str, str] = {}
            try:
                for ln in to_lines(self.fetcher.html(src["home"]), keep_menu=True):
                    for text, href in ln.links:
                        if re.search(r"학사.{0,4}(?:공지|일정|안내|력)|장학.{0,4}(?:공지|안내)|공지사항", text):
                            links.setdefault(urljoin(src["home"], href), text)
                self._row(school, "첫 화면", "접속됨" + "".join(f"<br>{t}: {u}" for u, t in list(links.items())[:15]))
            except CollectError as exc:
                self.failed += 1
                self._row(school, "첫 화면", f"실패: {exc}")
            boards = {u: k for k, u in src["notices"].items() if u} or {
                u: t for u, t in links.items() if re.search(r"(?:학사|장학).{0,3}공지$", t) and _domain(u) == _domain(src["home"])}
            for url, text in list(boards.items())[:4]:
                try:
                    posts = parse_board(self.fetcher.html(url), url, self.today)
                    self._row(school, f"게시판 {text}", f"글 {len(posts)}개 읽음 {url}" + "".join(f"<br>{p.posted} {p.title} {p.url}" for p in posts[:5]))
                    first = next((p for p in posts if not PERSONAL.search(p.title)), None)
                    if first:
                        body = notice_body(self.fetcher.html(first.url), first.title)
                        self._row(school, "본문 예", f"{len(body)}줄 " + "".join(f"<br>{t[:100]}" for t in body[:12]))
                except CollectError as exc:
                    self._row(school, f"게시판 {text}", f"실패: {exc} {url}")
            if src.get("schedule"):
                try:
                    events, problems = parse_schedule(self.fetcher.html(src["schedule"]), self.today)
                    why = check_schedule(events, problems, [], verified_events(school, self.src_dir), self.today)
                    self._row(school, "학사일정", f"{len(events)}개, " + ("검사 통과" if not why else "걸림: " + "; ".join(why))
                              + "".join(f"<br>{e.when()} {e.label}" for e in events[:60]))
                except CollectError as exc:
                    self.failed += 1
                    self._row(school, "학사일정", f"실패: {exc}")

    def markdown(self) -> str:
        return "\n".join([f"## 학사정보 자동 수집 결과 ({self.today})", "", "| 학교 | 항목 | 결과 |", "|---|---|---|", *self.report, ""])


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("mode", choices=["probe", "schedule", "review"])
    parser.add_argument("--report", type=Path, help="결과 표를 저장할 파일")
    parser.add_argument("--changed", type=Path, help="바뀐 자료 이름(확장자 없이)을 한 줄에 하나씩 저장할 파일")
    parser.add_argument("--accept", nargs="*", default=[], help="원본을 직접 확인해 검사 없이 반영할 학교 이름")
    parser.add_argument("--only", nargs="+", help="이 학교만 실행 (예: 대구가톨릭대 금오공대)")
    args = parser.parse_args()
    collector = Collector(Fetcher())
    if args.only:
        collector.sources = {k: v for k, v in collector.sources.items() if k in args.only}
    collector.accept = set(args.accept)
    getattr(collector, args.mode)()
    if args.report:
        args.report.write_text(collector.markdown(), encoding="utf-8")
    if args.changed:
        names = [p.stem for p in collector.changed if p.suffix == ".txt"]
        args.changed.write_text("".join(f"{n}\n" for n in names), encoding="utf-8")
    if not collector.sources:
        sys.exit("data/auto/sources.json 이 비어 있습니다.")


if __name__ == "__main__":
    main()
