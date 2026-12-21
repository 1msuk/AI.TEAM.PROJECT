"""관리자 계정: Render 환경변수에 등록한 팀원 계정으로 로그인하고, 서버가 서명한 쿠키로 확인한다.

로그인 유지
  - 3시간 동안 관리자 활동(관리자 화면 요청)이 없으면 자동 로그아웃 (IDLE_SECONDS)
  - 계속 활동해도 로그인한 지 8시간이 지나면 다시 로그인 (SESSION_SECONDS)

환경변수
  ADMIN_USERS   아이디:비밀번호해시 를 쉼표로 이어 적는다. 비어 있으면 관리자 기능이 꺼진다.
                예) wonseok:pbkdf2_sha256$200000$<salt>$<hash>,jaeyoon:pbkdf2_sha256$...
  ADMIN_SECRET  (선택) 쿠키 서명 키. 비우면 서버가 가진 다른 비밀 값(ADMIN_USERS·API 키 등)으로 만든다.

비밀번호 해시 만들기 (비밀번호는 어디에도 저장·전송되지 않는다)
  - 화면: 사이트 맨 아래 '관리자' → '계정 해시 만들기' (브라우저 안에서만 계산)
  - 터미널: python -m app.admin hash   (backend 폴더에서)
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import threading
import time

ALGO = "pbkdf2_sha256"
ITERATIONS = 200_000
SESSION_SECONDS = 8 * 60 * 60   # 로그인 후 최대 유지 시간
IDLE_SECONDS = 3 * 60 * 60      # 이 시간 동안 활동이 없으면 자동 로그아웃 (12-21)
COOKIE_NAME = "admin_session"
MAX_FAILS, FAIL_WINDOW = 5, 10 * 60   # 같은 IP에서 10분 동안 5번 틀리면 잠깐 막는다


def hash_password(password: str, *, salt: bytes | None = None, iterations: int = ITERATIONS) -> str:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations, dklen=32)
    return f"{ALGO}${iterations}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, iters, salt_hex, hash_hex = stored.split("$")
        if algo != ALGO:
            return False
        digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), int(iters), dklen=32)
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(digest.hex(), hash_hex.lower())


def parse_admin_users(raw: str | None) -> dict[str, str]:
    """'id:hash,id2:hash2' → {id: hash}. 형식이 틀린 항목은 건너뛴다."""
    users: dict[str, str] = {}
    for item in (raw or "").replace("\n", ",").split(","):
        if ":" not in item:
            continue
        name, _, stored = item.strip().partition(":")
        name, stored = name.strip(), stored.strip()
        if name and stored.startswith(ALGO + "$"):
            users[name] = stored
    return users


def session_secret(settings) -> bytes:
    """쿠키 서명 키. ADMIN_SECRET이 없으면 서버가 이미 가진 비밀 값들로 만든다 (계정·키가 바뀌면 로그인도 풀림)."""
    if getattr(settings, "admin_secret", None):
        return settings.admin_secret.encode("utf-8")
    material = "|".join(str(getattr(settings, k, "") or "") for k in
                        ("admin_users", "gemini_api_key", "anthropic_api_key", "database_url"))
    if material.strip("|") == (getattr(settings, "admin_users", "") or ""):
        # 다른 비밀 값이 하나도 없으면(로컬 개발) 실행할 때마다 새 키 → 서버를 다시 켜면 다시 로그인
        material += "|" + _PROCESS_SECRET
    return hashlib.sha256(("haksatalk-admin|" + material).encode("utf-8")).digest()


_PROCESS_SECRET = secrets.token_hex(32)


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def make_token(user: str, secret: bytes, *, now: float | None = None, ttl: int = SESSION_SECONDS,
               exp: int | None = None) -> str:
    """로그인 쿠키 값. exp = 최대 유지 기한, act = 마지막 활동 시각. exp를 주면 기한은 그대로 두고 활동 시각만 새로 쓴다."""
    now = now or time.time()
    data = {"u": user, "exp": int(exp if exp is not None else now + ttl), "act": int(now)}
    payload = _b64(json.dumps(data).encode("utf-8"))
    sig = _b64(hmac.new(secret, payload.encode("ascii"), hashlib.sha256).digest())
    return f"{payload}.{sig}"


def read_session(token: str | None, secret: bytes, users: dict[str, str], *,
                 now: float | None = None, idle: int = IDLE_SECONDS) -> dict | None:
    """서명이 맞고, 8시간 기한이 남았고, 3시간 안에 활동했고, 아직 등록된 계정이면 {u, exp, act}를 돌려준다."""
    if not token or "." not in token:
        return None
    payload, sig = token.rsplit(".", 1)
    expected = _b64(hmac.new(secret, payload.encode("ascii"), hashlib.sha256).digest())
    if not hmac.compare_digest(sig, expected):
        return None
    try:
        data = json.loads(_unb64(payload))
    except (ValueError, TypeError):
        return None
    now = now or time.time()
    exp = int(data.get("exp", 0))
    act = int(data.get("act", exp - SESSION_SECONDS))   # 예전 쿠키에는 act가 없다 → 로그인 시각으로 본다
    if exp < now or now - act > idle or data.get("u") not in users:
        return None
    return {"u": data["u"], "exp": exp, "act": act}


def read_token(token: str | None, secret: bytes, users: dict[str, str], *, now: float | None = None) -> str | None:
    """read_session의 아이디만 돌려준다."""
    session = read_session(token, secret, users, now=now)
    return session["u"] if session else None


class LoginLimiter:
    """로그인 실패를 IP별로 세어 비밀번호 대입을 늦춘다 (서버 메모리, 재시작하면 초기화)."""

    def __init__(self) -> None:
        self._fails: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def blocked(self, ip: str | None) -> bool:
        now = time.time()
        with self._lock:
            recent = [t for t in self._fails.get(ip or "-", []) if now - t < FAIL_WINDOW]
            self._fails[ip or "-"] = recent
            return len(recent) >= MAX_FAILS

    def fail(self, ip: str | None) -> None:
        with self._lock:
            self._fails.setdefault(ip or "-", []).append(time.time())

    def reset(self, ip: str | None) -> None:
        with self._lock:
            self._fails.pop(ip or "-", None)


if __name__ == "__main__":   # python -m app.admin hash
    import getpass
    import sys

    if sys.argv[1:] != ["hash"]:
        print("사용법: python -m app.admin hash")
        raise SystemExit(1)
    name = input("관리자 아이디(영문·숫자): ").strip()
    pw = getpass.getpass("비밀번호(화면에 안 보임): ")
    if len(pw) < 8 or pw != getpass.getpass("한 번 더: "):
        print("비밀번호가 8자보다 짧거나 두 번 입력한 값이 달라요.")
        raise SystemExit(1)
    print("\nRender 환경변수 ADMIN_USERS 에 넣을 값 (여러 명이면 쉼표로 이어 붙이기):")
    print(f"{name}:{hash_password(pw)}")
