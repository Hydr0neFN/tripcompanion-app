# -*- coding: utf-8 -*-
"""tripcompanion — a phone-first trip timeline (FastAPI + SQLite, no build step)."""
import base64
import datetime
import hashlib
import hmac
import html
import json
import logging
import os
import pathlib
import re
import secrets
import subprocess
import tempfile
import threading
import time
import urllib.parse
import uuid
from urllib.parse import quote
from zoneinfo import ZoneInfo

from fastapi import Body, FastAPI, File, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import db, links, live, mcp, mcpoauth
from .schema import CATEGORIES, tz_badge, tz_display, valid_tz

log = logging.getLogger("tripcompanion")

# 本機／Pi 上放的是真實行程（app/seed_local.py，不進 repo）；
# repo 裡只有合成的示範資料。有真的就用真的。
try:
    from . import seed_local as seed
except ImportError:
    from . import seed

BASE = pathlib.Path(__file__).resolve().parent
# 時間軸釘在旅程的時區，不看裝置時區。改成你自己的目的地。
TRIP_TZ_NAME = os.environ.get("TRIPCOMPANION_TZ", "Europe/Madrid")
TRIP_TZ = ZoneInfo(TRIP_TZ_NAME)
# 顯示在頁首的旅程名稱。刻意不寫死 —— 真實的旅程名屬於部署，不屬於原始碼。
TRIP_TITLE = os.environ.get("TRIPCOMPANION_TITLE", "旅程夥伴")

DEFAULT_TITLE = "旅程夥伴"
EDIT_PIN = os.environ.get("TRIPCOMPANION_PIN", "")
# Digit-only PINs get the phone-style keypad sized to this; anything else falls back to a plain
# text field. Length only — never the value.
PIN_LEN = len(EDIT_PIN) if EDIT_PIN.isdigit() and 4 <= len(EDIT_PIN) <= 8 else 0
# The trip runs 12/20-1/4 and the app is installed weeks earlier, so a login must outlive the wait.
# /api/state re-issues the cookie about once a day (sliding), so a phone in regular use never expires.
SESSION_DAYS = 100
COOKIE = "tc_session"
MAX_UPLOAD = 10 * 1024 * 1024
ALLOWED_EXT = {".pdf": "application/pdf", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
               ".png": "image/png"}
MAGIC = {b"%PDF": "application/pdf", b"\xff\xd8\xff": "image/jpeg", b"\x89PNG": "image/png"}
WEEKDAY_ZH = ["週一", "週二", "週三", "週四", "週五", "週六", "週日"]

app = FastAPI(title="tripcompanion", docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")
templates = Jinja2Templates(directory=BASE / "templates")


def _static_version() -> str:
    h = hashlib.md5()
    for p in sorted((BASE / "static").glob("*")):
        h.update(p.read_bytes())
    return h.hexdigest()[:8]


templates.env.globals["static_v"] = _static_version()
templates.env.globals["trip_title"] = TRIP_TITLE

_SESSION_KEY = b""               # set at startup, see _load_session_key()


def _load_session_key() -> bytes:
    """Random per-install secret (data/session.key) mixed with the PIN: sessions survive a
    restart or redeploy, and changing the PIN signs every device out."""
    path = db.DATA_DIR / "session.key"
    if not path.exists():
        path.write_bytes(secrets.token_bytes(32))
        path.chmod(0o600)
    return hashlib.sha256(path.read_bytes() + EDIT_PIN.encode()).digest()


_PIN_FAILS: dict[str, list[float]] = {}
_GLOBAL_FAILS: list[float] = []
MAX_FAILS_PER_IP = 10
MAX_FAILS_GLOBAL = 400         # backstop for spoofed X-Forwarded-For; deliberately far
                               # above MAX_FAILS_PER_IP so one attacker cannot lock every editor out

DEFAULT_PUBLIC_HOST = "trip.hydr0negnetwork.de"
OWNER_FORBIDDEN_MSG = "只有行程管理者可以直接修改，請用「建議修改」"
MCP_PATHS = frozenset({
    "/mcp",
    "/.well-known/oauth-protected-resource",
    "/.well-known/oauth-protected-resource/mcp",
    "/.well-known/oauth-authorization-server",
    "/.well-known/oauth-authorization-server/mcp",
    "/oauth/register",
    "/oauth/authorize",
    "/oauth/token",
})
AUTHZ_FIELDS = ("response_type", "client_id", "redirect_uri", "code_challenge",
                "code_challenge_method", "state", "scope", "resource")
EVENT_COLS = (
    "title", "category", "start_at", "end_at", "tz", "city", "location", "code",
    "warning", "notes", "hint", "eve", "leave_at", "travel_note",
    "arrival_place", "platform", "service_no", "leg",
)

oauth = mcpoauth.Store(lambda: db.DATA_DIR / "mcpoauth.json")
_register_throttle = mcpoauth.SlidingThrottle(limit=10, window_seconds=3600, global_limit=400)
_authz_fail_throttle = mcpoauth.SlidingThrottle(limit=10, window_seconds=600, global_limit=400)
_token_throttle = mcpoauth.SlidingThrottle(limit=20, window_seconds=600, global_limit=400)


def _strip_host_port(raw: str) -> str:
    raw = (raw or "").strip().lower()
    if raw.startswith("["):
        end = raw.find("]")
        return (raw[1:end] if end != -1 else raw).rstrip(".")
    return raw.split(":", 1)[0].rstrip(".")


def mcp_host() -> str:
    return _strip_host_port(os.environ.get("TRIPCOMPANION_MCP_HOST", ""))


def public_host() -> str:
    return _strip_host_port(os.environ.get("TRIPCOMPANION_PUBLIC_HOST", "")) or DEFAULT_PUBLIC_HOST


def _req_host(request: Request) -> str:
    return _strip_host_port(request.headers.get("host", ""))


def is_mcp_request(request: Request) -> bool:
    if request.scope.get("tc_link"):      # Host is client-chosen; the funnel never serves MCP
        return False
    mhost = mcp_host()
    return bool(mhost and _req_host(request) == mhost)


def mcp_base() -> str:
    return f"https://{mcp_host()}"


def mcp_resource() -> str:
    return f"{mcp_base()}/mcp"


@app.middleware("http")
async def host_and_cache_middleware(request: Request, call_next):
    path = request.url.path
    is_mcp_path = path in MCP_PATHS
    if is_mcp_request(request):
        if not is_mcp_path:
            return jresp({"error": "not found"}, 404)
    elif is_mcp_path:
        return jresp({"error": "not found"}, 404)
    resp = await call_next(request)
    if path.startswith("/static/"):
        resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    return resp


# ------------------------------------------------------------- funnel entrance
# Second public entrance, for networks that drop Cloudflare's IPs (Spanish ISPs during football):
# Tailscale Funnel on the host, proxying to http://127.0.0.1:<port>/_link (deploy/funnel.md).
# No passkey gate there, so only an invite link signs a device in: no PIN, no gate header, no MCP.
# The mode comes from the path prefix that Funnel adds, never from Host, which the client chooses.
LINK_PREFIX = "/_link"
LINK_COOKIE = "tc_link"


class LinkEntrance:
    def __init__(self, inner):
        self.inner = inner

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            path = scope["path"]
            prefixed = path == LINK_PREFIX or path.startswith(LINK_PREFIX + "/")
            # second net: a funnel configured without the prefix must still not offer the PIN
            if prefixed or any(k == b"tailscale-funnel-request" for k, _ in scope["headers"]):
                scope = dict(scope, tc_link=True)
                if prefixed:
                    path = path[len(LINK_PREFIX):] or "/"
                    scope.update(path=path, raw_path=path.encode())
        await self.inner(scope, receive, send)


app.add_middleware(LinkEntrance)       # added last = outermost: runs before every path check


def is_link_request(request: Request) -> bool:
    return bool(request.scope.get("tc_link"))


def link_user(request: Request) -> str | None:
    """Label of the live invite behind this device's cookie ('<exp>.<link id>.<hmac>')."""
    parts = request.cookies.get(LINK_COOKIE, "").split(".")
    if len(parts) != 3:
        return None
    exp, link_id, sig = parts
    if not exp.isdigit() or int(exp) < time.time():
        return None
    if not hmac.compare_digest(sig.encode(), _sign(f"link:{link_id}:{exp}").encode()):
        return None
    entry = links.get(link_id)
    return entry["label"] if entry else None


def named_user(request: Request) -> str | None:
    """Who this is by name: the invite on the funnel entrance, else the passkey gate."""
    return link_user(request) if is_link_request(request) else gate_user(request)


@app.post("/api/join")
def join(request: Request, payload: dict = Body(...)):
    if not is_link_request(request):
        return jresp({"error": "not found"}, 404)
    link_id = links.find(str(payload.get("token", "")))
    if link_id is None:
        return jresp({"error": "邀請連結無效或已過期"}, 403)
    exp = str(links.get(link_id)["exp"])
    resp = jresp({"authed": True})
    resp.set_cookie(LINK_COOKIE, f"{exp}.{link_id}.{_sign(f'link:{link_id}:{exp}')}",
                    max_age=max(0, int(exp) - int(time.time())), httponly=True, samesite="lax",
                    path="/", secure=request.url.scheme == "https")
    return resp


@app.on_event("startup")
def startup() -> None:
    if not EDIT_PIN or EDIT_PIN == "CHANGEME":
        raise RuntimeError(
            "TRIPCOMPANION_PIN is unset or still the template value. Refusing to start — "
            "set a real PIN in the EnvironmentFile (see deploy/tripcompanion.service) or your shell."
        )
    if not owner_labels():
        log.warning(
            "TRIPCOMPANION_OWNER_LABELS is unset or empty; every authenticated user has owner privileges."
        )
    db.init()
    global _SESSION_KEY
    _SESSION_KEY = _load_session_key()
    con = db.connect()
    try:
        if con.execute("SELECT COUNT(*) c FROM events").fetchone()["c"] == 0:
            n = seed.seed(con)
            print(f"[tripcompanion] seeded {n} events")
        db.bump_rev(con)
        con.commit()
    finally:
        con.close()
    live.start(_live_events, TRIP_TZ)      # no-op when TC_LIVE=0


@app.on_event("shutdown")
def shutdown() -> None:
    live.stop()


def _live_events() -> list[dict]:
    con = db.connect()
    try:
        return load_events(con)
    finally:
        con.close()


# --------------------------------------------------------------------- helpers

def jresp(data, status_code: int = 200) -> JSONResponse:
    return JSONResponse(data, status_code=status_code, headers={"Cache-Control": "no-store"})


def client_ip(request: Request) -> str:
    """cloudflared sets cf-connecting-ip itself; XFF is caller-controlled, so it is a
    hint for logging only and never the sole basis for a limit (see _GLOBAL_FAILS)."""
    return (
        request.headers.get("cf-connecting-ip")
        or request.headers.get("x-forwarded-for", "").split(",")[0].strip()
        or (request.client.host if request.client else "?")
    )


def tzinfo(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except Exception:
        return TRIP_TZ


def parse_local(s: str, tz: str) -> datetime.datetime | None:
    """'YYYY-MM-DDTHH:MM' in the given zone -> aware datetime."""
    if not s:
        return None
    s = s.strip().replace(" ", "T")[:16]
    try:
        return datetime.datetime.strptime(s, "%Y-%m-%dT%H:%M").replace(tzinfo=tzinfo(tz))
    except ValueError:
        return None


def now_madrid(request: Request) -> datetime.datetime:
    """Trip clock.  ?debug_now=<ISO> time-travels, only when TC_DEBUG_NOW=1."""
    raw = request.query_params.get("debug_now") if os.environ.get("TC_DEBUG_NOW") == "1" else None
    if raw:
        try:
            dt = datetime.datetime.fromisoformat(raw.strip())
            return dt if dt.tzinfo else dt.replace(tzinfo=TRIP_TZ)
        except ValueError:
            pass
    return datetime.datetime.now(TRIP_TZ)


def day_label(d: datetime.date) -> str:
    return f"{d.month}/{d.day} {WEEKDAY_ZH[d.weekday()]}"


def event_json(row, attachments: list) -> dict:
    tz = row["tz"] or "Europe/Madrid"
    start = parse_local(row["start_at"], tz)
    end = parse_local(row["end_at"] or "", tz)
    hhmm = start.strftime("%H:%M")
    time_label = hhmm if not end else f"{hhmm} – {end.strftime('%H:%M')}"
    return {
        "id": row["id"],
        "title": row["title"],
        "category": row["category"],
        "city": row["city"],
        "location": row["location"],
        "code": row["code"],
        "warning": row["warning"],
        "notes": row["notes"],
        "hint": row["hint"],
        "eve": row["eve"],
        "leave_at": row["leave_at"],
        "travel_note": row["travel_note"],
        "arrival_place": row["arrival_place"],
        "platform": row["platform"],
        "service_no": row["service_no"],
        "leg": row["leg"],
        "tz": tz,
        "tz_label": tz_badge(tz, TRIP_TZ_NAME),
        "start_at": row["start_at"],
        "end_at": row["end_at"] or "",
        "start_ts": int(start.timestamp()),
        "end_ts": int(end.timestamp()) if end else None,
        "day_key": start.date().isoformat(),
        "day_label": day_label(start.date()),
        "time_label": time_label,
        "position": row["position"],
        "attachments": attachments,
    }


def load_events(con) -> list[dict]:
    atts: dict[int, list] = {}
    for a in con.execute("SELECT * FROM attachments ORDER BY id").fetchall():
        atts.setdefault(a["event_id"], []).append({
            "id": a["id"], "name": a["orig_name"], "mime": a["mime"],
            "url": file_url(a["stored_name"]),
            "size": a["size"], "is_image": a["mime"].startswith("image/"),
        })
    rows = con.execute("SELECT * FROM events").fetchall()
    out = [event_json(r, atts.get(r["id"], [])) for r in rows]
    out.sort(key=lambda e: (e["start_ts"], e["position"], e["id"]))
    return out


# ------------------------------------------------------------------------ auth

def _sign(exp: str) -> str:
    return hmac.new(_SESSION_KEY, exp.encode(), hashlib.sha256).hexdigest()


def issue_session(request: Request, resp) -> None:
    exp = str(int(time.time()) + SESSION_DAYS * 86400)
    resp.set_cookie(COOKIE, f"{exp}.{_sign(exp)}", max_age=SESSION_DAYS * 86400, httponly=True,
                    samesite="lax", path="/", secure=request.url.scheme == "https")


def renew_session(request: Request, resp) -> None:
    """Sliding expiry: called only for an already-authenticated request."""
    exp = request.cookies.get(COOKIE, "").partition(".")[0]
    if exp.isdigit() and int(exp) - time.time() < (SESSION_DAYS - 1) * 86400:
        issue_session(request, resp)


GATE_SITE = "trip"
GATE_SKEW_SEC = 300
GATE_LABEL_MAX = 40
_GATE_B64_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_GATE_TS_RE = re.compile(r"[0-9]{1,12}", re.ASCII)
_GATE_SIG_RE = re.compile(r"[0-9a-f]{64}", re.ASCII)


def _load_gate_key() -> bytes:
    """Load the hex HMAC key for X-HGN-Gate from TRIPCOMPANION_GATE_KEY_FILE or TRIPCOMPANION_GATE_KEY."""
    raw = ""
    key_file = os.environ.get("TRIPCOMPANION_GATE_KEY_FILE", "").strip()
    if key_file:
        try:
            lines = pathlib.Path(key_file).read_text(encoding="utf-8").splitlines()
            raw = lines[0].strip() if lines else ""
        except OSError:
            return b""
    else:
        raw = os.environ.get("TRIPCOMPANION_GATE_KEY", "").strip()
    if not raw:
        return b""
    try:
        return bytes.fromhex(raw)
    except ValueError:
        return b""


def _decode_gate_label(b64_label: str) -> str | None:
    if not _GATE_B64_RE.fullmatch(b64_label):
        return None
    try:
        padded = b64_label + "=" * (-len(b64_label) % 4)
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
        if base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii") != b64_label:
            return None
        label = raw.decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return None
    if not label or len(label) > GATE_LABEL_MAX:
        return None
    return label


def gate_user(request: Request) -> str | None:
    """Verify X-HGN-Gate signed by hgn-gate; return display label or None."""
    if is_mcp_request(request) or is_link_request(request):
        return None
    key = _load_gate_key()
    if not key:
        return None
    raw = request.headers.get("x-hgn-gate", "").strip()
    if not raw:
        return None
    parts = raw.split(".")
    if len(parts) != 5:
        return None
    ver, ts_str, site, b64_label, sig = parts
    if ver != "v1" or site != GATE_SITE:
        return None
    if not _GATE_TS_RE.fullmatch(ts_str) or not _GATE_SIG_RE.fullmatch(sig):
        return None
    if abs(time.time() - int(ts_str)) > GATE_SKEW_SEC:
        return None
    if not _GATE_B64_RE.fullmatch(b64_label):
        return None
    payload = f"{ver}.{ts_str}.{site}.{b64_label}".encode("ascii")
    expected = hmac.new(key, payload, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return None
    return _decode_gate_label(b64_label)


def cookie_authed(request: Request) -> bool:
    """Cookie = '<expiry epoch>.<hmac>'. Stateless, so sessions survive a restart or redeploy —
    the PIN now gates viewing too, and a restart must not lock the whole family out mid-trip."""
    if is_mcp_request(request) or is_link_request(request):
        return False
    exp, _, sig = request.cookies.get(COOKIE, "").partition(".")
    if not exp.isdigit() or int(exp) < time.time():
        return False
    return hmac.compare_digest(sig, _sign(exp))


def is_authed(request: Request) -> bool:
    return named_user(request) is not None or cookie_authed(request)


FILE_LINK_DAYS = 2


def _file_sig(stored: str, exp: str) -> str:
    return _sign(f"file:{stored}:{exp}")


def file_url(stored: str) -> str:
    """Ticket links carry their own short-lived signature: iOS home-screen apps open them in a
    browser context without the app's cookie, so the cookie alone cannot gate them, yet a leaked
    or history link must stop working. Expiry is bucketed by day so the URL (and the render key)
    stays stable across the 30 s poll; valid 1-2 days, and a PIN change kills every link."""
    exp = str((int(time.time()) // 86400 + FILE_LINK_DAYS) * 86400)
    return f"/files/{stored}?e={exp}&s={_file_sig(stored, exp)}"


def file_link_ok(stored: str, exp: str, sig: str) -> bool:
    if not exp.isdigit() or int(exp) < time.time():
        return False
    return hmac.compare_digest(sig, _file_sig(stored, exp))


def owner_labels() -> set[str]:
    raw = os.environ.get("TRIPCOMPANION_OWNER_LABELS", "")
    return {s.strip() for s in raw.split(",") if s.strip()}


def is_owner(request: Request) -> bool:
    user = named_user(request)
    if is_link_request(request):      # invites fail closed: no owner list, no owner
        return user in owner_labels()
    if user is not None:
        owners = owner_labels()
        return True if not owners else (user in owners)
    return cookie_authed(request)


def actor_label(request: Request) -> str:
    user = named_user(request)
    return user if user is not None else "PIN"


def need_editor(request: Request):
    return None if is_authed(request) else jresp({"error": "需要 PIN"}, 401)


def need_owner(request: Request):
    if not is_authed(request):
        return jresp({"error": "需要 PIN"}, 401)
    if not is_owner(request):
        return jresp({"error": OWNER_FORBIDDEN_MSG}, 403)
    return None


def pin_rate_limited(ip: str) -> bool:
    cutoff = time.time() - 600
    _GLOBAL_FAILS[:] = [t for t in _GLOBAL_FAILS if t > cutoff]
    for key in [k for k, v in _PIN_FAILS.items() if not [t for t in v if t > cutoff]]:
        _PIN_FAILS.pop(key, None)          # keep the dict from growing without bound
    tries = [t for t in _PIN_FAILS.get(ip, []) if t > cutoff]
    if tries:
        _PIN_FAILS[ip] = tries
    # 全站計數只用來擋「大量來源同時猛試」的極端情況，門檻拉得比單一 IP 高很多。
    # 不能讓任何人送幾十次錯誤 PIN 就把所有編輯者鎖死十分鐘 —— 那是免費的阻斷服務。
    return len(tries) >= MAX_FAILS_PER_IP or len(_GLOBAL_FAILS) >= MAX_FAILS_GLOBAL


def record_pin_fail(ip: str) -> None:
    now = time.time()
    _PIN_FAILS.setdefault(ip, []).append(now)
    _GLOBAL_FAILS.append(now)


@app.get("/api/auth")
def auth_state(request: Request):
    user = named_user(request)
    if user is not None:
        return jresp({
            "authed": True, "gate": True, "user": user, "pin_len": PIN_LEN,
            "owner": is_owner(request),
        })
    authed = cookie_authed(request)
    if authed:
        return jresp({"authed": True, "pin_len": PIN_LEN, "owner": True})
    return jresp({"authed": False, "pin_len": PIN_LEN})


@app.post("/api/auth")
def auth_login(request: Request, payload: dict = Body(...)):
    if is_link_request(request):
        return jresp({"error": "not found"}, 404)
    ip = client_ip(request)
    if pin_rate_limited(ip):
        return jresp({"error": "嘗試太多次，請十分鐘後再試"}, 429)
    if not secrets.compare_digest(str(payload.get("pin", "")), EDIT_PIN):
        record_pin_fail(ip)
        return jresp({"error": "PIN 碼不對"}, 401)
    resp = jresp({"authed": True})
    issue_session(request, resp)
    return resp


@app.post("/api/auth/logout")
def auth_logout(request: Request):
    """Clears this device's cookie. Stateless tokens cannot be revoked one by one — changing the
    PIN is what signs every device out."""
    resp = jresp({"authed": False})
    resp.delete_cookie(COOKIE, path="/")
    resp.delete_cookie(LINK_COOKIE, path="/")
    return resp


# ----------------------------------------------------------------------- state

def _pending_proposals_count(con) -> int:
    return int(con.execute("SELECT COUNT(*) c FROM proposals WHERE status='pending'").fetchone()["c"])


def load_guide(con) -> list[dict]:
    return [dict(r) for r in con.execute(
        "SELECT key, grp, title, position, body, updated_at FROM guide_sections "
        "ORDER BY position, key").fetchall()]


def build_state(now: datetime.datetime) -> dict:
    con = db.connect()
    try:
        events = load_events(con)
        prep = load_prep(con)
        guide = load_guide(con)
        rev = db.get_rev(con)
    finally:
        con.close()
    used = sorted({e["tz"] for e in events} | {TRIP_TZ_NAME})
    return {
        "trip_tz": TRIP_TZ_NAME,
        "clock_label": tz_display(TRIP_TZ_NAME) + "時間",
        "tz_choices": [{"tz": z, "label": tz_display(z)} for z in used],
        "now_ts": int(now.timestamp()),
        "now_label": now.strftime("%m/%d %H:%M"),
        "now_day": day_label(now.date()),
        "rev": rev,
        "title": TRIP_TITLE,
        "events": events,
        "night_prep": prep,
        "guide": guide,
        "live": live.snapshot(),
    }


@app.get("/api/state")
def api_state(request: Request):
    user = named_user(request)
    if user is None and not cookie_authed(request):
        return jresp({"error": "需要 PIN", "pin_len": PIN_LEN}, 401)
    now = now_madrid(request)
    state = build_state(now)
    if is_owner(request):
        con = db.connect()
        try:
            state["pending_proposals"] = _pending_proposals_count(con)
        finally:
            con.close()
    resp = jresp(state)
    if user is None:
        renew_session(request, resp)
    return resp


# ---------------------------------------------------------------------- events

GUIDE_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")


@app.put("/api/guide/{key}")
def put_guide(request: Request, key: str, payload: dict = Body(...)):
    """Upsert one overview guide section (non-event content of the 總覽)."""
    if (err := need_owner(request)):
        return err
    if not GUIDE_KEY_RE.match(key):
        return jresp({"error": "key 只能用英數字、底線、連字號（最多 40 字）"}, 400)
    title = (payload.get("title") or "").strip()[:80]
    if not title:
        return jresp({"error": "標題不能空白"}, 400)
    try:
        position = int(payload.get("position") or 0)
    except (TypeError, ValueError):
        return jresp({"error": "position 要是整數"}, 400)
    grp = (payload.get("grp") or "").strip()[:40]
    body = (payload.get("body") or "").replace("\r\n", "\n").strip()[:20000]
    con = db.connect()
    try:
        con.execute(
            "INSERT INTO guide_sections(key,grp,title,position,body,updated_at) "
            "VALUES(?,?,?,?,?,datetime('now')) "
            "ON CONFLICT(key) DO UPDATE SET grp=excluded.grp, title=excluded.title, "
            "position=excluded.position, body=excluded.body, updated_at=excluded.updated_at",
            (key, grp, title, position, body),
        )
        db.bump_rev(con)
        con.commit()
        return jresp({"ok": True})
    finally:
        con.close()


@app.delete("/api/guide/{key}")
def delete_guide(request: Request, key: str):
    if (err := need_owner(request)):
        return err
    con = db.connect()
    try:
        if con.execute("DELETE FROM guide_sections WHERE key=?", (key,)).rowcount == 0:
            return jresp({"error": "找不到這個段落"}, 404)
        db.bump_rev(con)
        con.commit()
        return jresp({"ok": True})
    finally:
        con.close()


OPTIONAL_TEXT = ("hint", "eve")
LEGS = ("", "depart", "arrive")
LEAVE_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def clean_event(p: dict) -> tuple[dict | None, str]:
    title = (p.get("title") or "").strip()
    if not title:
        return None, "標題不能空白"
    tz = (p.get("tz") or TRIP_TZ_NAME).strip()
    if not valid_tz(tz):
        return None, "時區不存在"
    start = (p.get("start_at") or "").strip().replace(" ", "T")[:16]
    if not parse_local(start, tz):
        return None, "開始時間格式要是 YYYY-MM-DDTHH:MM"
    end = (p.get("end_at") or "").strip().replace(" ", "T")[:16]
    if end and not parse_local(end, tz):
        return None, "結束時間格式不對"
    if end and parse_local(end, tz) < parse_local(start, tz):
        return None, "結束時間早於開始時間"
    cat = (p.get("category") or "sight").strip()
    if cat not in CATEGORIES:
        cat = "sight"
    data = {
        "title": title[:200], "category": cat, "start_at": start, "end_at": end, "tz": tz,
        "city": (p.get("city") or "").strip()[:80],
        "location": (p.get("location") or "").strip()[:200],
        "code": (p.get("code") or "").strip()[:80],
        "warning": (p.get("warning") or "").strip()[:1000],
        "notes": (p.get("notes") or "").strip()[:4000],
    }
    # Added later: only written when the client sends them, so an older client (a phone still
    # running cached JS) saving an event does not blank them.
    for k in OPTIONAL_TEXT:
        if k in p:
            data[k] = (p.get(k) or "").replace("\r\n", "\n").strip()[:4000]
    if "leave_at" in p:
        leave = (p.get("leave_at") or "").strip()
        if leave and not LEAVE_RE.match(leave):
            return None, "出門時間格式要是 HH:MM"
        data["leave_at"] = leave
    if "travel_note" in p:
        data["travel_note"] = " ".join((p.get("travel_note") or "").split())[:60]
    # 交通段欄位：同樣只在客戶端有送才寫
    for k, n in (("arrival_place", 120), ("platform", 40), ("service_no", 40)):
        if k in p:
            data[k] = " ".join((p.get(k) or "").split())[:n]
    if "leg" in p:
        leg = (p.get("leg") or "").strip()
        data["leg"] = leg if leg in LEGS else ""
    return data, ""


def _insert_event(con, data: dict) -> int:
    pos = con.execute("SELECT COALESCE(MAX(position),0)+1 p FROM events").fetchone()["p"]
    cur = con.execute(
        "INSERT INTO events(title,category,start_at,end_at,tz,city,location,code,"
        "warning,notes,hint,eve,leave_at,travel_note,arrival_place,platform,service_no,leg,position) "
        "VALUES(:title,:category,:start_at,:end_at,:tz,"
        ":city,:location,:code,:warning,:notes,:hint,:eve,:leave_at,:travel_note,"
        ":arrival_place,:platform,:service_no,:leg,:position)",
        {"hint": "", "eve": "", "leave_at": "", "travel_note": "", "arrival_place": "", "platform": "",
         "service_no": "", "leg": "", **data, "position": pos},
    )
    return cur.lastrowid


def _update_event(con, event_id: int, data: dict) -> int:
    sets = ", ".join(f"{k}=:{k}" for k in data)     # keys come from clean_event only
    cur = con.execute(
        f"UPDATE events SET {sets}, updated_at=datetime('now') WHERE id=:id",
        {**data, "id": event_id},
    )
    return cur.rowcount


@app.post("/api/events")
def create_event(request: Request, payload: dict = Body(...)):
    if (err := need_owner(request)):
        return err
    data, msg = clean_event(payload)
    if not data:
        return jresp({"error": msg}, 400)
    con = db.connect()
    try:
        eid = _insert_event(con, data)
        db.bump_rev(con)
        con.commit()
        return jresp({"id": eid})
    finally:
        con.close()


@app.put("/api/events/{event_id}")
def update_event(request: Request, event_id: int, payload: dict = Body(...)):
    if (err := need_owner(request)):
        return err
    data, msg = clean_event(payload)
    if not data:
        return jresp({"error": msg}, 400)
    con = db.connect()
    try:
        if _update_event(con, event_id, data) == 0:
            return jresp({"error": "找不到這個事件"}, 404)
        db.bump_rev(con)
        con.commit()
        return jresp({"ok": True})
    finally:
        con.close()


@app.delete("/api/events/{event_id}")
def delete_event(request: Request, event_id: int):
    if (err := need_owner(request)):
        return err
    con = db.connect()
    try:
        stored = [r["stored_name"] for r in con.execute(
            "SELECT stored_name FROM attachments WHERE event_id=?", (event_id,)).fetchall()]
        cur = con.execute("DELETE FROM events WHERE id=?", (event_id,))
        if cur.rowcount == 0:
            return jresp({"error": "找不到這個事件"}, 404)
        db.bump_rev(con)
        con.commit()
    finally:
        con.close()
    for name in stored:
        (db.ATTACH_DIR / name).unlink(missing_ok=True)
    return jresp({"ok": True})


@app.post("/api/events/reorder")
def reorder_events(request: Request, payload: dict = Body(...)):
    """ids in the wanted order; they must all share the same start_at + tz."""
    if (err := need_owner(request)):
        return err
    ids = [int(i) for i in payload.get("ids", [])][:50]
    if len(ids) < 2:
        return jresp({"error": "至少要兩個事件"}, 400)
    con = db.connect()
    try:
        marks = ",".join("?" * len(ids))
        rows = con.execute(
            f"SELECT id, start_at, tz, position FROM events WHERE id IN ({marks})", ids
        ).fetchall()
        if len(rows) != len(ids):
            return jresp({"error": "有事件不存在"}, 404)
        if len({(r["start_at"], r["tz"]) for r in rows}) != 1:
            return jresp({"error": "只有同一個開始時間的事件可以調整先後"}, 400)
        slots = sorted(r["position"] for r in rows)
        if len(set(slots)) != len(slots):        # ties would make the swap a no-op
            slots = list(range(slots[0], slots[0] + len(slots)))
        for pos, eid in zip(slots, ids):
            con.execute("UPDATE events SET position=? WHERE id=?", (pos, eid))
        db.bump_rev(con)
        con.commit()
        return jresp({"ok": True})
    finally:
        con.close()


# ------------------------------------------------------------------ night prep
# Things to do before bed, authored per date (never derived from event text). The evening view
# shows the ones whose target_date is the evening that just started. is_done is shared state.

TIME_RE = re.compile(r"^([01][0-9]|2[0-3]):[0-5][0-9]$")


def as_position(v):
    """An int 0..9999 (bool excluded), else None."""
    if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= 9999:
        return None
    return v


def as_bool(v):
    """True/False for real booleans, 0/1, and the strings 'true'/'false'/'1'/'0'; None for anything else.
    Plain truthiness read the string "false" as True."""
    if isinstance(v, bool):
        return v
    if isinstance(v, int) and v in (0, 1):
        return bool(v)
    if isinstance(v, str) and v.strip().lower() in ("true", "false", "1", "0"):
        return v.strip().lower() in ("true", "1")
    return None


def prep_json(r) -> dict:
    return {
        "id": r["id"], "target_date": r["target_date"], "title": r["title"],
        "alarm_time": r["alarm_time"], "due_time": r["due_time"],
        "is_done": bool(r["is_done"]), "linked_event_id": r["linked_event_id"],
        "position": r["position"],
    }


def load_prep(con) -> list[dict]:
    rows = con.execute("SELECT * FROM night_prep ORDER BY target_date, position, id").fetchall()
    return [prep_json(r) for r in rows]


def clean_prep(p: dict) -> tuple[dict | None, str]:
    title = (p.get("title") or "").strip()
    if not title:
        return None, "標題不能空白"
    day = (p.get("target_date") or "").strip()
    try:
        datetime.date.fromisoformat(day)
    except ValueError:
        return None, "日期格式要是 YYYY-MM-DD"
    alarm = (p.get("alarm_time") or "").strip()
    due = (p.get("due_time") or "").strip()
    if (alarm and not TIME_RE.match(alarm)) or (due and not TIME_RE.match(due)):
        return None, "時間格式要是 HH:MM"
    linked = p.get("linked_event_id")
    if linked in (None, ""):
        linked = None
    else:
        try:
            linked = int(linked)
        except (TypeError, ValueError):
            return None, "linked_event_id 要是事件編號"
    return {"title": title[:120], "target_date": day, "alarm_time": alarm, "due_time": due,
            "linked_event_id": linked}, ""


@app.post("/api/night_prep")
def create_prep(request: Request, payload: dict = Body(...)):
    if (err := need_owner(request)):
        return err
    data, msg = clean_prep(payload)
    if not data:
        return jresp({"error": msg}, 400)
    con = db.connect()
    try:
        if data["linked_event_id"] is not None and not con.execute(
                "SELECT 1 FROM events WHERE id=?", (data["linked_event_id"],)).fetchone():
            return jresp({"error": "找不到這個事件"}, 404)
        pos = con.execute("SELECT COALESCE(MAX(position),0)+1 p FROM night_prep WHERE target_date=?",
                          (data["target_date"],)).fetchone()["p"]
        if "position" in payload:            # explicit position wins over "append at the end"
            given = as_position(payload.get("position"))
            if given is None:
                return jresp({"error": "position 要是 0 到 9999 的整數"}, 400)
            pos = given
        cur = con.execute(
            "INSERT INTO night_prep(target_date,title,alarm_time,due_time,is_done,linked_event_id,"
            "position) VALUES(:target_date,:title,:alarm_time,:due_time,:is_done,:linked_event_id,"
            ":position)", {**data, "is_done": 1 if as_bool(payload.get("is_done")) else 0, "position": pos})
        db.bump_rev(con)
        con.commit()
        return jresp({"id": cur.lastrowid, "rev": db.get_rev(con)})
    finally:
        con.close()


@app.put("/api/night_prep/{prep_id}")
def update_prep(request: Request, prep_id: int, payload: dict = Body(...)):
    if (err := need_owner(request)):
        return err
    data, msg = clean_prep(payload)
    if not data:
        return jresp({"error": msg}, 400)
    if "is_done" in payload:                 # omitted -> keep, like hint/eve on events
        data["is_done"] = 1 if as_bool(payload.get("is_done")) else 0
    if "position" in payload:                # omitted -> keep; rows sort by (target_date, position, id)
        pos = as_position(payload.get("position"))
        if pos is None:
            return jresp({"error": "position 要是 0 到 9999 的整數"}, 400)
        data["position"] = pos
    con = db.connect()
    try:
        if data["linked_event_id"] is not None and not con.execute(
                "SELECT 1 FROM events WHERE id=?", (data["linked_event_id"],)).fetchone():
            return jresp({"error": "找不到這個事件"}, 404)
        sets = ", ".join(f"{k}=:{k}" for k in data)     # keys come from clean_prep only
        cur = con.execute(f"UPDATE night_prep SET {sets}, updated_at=datetime('now') WHERE id=:id",
                          {**data, "id": prep_id})
        if cur.rowcount == 0:
            return jresp({"error": "找不到這個項目"}, 404)
        db.bump_rev(con)
        con.commit()
        return jresp({"ok": True, "rev": db.get_rev(con)})
    finally:
        con.close()


@app.put("/api/night_prep/{prep_id}/done")
def set_prep_done(request: Request, prep_id: int, payload: dict = Body(...)):
    if (err := need_editor(request)):
        return err
    done = as_bool(payload.get("done"))
    if done is None:
        return jresp({"error": "done 要是 true 或 false"}, 400)
    con = db.connect()
    try:
        cur = con.execute("UPDATE night_prep SET is_done=?, updated_at=datetime('now') WHERE id=?",
                          (1 if done else 0, prep_id))
        if cur.rowcount == 0:
            return jresp({"error": "找不到這個項目"}, 404)
        db.bump_rev(con)
        con.commit()
        return jresp({"ok": True, "rev": db.get_rev(con)})
    finally:
        con.close()


@app.delete("/api/night_prep/{prep_id}")
def delete_prep(request: Request, prep_id: int):
    if (err := need_owner(request)):
        return err
    con = db.connect()
    try:
        if con.execute("DELETE FROM night_prep WHERE id=?", (prep_id,)).rowcount == 0:
            return jresp({"error": "找不到這個項目"}, 404)
        db.bump_rev(con)
        con.commit()
        return jresp({"ok": True, "rev": db.get_rev(con)})
    finally:
        con.close()


# ------------------------------------------------------------------- proposals

def _utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _row_to_event_dict(row) -> dict:
    return {k: (row[k] if row[k] is not None else "") for k in EVENT_COLS}


def create_proposal_record(
    *,
    action,
    event_id,
    fields,
    reason,
    author: str,
    source: str,
) -> tuple[int | None, int, str]:
    action = str(action or "").strip()
    if action not in ("create", "update", "delete"):
        return None, 400, "action 必須是 create、update 或 delete"
    if reason is None:
        reason_s = ""
    elif isinstance(reason, str):
        reason_s = reason.strip()
    else:
        return None, 400, "reason 必須是文字"
    if len(reason_s) > 500:
        return None, 400, "原因最多 500 字"
    if fields is None:
        fields = {}
    if not isinstance(fields, dict):
        return None, 400, "fields 必須是物件"
    for v in fields.values():
        if v is not None and not isinstance(v, str):
            return None, 400, "欄位值必須是文字"

    con = db.connect()
    try:
        before: dict = {}
        store_fields: dict = {}
        target_id: int | None = None

        if action == "create":
            data, msg = clean_event(fields)
            if not data:
                return None, 400, msg
            store_fields = data
        elif action == "update":
            if isinstance(event_id, bool) or not isinstance(event_id, int):
                return None, 400, "需要整數 event_id"
            row = con.execute("SELECT * FROM events WHERE id=?", (event_id,)).fetchone()
            if not row:
                return None, 404, "找不到這個事件"
            current = _row_to_event_dict(row)
            proposed_keys = [k for k in fields if k in EVENT_COLS]
            if not proposed_keys:
                return None, 400, "沒有要修改的欄位"
            merged = {**current, **{k: fields[k] for k in proposed_keys}}
            data, msg = clean_event(merged)
            if not data:
                return None, 400, msg
            store_fields = {k: data[k] for k in proposed_keys if k in data}
            before = {k: current[k] for k in store_fields}
            target_id = event_id
        else:  # delete
            if isinstance(event_id, bool) or not isinstance(event_id, int):
                return None, 400, "需要整數 event_id"
            row = con.execute("SELECT * FROM events WHERE id=?", (event_id,)).fetchone()
            if not row:
                return None, 404, "找不到這個事件"
            before = _row_to_event_dict(row)
            target_id = event_id

        cur = con.execute(
            "INSERT INTO proposals(created_at, author, source, action, event_id, fields, before, reason, status) "
            "VALUES(?,?,?,?,?,?,?,?, 'pending')",
            (
                _utc_now_iso(), author, source, action, target_id,
                json.dumps(store_fields, ensure_ascii=False),
                json.dumps(before, ensure_ascii=False),
                reason_s,
            ),
        )
        db.bump_rev(con)
        con.commit()
        return cur.lastrowid, 201, ""
    finally:
        con.close()


@app.post("/api/proposals")
def create_proposal(request: Request, payload: dict = Body(...)):
    if (err := need_editor(request)):
        return err
    pid, status, msg = create_proposal_record(
        action=payload.get("action"),
        event_id=payload.get("event_id"),
        fields=payload.get("fields"),
        reason=payload.get("reason"),
        author=actor_label(request),
        source="web",
    )
    if pid is None:
        return jresp({"error": msg}, status)
    return jresp({"id": pid}, 201)


@app.get("/api/proposals")
def list_proposals(request: Request, status: str = "pending"):
    if (err := need_editor(request)):
        return err
    if status not in ("pending", "all"):
        return jresp({"error": "status 必須是 pending 或 all"}, 400)
    where = []
    params: list = []
    if status == "pending":
        where.append("p.status = 'pending'")
    if not is_owner(request):
        where.append("p.author = ?")
        params.append(actor_label(request))
    clause = ("WHERE " + " AND ".join(where)) if where else ""
    con = db.connect()
    try:
        rows = con.execute(
            f"SELECT p.*, e.title AS live_title, e.start_at AS live_start_at "
            f"FROM proposals p LEFT JOIN events e ON e.id = p.event_id "
            f"{clause} ORDER BY p.id DESC",
            params,
        ).fetchall()
    finally:
        con.close()
    items = []
    for r in rows:
        try:
            fields = json.loads(r["fields"] or "{}")
        except ValueError:
            fields = {}
        try:
            before = json.loads(r["before"] or "{}")
        except ValueError:
            before = {}
        ev_title = r["live_title"] if r["live_title"] is not None else (
            before.get("title") or fields.get("title") or ""
        )
        ev_start = r["live_start_at"] if r["live_start_at"] is not None else (
            before.get("start_at") or fields.get("start_at") or ""
        )
        items.append({
            "id": r["id"],
            "created_at": r["created_at"],
            "author": r["author"],
            "source": r["source"],
            "action": r["action"],
            "event_id": r["event_id"],
            "event_title": ev_title,
            "event_start_at": ev_start,
            "fields": fields,
            "before": before,
            "reason": r["reason"],
            "status": r["status"],
            "decided_at": r["decided_at"],
            "decided_by": r["decided_by"],
            "note": r["note"],
        })
    return jresp(items)


@app.post("/api/proposals/{proposal_id}/approve")
def approve_proposal(request: Request, proposal_id: int):
    if (err := need_owner(request)):
        return err
    stored_to_unlink: list[str] = []
    con = db.connect()
    try:
        cur = con.execute(
            "UPDATE proposals SET status='approved', decided_at=?, decided_by=? "
            "WHERE id=? AND status='pending'",
            (_utc_now_iso(), actor_label(request), proposal_id),
        )
        if cur.rowcount == 0:
            con.rollback()
            exists = con.execute("SELECT 1 FROM proposals WHERE id=?", (proposal_id,)).fetchone()
            if not exists:
                return jresp({"error": "找不到這個建議"}, 404)
            return jresp({"error": "這個建議已經處理過了"}, 409)
        p = con.execute("SELECT * FROM proposals WHERE id=?", (proposal_id,)).fetchone()
        fields = json.loads(p["fields"] or "{}")
        action = p["action"]
        event_id = p["event_id"]

        if action == "create":
            data, msg = clean_event(fields)
            if not data:
                con.rollback()
                return jresp({"error": msg}, 400)
            event_id = _insert_event(con, data)
            con.execute("UPDATE proposals SET event_id=? WHERE id=?", (event_id, proposal_id))
        elif action == "update":
            row = con.execute("SELECT * FROM events WHERE id=?", (event_id,)).fetchone()
            if not row:
                con.rollback()
                return jresp({"error": "找不到原本的事件，可能已被刪除"}, 409)
            current = _row_to_event_dict(row)
            merged = {**current, **{k: fields[k] for k in fields if k in EVENT_COLS}}
            data, msg = clean_event(merged)
            if not data:
                con.rollback()
                return jresp({"error": msg}, 400)
            _update_event(con, event_id, data)
        elif action == "delete":
            stored_to_unlink = [r["stored_name"] for r in con.execute(
                "SELECT stored_name FROM attachments WHERE event_id=?", (event_id,)).fetchall()]
            dcur = con.execute("DELETE FROM events WHERE id=?", (event_id,))
            if dcur.rowcount == 0:
                con.rollback()
                return jresp({"error": "找不到原本的事件，可能已被刪除"}, 409)
        else:
            con.rollback()
            return jresp({"error": "未知的 action"}, 400)

        db.bump_rev(con)
        con.commit()
    finally:
        con.close()
    for name in stored_to_unlink:
        (db.ATTACH_DIR / name).unlink(missing_ok=True)
    return jresp({"ok": True, "event_id": event_id})


@app.post("/api/proposals/{proposal_id}/reject")
def reject_proposal(request: Request, proposal_id: int, payload: dict = Body(default={})):
    if (err := need_owner(request)):
        return err
    note = str((payload or {}).get("note") or "").strip()[:500] or None
    con = db.connect()
    try:
        cur = con.execute(
            "UPDATE proposals SET status='rejected', decided_at=?, decided_by=?, note=? "
            "WHERE id=? AND status='pending'",
            (_utc_now_iso(), actor_label(request), note, proposal_id),
        )
        if cur.rowcount == 0:
            con.rollback()
            exists = con.execute("SELECT 1 FROM proposals WHERE id=?", (proposal_id,)).fetchone()
            if not exists:
                return jresp({"error": "找不到這個建議"}, 404)
            return jresp({"error": "這個建議已經處理過了"}, 409)
        db.bump_rev(con)
        con.commit()
        return jresp({"ok": True})
    finally:
        con.close()


# ----------------------------------------------------------------- MCP & OAuth

mcp_server = mcp.Server(
    build_state=build_state,
    create_proposal=create_proposal_record,
    public_host_fn=public_host,
    trip_tz=TRIP_TZ,
    trip_tz_name=TRIP_TZ_NAME,
)


def _esc(text: str) -> str:
    return html.escape(str(text), quote=True)


def _authz_page(title: str, body: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(
        "<!doctype html><html lang='zh-Hant'><meta charset=utf-8>"
        "<meta name=viewport content='width=device-width,initial-scale=1'>"
        f"<title>{_esc(title)}</title>"
        "<body style='font:16px system-ui;margin:2.5rem auto;max-width:28rem;padding:0 1rem;line-height:1.6'>"
        f"{body}</body></html>",
        status_code=status,
        headers={
            "X-Frame-Options": "DENY",
            "Content-Security-Policy": "frame-ancestors 'none'",
            "Cache-Control": "no-store",
            "Referrer-Policy": "same-origin",
        },
    )


def _oauth_error_resp(exc: mcpoauth.OAuthError) -> JSONResponse:
    return JSONResponse(exc.body(), status_code=exc.status, headers={"Cache-Control": "no-store"})


def _mcp_unauthorized(error: str = "") -> JSONResponse:
    challenge = f'Bearer resource_metadata="{mcp_base()}/.well-known/oauth-protected-resource/mcp"'
    if error:
        challenge += f', error="{error}"'
    return JSONResponse(
        {"error": error or "unauthorized", "error_description": "sign in: this server uses OAuth"},
        status_code=401,
        headers={"WWW-Authenticate": challenge, "Cache-Control": "no-store"},
    )


def _authz_validate(p: dict):
    client = oauth.client(p.get("client_id", ""))
    if not client:
        return None, _authz_page("找不到用戶端", "<h1>找不到用戶端</h1><p>這個連線器尚未註冊，請移除後重新新增。</p>", 400)
    if not mcpoauth.redirect_matches(client["redirect_uris"], p.get("redirect_uri", "")):
        return None, _authz_page("重導網址不符", "<h1>重導網址不符</h1>", 400)

    def back(error: str, desc: str):
        q = {"error": error, "error_description": desc, "iss": mcp_base()}
        if p.get("state"):
            q["state"] = p["state"]
        sep = "&" if "?" in p["redirect_uri"] else "?"
        return RedirectResponse(p["redirect_uri"] + sep + urllib.parse.urlencode(q), status_code=303)

    if p.get("response_type") != "code":
        return None, back("unsupported_response_type", "only code is supported")
    if p.get("code_challenge_method") != "S256" or len(p.get("code_challenge", "")) < 43:
        return None, back("invalid_request", "PKCE with S256 is required")
    resource = (p.get("resource") or mcp_resource()).rstrip("/")
    if resource != mcp_resource():
        return None, back("invalid_target", "unknown resource")
    return client, None


def _render_consent(client: dict, p: dict, error_msg: str = "", status: int = 200) -> HTMLResponse:
    hidden = "".join(f"<input type=hidden name='{k}' value='{_esc(v)}'>" for k, v in p.items())
    err_html = f"<p style='color:#c0392b;font-weight:600'>{_esc(error_msg)}</p>" if error_msg else ""
    body = (
        "<h1 style='font-size:1.25rem'>授權 Claude 讀取旅程夥伴（唯讀＋可送出修改建議）</h1>"
        f"<p>用戶端：<b>{_esc(client['name'])}</b></p>"
        f"{err_html}"
        "<form method=post action='/oauth/authorize'>"
        f"{hidden}"
        "<label style='display:block;margin:.75rem 0 .25rem'>連線碼</label>"
        "<input name=code autocomplete=one-time-code autocapitalize=characters required "
        "style='font-size:1.1rem;padding:.5rem;width:100%;box-sizing:border-box;letter-spacing:.15em'>"
        "<button type=submit style='margin-top:1rem;font-size:1rem;padding:.6rem 1.4rem'>允許</button>"
        "</form>"
    )
    return _authz_page("授權 Claude 讀取旅程夥伴", body, status=status)


@app.post("/api/mcp/setup-code")
def create_mcp_setup_code(request: Request, payload: dict = Body(...)):
    if (err := need_owner(request)):
        return err
    mhost = mcp_host()
    if not mhost:
        return jresp({"error": "MCP 尚未啟用"}, 404)
    try:
        rec = oauth.issue_setup_code((payload or {}).get("person"))
    except mcpoauth.OAuthError as exc:
        return jresp({"error": exc.description or exc.code}, exc.status)
    return jresp({**rec, "mcp_url": mcp_resource()})


@app.get("/api/mcp/grants")
def list_mcp_grants(request: Request):
    if (err := need_owner(request)):
        return err
    return jresp(oauth.listing())


@app.delete("/api/mcp/grants/{grant_id}")
def delete_mcp_grant(request: Request, grant_id: str):
    if (err := need_owner(request)):
        return err
    if not oauth.revoke(grant_id):
        return jresp({"error": "找不到這個連線授權"}, 404)
    return jresp({"ok": True, "deleted": grant_id})


@app.get("/.well-known/oauth-protected-resource")
@app.get("/.well-known/oauth-protected-resource/mcp")
def protected_resource_metadata():
    base = mcp_base()
    return JSONResponse({
        "resource": base + "/mcp",
        "authorization_servers": [base],
        "bearer_methods_supported": ["header"],
        "scopes_supported": [mcpoauth.SCOPE],
        "resource_name": "旅程夥伴",
    })


@app.get("/.well-known/oauth-authorization-server")
@app.get("/.well-known/oauth-authorization-server/mcp")
def authorization_server_metadata():
    base = mcp_base()
    return JSONResponse({
        "issuer": base,
        "authorization_endpoint": base + "/oauth/authorize",
        "token_endpoint": base + "/oauth/token",
        "registration_endpoint": base + "/oauth/register",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none"],
        "scopes_supported": [mcpoauth.SCOPE],
        "authorization_response_iss_parameter_supported": True,
    })


@app.post("/oauth/register")
async def oauth_register(request: Request):
    key = client_ip(request)
    if not _register_throttle.allow(key):
        return JSONResponse({"error": "slow_down"}, status_code=429, headers={"Cache-Control": "no-store"})
    _register_throttle.record(key)
    try:
        meta = json.loads(await request.body())
    except Exception:
        return _oauth_error_resp(mcpoauth.OAuthError("invalid_client_metadata", "body must be JSON"))
    try:
        rec = oauth.register(meta)
    except mcpoauth.OAuthError as exc:
        return _oauth_error_resp(exc)
    return JSONResponse(rec, status_code=201, headers={"Cache-Control": "no-store"})


@app.get("/oauth/authorize")
def oauth_authorize_get(request: Request):
    p = {k: request.query_params.get(k, "") for k in AUTHZ_FIELDS}
    client, err = _authz_validate(p)
    if err:
        return err
    return _render_consent(client, p)


@app.post("/oauth/authorize")
async def oauth_authorize_post(request: Request):
    key = client_ip(request)
    if not _authz_fail_throttle.allow(key):
        return _authz_page("請稍後再試", "<h1>嘗試太多次，請十分鐘後再試</h1>", 429)
    form = urllib.parse.parse_qs((await request.body()).decode("utf-8", "replace"))
    p = {k: (form.get(k) or [""])[0] for k in AUTHZ_FIELDS}
    client, err = _authz_validate(request_params := p)
    if err:
        return err
    setup_code = (form.get("code") or [""])[0]
    person = oauth.consume_setup_code(setup_code)
    if person is None:
        _authz_fail_throttle.record(key)
        return _render_consent(client, p, error_msg="連線碼錯誤或已過期", status=400)
    code = oauth.issue_code(
        request_params["client_id"], request_params["redirect_uri"],
        request_params["code_challenge"], mcp_resource(), person,
    )
    q = {"code": code, "iss": mcp_base()}
    if p.get("state"):
        q["state"] = p["state"]
    sep = "&" if "?" in p["redirect_uri"] else "?"
    return RedirectResponse(p["redirect_uri"] + sep + urllib.parse.urlencode(q), status_code=303)


@app.post("/oauth/token")
async def oauth_token(request: Request):
    key = client_ip(request)
    if not _token_throttle.allow(key):
        return JSONResponse({"error": "slow_down"}, status_code=429, headers={"Cache-Control": "no-store"})
    form = urllib.parse.parse_qs((await request.body()).decode("utf-8", "replace"))
    f = {k: v[0] for k, v in form.items() if v}
    resource = (f.get("resource") or "").rstrip("/")
    if resource and resource != mcp_resource():
        return _oauth_error_resp(mcpoauth.OAuthError("invalid_target", "unknown resource"))
    try:
        grant_type = f.get("grant_type")
        if grant_type == "authorization_code":
            out = oauth.redeem_code(
                f.get("code", ""), f.get("client_id", ""),
                f.get("redirect_uri", ""), f.get("code_verifier", ""),
                resource,
            )
        elif grant_type == "refresh_token":
            out = oauth.refresh(f.get("refresh_token", ""), f.get("client_id", ""), resource)
        else:
            raise mcpoauth.OAuthError("unsupported_grant_type")
    except mcpoauth.OAuthError as exc:
        _token_throttle.record(key)
        return _oauth_error_resp(exc)
    return JSONResponse(out, headers={"Cache-Control": "no-store", "Pragma": "no-cache"})


@app.post("/mcp")
async def mcp_post(request: Request):
    origin = request.headers.get("origin")
    if origin and origin.rstrip("/").lower() != mcp_base():
        return JSONResponse({"error": "origin not allowed"}, status_code=403)
    auth = request.headers.get("authorization", "")
    if not auth.startswith("Bearer "):
        return _mcp_unauthorized()
    presented = auth[7:].strip()
    grant = oauth.verify_access(presented)
    if not grant or grant.get("resource") != mcp_resource():
        return _mcp_unauthorized("invalid_token")
    try:
        msg = json.loads(await request.body())
    except Exception:
        return JSONResponse(mcp.rpc_error(None, -32700, "parse error"), status_code=400)
    person = str(grant.get("person") or "")
    if isinstance(msg, list):
        if not msg:
            return JSONResponse(mcp.rpc_error(None, -32600, "empty batch"), status_code=400)
        replies = [r for r in (mcp_server.handle(m, person) for m in msg) if r is not None]
        return JSONResponse(replies) if replies else Response(status_code=202)
    reply = mcp_server.handle(msg, person)
    if reply is None:
        return Response(status_code=202)
    return JSONResponse(reply)


@app.get("/mcp")
@app.delete("/mcp")
def mcp_other():
    return Response(status_code=405, headers={"Allow": "POST"})


# ------------------------------------------------------------------ attachments

@app.post("/api/events/{event_id}/attachments")
async def upload_attachment(request: Request, event_id: int, file: UploadFile = File(...)):
    if (err := need_owner(request)):
        return err
    ext = pathlib.Path(file.filename or "").suffix.lower()
    if ext not in ALLOWED_EXT:
        return jresp({"error": "只收 PDF / JPG / PNG"}, 400)
    blob = await file.read(MAX_UPLOAD + 1)
    if len(blob) > MAX_UPLOAD:
        return jresp({"error": "檔案超過 10MB"}, 400)
    if not blob:
        return jresp({"error": "檔案是空的"}, 400)
    mime = next((m for sig, m in MAGIC.items() if blob.startswith(sig)), None)
    if mime != ALLOWED_EXT[ext]:
        return jresp({"error": "檔案內容和副檔名不符"}, 400)
    con = db.connect()
    try:
        if not con.execute("SELECT 1 FROM events WHERE id=?", (event_id,)).fetchone():
            return jresp({"error": "找不到這個事件"}, 404)
        stored = f"{uuid.uuid4().hex}{ext}"
        (db.ATTACH_DIR / stored).write_bytes(blob)
        orig = re.sub(r"[\r\n\"\\]", "_", (file.filename or "ticket")[:120])
        cur = con.execute(
            "INSERT INTO attachments(event_id, stored_name, orig_name, mime, size) "
            "VALUES(?,?,?,?,?)", (event_id, stored, orig, mime, len(blob)))
        db.bump_rev(con)
        con.commit()
        return jresp({"id": cur.lastrowid, "name": orig, "url": file_url(stored)})
    finally:
        con.close()


@app.delete("/api/attachments/{att_id}")
def delete_attachment(request: Request, att_id: int):
    if (err := need_owner(request)):
        return err
    con = db.connect()
    try:
        row = con.execute("SELECT stored_name FROM attachments WHERE id=?", (att_id,)).fetchone()
        if not row:
            return jresp({"error": "找不到這個附件"}, 404)
        con.execute("DELETE FROM attachments WHERE id=?", (att_id,))
        db.bump_rev(con)
        con.commit()
    finally:
        con.close()
    (db.ATTACH_DIR / row["stored_name"]).unlink(missing_ok=True)
    return jresp({"ok": True})


STORED_RE = re.compile(r"^[0-9a-f]{32}\.(?:pdf|jpe?g|png)$")


def content_disposition(name: str) -> str:
    """RFC 6266 — a Chinese or Spanish filename must not blow up the latin-1 header."""
    ascii_fallback = re.sub(r"[^ -~]", "_", name).replace('"', "_")
    return f"inline; filename=\"{ascii_fallback}\"; filename*=UTF-8''{quote(name)}"


@app.get("/files/{stored}")
def serve_attachment(request: Request, stored: str, e: str = "", s: str = "", view: str = ""):
    """Opaque uuid filename — sequential ids would let anyone enumerate the tickets. Needs the
    PIN cookie or an unexpired signed link from /api/state (see file_url)."""
    if not (is_authed(request) or file_link_ok(stored, e, s)):
        return jresp({"error": "需要 PIN"}, 401)
    if not STORED_RE.match(stored):
        return jresp({"error": "找不到這個附件"}, 404)
    con = db.connect()
    try:
        row = con.execute("SELECT * FROM attachments WHERE stored_name=?", (stored,)).fetchone()
    finally:
        con.close()
    if not row:
        return jresp({"error": "找不到這個附件"}, 404)
    path = db.ATTACH_DIR / row["stored_name"]
    if not path.exists():
        return jresp({"error": "檔案不見了"}, 404)
    if view:
        return pdf_preview(path, view)
    return FileResponse(
        path, media_type=row["mime"],
        headers={"Cache-Control": "private, max-age=3600",
                 "Content-Disposition": content_disposition(row["orig_name"])},
    )


# Ticket pages as PNG for the in-app viewer: iOS shows only page 1 of a PDF inside a page, and a
# bare PDF in a home-screen app has no button to get back. Needs poppler-utils.
PDF_LONG_SIDE = "2000"          # px: enough to scan a QR code after pinch-zoom
PDF_MAX_PAGES = 30
PDF_TIMEOUT = 60
_PDF_LOCK = threading.Lock()    # one render at a time: the Pi has 2 GB


def pdf_page_count(path: pathlib.Path) -> int:
    out = subprocess.run(["pdfinfo", str(path)], capture_output=True,
                         timeout=PDF_TIMEOUT, check=True).stdout
    found = re.search(rb"^Pages:\s+(\d+)", out, re.M)
    return min(int(found.group(1)), PDF_MAX_PAGES) if found else 0


def pdf_page_jpeg(path: pathlib.Path, page: int) -> bytes:
    with _PDF_LOCK, tempfile.TemporaryDirectory() as tmp:
        root = os.path.join(tmp, "p")
        subprocess.run(["pdftoppm", "-jpeg", "-jpegopt", "quality=90", "-scale-to", PDF_LONG_SIDE,   # PNG: 3x slower on the Pi
                        "-f", str(page), "-l", str(page), "-singlefile", str(path), root],
                       capture_output=True, timeout=PDF_TIMEOUT, check=True)
        return pathlib.Path(root + ".jpg").read_bytes()


def pdf_preview(path: pathlib.Path, view: str):
    """view="pages" -> the page count; view="1".. -> that page as JPEG. Query parameters, not
    sub-paths: the gate lets signed /files/<name> links through, but nothing below them."""
    if path.suffix != ".pdf":
        return jresp({"error": "找不到這個附件"}, 404)
    try:
        count = pdf_page_count(path)
        if view == "pages":
            return jresp({"pages": count})
        if not (view.isdigit() and 1 <= int(view) <= count):
            return jresp({"error": "沒有這一頁"}, 404)
        image = pdf_page_jpeg(path, int(view))
    except (OSError, subprocess.SubprocessError):
        return jresp({"error": "這個 PDF 無法預覽"}, 500)
    return Response(image, media_type="image/jpeg",
                    headers={"Cache-Control": "private, max-age=86400"})


# ------------------------------------------------------------------------ page

@app.get("/manifest.webmanifest")
def manifest():
    """Public on purpose (a locked device must still be able to install the app) — so it carries
    only the generic title, never the real trip name."""
    return JSONResponse({
        "name": DEFAULT_TITLE, "short_name": DEFAULT_TITLE, "lang": "zh-Hant",
        "start_url": "/", "scope": "/", "display": "standalone",
        "background_color": "#0b0f16", "theme_color": "#0b0f16",
        "icons": [
            {"src": "/static/icon-192.png", "sizes": "192x192", "type": "image/png"},
            {"src": "/static/icon-512.png", "sizes": "512x512", "type": "image/png"},
        ],
    }, media_type="application/manifest+json", headers={"Cache-Control": "public, max-age=86400"})


@app.get("/sw")
def service_worker():
    """Served from the root so its scope is the whole site. __V__ = the static-files hash, so each deploy
    gets its own cache name. The path has NO .js extension on purpose: Cloudflare caches *.js at the edge and
    rewrote Cache-Control to max-age=14400, which would delay every deploy of the worker by hours."""
    js = (BASE / "static" / "sw.js").read_text(encoding="utf-8").replace("__V__", templates.env.globals["static_v"])
    return Response(js, media_type="text/javascript",
                    headers={"Cache-Control": "no-store", "Service-Worker-Allowed": "/"})


@app.get("/healthz")
def healthz():
    return jresp({"ok": True})


@app.get("/")
def index(request: Request):
    # The real trip name is itself a disclosure; a locked device gets the generic one.
    title = TRIP_TITLE if is_authed(request) else DEFAULT_TITLE
    resp = templates.TemplateResponse(request, "index.html",
                                      {"request": request, "trip_title": title,
                                       "link_mode": is_link_request(request)})
    resp.headers["Cache-Control"] = "no-store"
    return resp
