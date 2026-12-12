"""5belan server: the web version of 5belan. aiohttp app behind Cloudflare Tunnel.

Run: python -m belan_server   (config from env vars, secrets from files; see README.md)
"""
import asyncio
import hashlib
import hmac
import io
import ipaddress
import json
import logging
import os
import re
import secrets
import signal
import sys
import time
import uuid

from aiohttp import web
from argon2 import PasswordHasher
from argon2.exceptions import VerificationError, InvalidHashError

from . import store
from .engine import Engine, MODELS, THINKING_LEVELS, build_user_content, extract_text
from .store import DB, Crypto, UserData, now, sha256, new_token, totp_check, totp_new_secret

VERSION = "1.0.0"
HERE = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(HERE, "static")

BASE_URL = store.env("BELAN_BASE_URL", "http://localhost:8080").rstrip("/")
LISTEN = store.env("BELAN_LISTEN", "0.0.0.0:8080")
TRUST = store.env("BELAN_TRUST_PROXY", "")
MAX_UPLOAD = int(float(store.env("BELAN_MAX_UPLOAD_MB", "95")) * 1024 * 1024)
INSECURE_COOKIES = store.env("BELAN_INSECURE_COOKIES") == "1"  # local tests over plain http only
COOKIE = "belan_s" if INSECURE_COOKIES else "__Host-belan_s"
SESSION_DAYS = 30
SESSION_IDLE = 14 * 86400
LOCK_AFTER, LOCK_SECS = 10, 15 * 60

ph = PasswordHasher()  # argon2id


# ---------------------------------------------------------------- logging (JSON lines, no contents)

class JsonFmt(logging.Formatter):
    def format(self, r):
        d = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(r.created)), "level": r.levelname.lower()}
        msg = r.getMessage()
        try:
            extra = json.loads(msg)
            d.update(extra if isinstance(extra, dict) else {"msg": msg})
        except ValueError:
            d["msg"] = msg
        return json.dumps(d, ensure_ascii=False)


def setup_logging():
    h = logging.StreamHandler(sys.stdout)
    h.setFormatter(JsonFmt())
    root = logging.getLogger()
    root.handlers[:] = [h]
    root.setLevel(store.env("BELAN_LOG_LEVEL", "info").upper())
    logging.getLogger("aiohttp.access").setLevel("WARNING")


log = logging.getLogger("belan")


# ---------------------------------------------------------------- rate limits (memory; per IP and per account)

class Limiter:
    def __init__(self):
        self.hits = {}

    def hit(self, key, limit, window):
        t = time.time()
        q = [x for x in self.hits.get(key, []) if x > t - window]
        q.append(t)
        self.hits[key] = q
        if len(self.hits) > 50000:
            self.hits = {k: v for k, v in self.hits.items() if v and v[-1] > t - 3600}
        return len(q) <= limit


limiter = Limiter()


def client_ip(req):
    if TRUST == "cloudflare":
        ip = req.headers.get("CF-Connecting-IP", "")
        try:
            return str(ipaddress.ip_address(ip.strip()))
        except ValueError:
            pass
    return req.remote or "?"


def too_many(req, what, account=None, ip_limit=20, acct_limit=10, window=900):
    ok = limiter.hit("%s:ip:%s" % (what, client_ip(req)), ip_limit, window)
    if account:
        ok = limiter.hit("%s:acct:%s" % (what, account.lower()), acct_limit, window) and ok
    return not ok


# ---------------------------------------------------------------- helpers

def jerr(status, code, text):
    return web.json_response({"error": code, "text": text}, status=status)


async def body_json(req, limit=1_000_000):
    if req.content_length and req.content_length > limit:
        raise web.HTTPRequestEntityTooLarge(max_size=limit, actual_size=req.content_length)
    raw = await req.content.read(limit + 1)
    if len(raw) > limit:
        raise web.HTTPRequestEntityTooLarge(max_size=limit, actual_size=len(raw))
    try:
        d = json.loads(raw or b"{}")
    except ValueError:
        raise web.HTTPBadRequest(text="bad json")
    if not isinstance(d, dict):
        raise web.HTTPBadRequest(text="bad json")
    return d


def valid_username(u):
    return bool(re.fullmatch(r"[A-Za-z0-9_.\-]{3,32}", u or ""))


def pw_problem(p):
    if len(p or "") < 10:
        return "كلمة المرور لازم تكون 10 حروف أو أكثر."
    if len(p) > 200:
        return "كلمة المرور طويلة مرة."
    return ""


def safe_name(n):
    n = os.path.basename(str(n or "file")).replace("\x00", "")
    n = re.sub(r"[\\/:*?\"<>|\x00-\x1f]", "_", n).strip(" .")
    return n[:150] or "file"


def last4(s):
    return ("…" + s[-4:]) if s else ""


def is_private_host(host):
    """SSRF guard for any outbound URL a user gives (MCP, links): refuses private, loopback, link-local and CGNAT addresses."""
    import socket
    if store.env("BELAN_ALLOW_PRIVATE_EGRESS", "false").lower() == "true":
        return False
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return True
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified
                or ip in ipaddress.ip_network("100.64.0.0/10")):
            return True
    return False


# ---------------------------------------------------------------- the app

class App:
    def __init__(self):
        self.db = DB()
        self.crypto = Crypto()
        self.skey = store.session_key()
        self.engine = Engine(self.crypto)
        self.ready = False

    # -------- sessions

    def make_session(self, req, uid):
        sid = new_token(32)
        csrf = new_token(24)
        t = now()
        self.db.x("INSERT INTO sessions VALUES(?,?,?,?,?,?,?,?)",
                  (self.sid_hash(sid), uid, csrf, t, t, t + SESSION_DAYS * 86400, client_ip(req), (req.headers.get("User-Agent") or "")[:200]))
        self.db.x("UPDATE users SET last_login=?, failed=0, locked_until=0 WHERE id=?", (t, uid))
        return sid, csrf

    def sid_hash(self, sid):
        return hmac.new(self.skey, sid.encode(), hashlib.sha256).hexdigest()

    def set_cookie(self, resp, sid):
        resp.set_cookie(COOKIE, sid, max_age=SESSION_DAYS * 86400, path="/", secure=not INSECURE_COOKIES, httponly=True, samesite="Lax")

    def session_of(self, req):
        sid = req.cookies.get(COOKIE)
        if not sid:
            return None
        row = self.db.one("SELECT s.*, u.username, u.is_admin, u.disabled FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.id_hash=?",
                          (self.sid_hash(sid),))
        t = now()
        if not row or row["disabled"] or row["expires"] < t or row["last_seen"] < t - SESSION_IDLE:
            return None
        if t - row["last_seen"] > 300:
            self.db.x("UPDATE sessions SET last_seen=? WHERE id_hash=?", (t, row["id_hash"]))
        return row

    def device_of(self, req):
        auth = req.headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            return None
        tok = auth[7:].strip()
        row = self.db.one("SELECT d.*, u.disabled FROM devices d JOIN users u ON u.id=d.user_id WHERE d.token_hash=?", (sha256(tok),))
        if not row or row["revoked"] or row["disabled"]:
            return None
        if now() - (row["last_used"] or 0) > 300:
            self.db.x("UPDATE devices SET last_used=? WHERE id=?", (now(), row["id"]))
        return row

    # -------- middleware

    @web.middleware
    async def mw(self, req, handler):
        t0 = time.time()
        req["req_id"] = uuid.uuid4().hex[:12]
        status = 500
        try:
            path = req.path
            if path.startswith("/api/") and not path.startswith("/api/sync/") and path not in ("/api/login", "/api/invite", "/api/reset", "/api/invite/info", "/api/reset/info"):
                s = self.session_of(req)
                if not s:
                    resp = jerr(401, "auth", "سجّل دخولك من جديد.")
                    status = 401
                    return self.headers(resp)
                req["s"] = s
                if req.method in ("POST", "PUT", "DELETE", "PATCH") and not hmac.compare_digest(req.headers.get("X-CSRF", ""), s["csrf"]):
                    status = 403
                    return self.headers(jerr(403, "csrf", "انتهت الجلسة، حدّث الصفحة."))
            if path.startswith("/api/sync/"):
                d = self.device_of(req)
                if not d:
                    status = 401
                    return self.headers(jerr(401, "device", "رمز الجهاز غير صحيح أو انلغى."))
                if too_many(req, "sync", ip_limit=600, window=60):
                    status = 429
                    return self.headers(jerr(429, "rate", "طلبات كثيرة، انتظر شوي."))
                req["dev"] = d
            resp = await handler(req)
            status = resp.status
            return self.headers(resp)
        except web.HTTPException as e:
            status = e.status
            raise
        except Exception as e:
            log.error(json.dumps({"msg": "unhandled", "req_id": req["req_id"], "err": type(e).__name__, "detail": str(e)[:200]}))
            return self.headers(jerr(500, "server", "صار خطأ في السيرفر."))
        finally:
            if req.path not in ("/healthz", "/readyz"):
                uid = (req.get("s") or req.get("dev") or {})
                log.info(json.dumps({"msg": "req", "req_id": req["req_id"], "user_id": uid["user_id"] if uid else "",
                                     "route": req.match_info.route.resource.canonical if req.match_info.route.resource else req.path,
                                     "method": req.method, "status": status, "ms": int((time.time() - t0) * 1000)}))

    def headers(self, resp):
        h = resp.headers
        h.setdefault("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data: blob:; "
                     "connect-src 'self'; font-src 'self'; object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'")
        h.setdefault("X-Content-Type-Options", "nosniff")
        h.setdefault("Referrer-Policy", "same-origin")
        h.setdefault("X-Frame-Options", "DENY")
        h.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        if not INSECURE_COOKIES:
            h.setdefault("Strict-Transport-Security", "max-age=31536000")
        return resp

    # -------- health

    async def healthz(self, req):
        return web.json_response({"ok": True})

    async def readyz(self, req):
        return web.json_response({"ok": self.ready}, status=200 if self.ready else 503)

    # -------- pages

    async def page(self, req):
        with open(os.path.join(STATIC, "index.html"), "rb") as f:
            resp = web.Response(body=f.read(), content_type="text/html", charset="utf-8")
        resp.headers["Cache-Control"] = "no-store"
        return resp

    # -------- accounts

    def user_by_name(self, name):
        return self.db.one("SELECT * FROM users WHERE username=?", (name,))

    async def login(self, req):
        d = await body_json(req, 10000)
        name, pw, code = str(d.get("username") or "").strip(), str(d.get("password") or ""), str(d.get("code") or "")
        if too_many(req, "login", account=name):
            return jerr(429, "rate", "محاولات كثيرة. انتظر ربع ساعة وجرّب.")
        u = self.user_by_name(name)
        bad = jerr(401, "login", "اسم المستخدم أو كلمة المرور أو الكود غلط.")
        if not u:
            ph.hash(pw or "x")  # same time as a real check
            return bad
        if u["disabled"]:
            return jerr(403, "disabled", "هذا الحساب موقوف.")
        if u["locked_until"] > now():
            return jerr(429, "locked", "الحساب مقفل ربع ساعة بسبب محاولات غلط كثيرة.")
        try:
            ph.verify(u["pw_hash"], pw)
            ok = True
        except (VerificationError, InvalidHashError):
            ok = False
        step = 0
        if ok:
            secret = self.crypto.dec(u["id"], u["totp_enc"]) if u["totp_enc"] else ""
            step = totp_check(secret, code, u["totp_step"])
        if not ok or not step:
            f = u["failed"] + 1
            self.db.x("UPDATE users SET failed=?, locked_until=? WHERE id=?", (f, now() + LOCK_SECS if f >= LOCK_AFTER else 0, u["id"]))
            self.db.audit(u["id"], "login_failed", client_ip(req))
            if ok and not code:
                return jerr(401, "code", "اكتب الكود من تطبيق التحقق.")
            return bad
        self.db.x("UPDATE users SET totp_step=? WHERE id=?", (step, u["id"]))
        if ph.check_needs_rehash(u["pw_hash"]):
            self.db.x("UPDATE users SET pw_hash=? WHERE id=?", (ph.hash(pw), u["id"]))
        sid, csrf = self.make_session(req, u["id"])
        self.db.audit(u["id"], "login", client_ip(req))
        resp = web.json_response({"ok": True})
        self.set_cookie(resp, sid)
        return resp

    async def logout(self, req):
        self.db.x("DELETE FROM sessions WHERE id_hash=?", (req["s"]["id_hash"],))
        resp = web.json_response({"ok": True})
        resp.del_cookie(COOKIE, path="/")
        return resp

    async def me(self, req):
        s = req["s"]
        ud = UserData(s["user_id"])
        st = ud.settings()
        key = ""
        if st.get("key_enc"):
            try:
                key = self.crypto.dec(s["user_id"], st["key_enc"])
            except Exception:
                key = ""
        return web.json_response({"username": s["username"], "admin": bool(s["is_admin"]), "csrf": s["csrf"], "version": VERSION,
                                  "settings": {"model": st.get("model") or MODELS[0], "thinking": st.get("thinking") or "high", "web": st.get("web", True),
                                               "key": last4(key), "shared_key": bool(self.engine.shared_key)},
                                  "models": MODELS, "thinking_levels": THINKING_LEVELS, "max_upload": MAX_UPLOAD})

    # invite: look at it, then use it (username + password, then the 2FA code)
    def invite_row(self, tok):
        row = self.db.one("SELECT * FROM invites WHERE token_hash=?", (sha256(tok or ""),))
        if not row or row["used_by"] or row["expires"] < now():
            return None
        return row

    async def invite_info(self, req):
        d = await body_json(req, 5000)
        if too_many(req, "invite", ip_limit=30):
            return jerr(429, "rate", "محاولات كثيرة.")
        row = self.invite_row(str(d.get("token") or ""))
        if not row:
            return jerr(404, "invite", "رابط الدعوة غير صالح أو انتهى أو انستخدم.")
        # a fresh 2FA secret for this signup, signed so the browser cannot swap it
        secret = totp_new_secret()
        sig = hmac.new(self.skey, ("totp:" + d["token"] + ":" + secret).encode(), hashlib.sha256).hexdigest()
        return web.json_response({"ok": True, "secret": secret, "sig": sig, "qr": self.qr_svg(secret, "new")})

    def qr_svg(self, secret, who):
        import segno
        host = BASE_URL.split("//")[-1]
        uri = "otpauth://totp/5belan:%s@%s?secret=%s&issuer=5belan" % (who, host, secret)
        buf = io.BytesIO()
        segno.make(uri, error="m").save(buf, kind="svg", scale=5, border=2, dark="#000", light="#fff")
        return {"svg": buf.getvalue().decode(), "uri": uri}

    async def invite_use(self, req):
        d = await body_json(req, 10000)
        tok, name, pw = str(d.get("token") or ""), str(d.get("username") or "").strip(), str(d.get("password") or "")
        secret, sig, code = str(d.get("secret") or ""), str(d.get("sig") or ""), str(d.get("code") or "")
        if too_many(req, "invite", ip_limit=30):
            return jerr(429, "rate", "محاولات كثيرة.")
        row = self.invite_row(tok)
        if not row:
            return jerr(404, "invite", "رابط الدعوة غير صالح أو انتهى أو انستخدم.")
        good = hmac.new(self.skey, ("totp:" + tok + ":" + secret).encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(good, sig):
            return jerr(400, "sig", "حدّث الصفحة وابدأ من جديد.")
        if not valid_username(name):
            return jerr(400, "username", "اسم المستخدم: 3 إلى 32 حرف إنجليزي أو رقم أو _ . -")
        p = pw_problem(pw)
        if p:
            return jerr(400, "password", p)
        if self.user_by_name(name):
            return jerr(409, "taken", "اسم المستخدم مأخوذ.")
        step = totp_check(secret, code)
        if not step:
            return jerr(400, "code", "الكود غلط. تأكد إن وقت جوالك مضبوط واكتب الكود الجديد.")
        uid = "u" + secrets.token_hex(8)
        # claim the invite first, so two tabs cannot both use it
        if self.db.x("UPDATE invites SET used_by=?, used_at=? WHERE token_hash=? AND used_by IS NULL", (uid, now(), row["token_hash"])) != 1:
            return jerr(409, "invite", "الدعوة انستخدمت.")
        self.db.x("INSERT INTO users(id, username, pw_hash, totp_enc, totp_step, is_admin, created) VALUES(?,?,?,?,?,?,?)",
                  (uid, name, ph.hash(pw), self.crypto.enc(uid, secret), step, row["is_admin"], now()))
        UserData(uid)
        self.db.audit(uid, "signup", "admin" if row["is_admin"] else "")
        sid, csrf = self.make_session(req, uid)
        resp = web.json_response({"ok": True})
        self.set_cookie(resp, sid)
        return resp

    # reset link: new password and a new 2FA code
    def reset_row(self, tok):
        row = self.db.one("SELECT r.*, u.username FROM resets r JOIN users u ON u.id=r.user_id WHERE r.token_hash=?", (sha256(tok or ""),))
        if not row or row["used_at"] or row["expires"] < now():
            return None
        return row

    async def reset_info(self, req):
        d = await body_json(req, 5000)
        if too_many(req, "reset", ip_limit=30):
            return jerr(429, "rate", "محاولات كثيرة.")
        row = self.reset_row(str(d.get("token") or ""))
        if not row:
            return jerr(404, "reset", "الرابط غير صالح أو انتهى.")
        secret = totp_new_secret()
        sig = hmac.new(self.skey, ("reset:" + d["token"] + ":" + secret).encode(), hashlib.sha256).hexdigest()
        return web.json_response({"ok": True, "username": row["username"], "secret": secret, "sig": sig, "qr": self.qr_svg(secret, row["username"])})

    async def reset_use(self, req):
        d = await body_json(req, 10000)
        tok, pw, secret, sig, code = (str(d.get(k) or "") for k in ("token", "password", "secret", "sig", "code"))
        if too_many(req, "reset", ip_limit=30):
            return jerr(429, "rate", "محاولات كثيرة.")
        row = self.reset_row(tok)
        if not row:
            return jerr(404, "reset", "الرابط غير صالح أو انتهى.")
        if too_many(req, "reset_acct", account=row["user_id"], acct_limit=10):
            return jerr(429, "rate", "محاولات كثيرة.")
        good = hmac.new(self.skey, ("reset:" + tok + ":" + secret).encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(good, sig):
            return jerr(400, "sig", "حدّث الصفحة وابدأ من جديد.")
        p = pw_problem(pw)
        if p:
            return jerr(400, "password", p)
        step = totp_check(secret, code)
        if not step:
            return jerr(400, "code", "الكود غلط.")
        if self.db.x("UPDATE resets SET used_at=? WHERE token_hash=? AND used_at IS NULL", (now(), row["token_hash"])) != 1:
            return jerr(409, "reset", "الرابط انستخدم.")
        uid = row["user_id"]
        self.db.x("UPDATE users SET pw_hash=?, totp_enc=?, totp_step=?, failed=0, locked_until=0 WHERE id=?",
                  (ph.hash(pw), self.crypto.enc(uid, secret), step, uid))
        self.db.x("DELETE FROM sessions WHERE user_id=?", (uid,))
        self.db.audit(uid, "reset_done")
        sid, csrf = self.make_session(req, uid)
        resp = web.json_response({"ok": True})
        self.set_cookie(resp, sid)
        return resp

    async def change_password(self, req):
        d = await body_json(req, 5000)
        s = req["s"]
        if too_many(req, "chpw", account=s["user_id"], acct_limit=10):
            return jerr(429, "rate", "محاولات كثيرة.")
        u = self.db.one("SELECT * FROM users WHERE id=?", (s["user_id"],))
        try:
            ph.verify(u["pw_hash"], str(d.get("old") or ""))
        except (VerificationError, InvalidHashError):
            return jerr(400, "old", "كلمة المرور الحالية غلط.")
        p = pw_problem(str(d.get("new") or ""))
        if p:
            return jerr(400, "password", p)
        self.db.x("UPDATE users SET pw_hash=? WHERE id=?", (ph.hash(d["new"]), u["id"]))
        self.db.x("DELETE FROM sessions WHERE user_id=? AND id_hash<>?", (u["id"], s["id_hash"]))
        self.db.audit(u["id"], "password_changed")
        return web.json_response({"ok": True})

    async def save_settings(self, req):
        d = await body_json(req, 10000)
        s = req["s"]
        ud = UserData(s["user_id"])
        st = ud.settings()
        if d.get("model") in MODELS:
            st["model"] = d["model"]
        if d.get("thinking") in THINKING_LEVELS:
            st["thinking"] = d["thinking"]
        if "web" in d:
            st["web"] = bool(d["web"])
        if "key" in d:
            k = str(d.get("key") or "").strip()
            if k and not re.fullmatch(r"sk-[A-Za-z0-9_\-]{10,200}", k):
                return jerr(400, "key", "شكل المفتاح غلط. مفتاح DeepSeek يبدأ بـ sk-")
            st["key_enc"] = self.crypto.enc(s["user_id"], k) if k else ""
            self.db.audit(s["user_id"], "key_set" if k else "key_removed")
        ud.save_settings(st)
        return web.json_response({"ok": True})

    # -------- devices (sync tokens)

    async def devices(self, req):
        rows = self.db.q("SELECT id, name, created, last_used FROM devices WHERE user_id=? AND revoked=0 ORDER BY created", (req["s"]["user_id"],))
        return web.json_response({"devices": [dict(r) for r in rows]})

    async def device_add(self, req):
        d = await body_json(req, 5000)
        s = req["s"]
        if len(self.db.q("SELECT id FROM devices WHERE user_id=? AND revoked=0", (s["user_id"],))) >= 10:
            return jerr(400, "limit", "عندك 10 أجهزة. احذف واحد قبل.")
        tok = "bd_" + new_token(32)
        did = secrets.token_hex(8)
        name = re.sub(r"\s+", " ", str(d.get("name") or "جهاز")).strip()[:40] or "جهاز"
        self.db.x("INSERT INTO devices(id, user_id, name, token_hash, created) VALUES(?,?,?,?,?)", (did, s["user_id"], name, sha256(tok), now()))
        self.db.audit(s["user_id"], "device_added", name)
        return web.json_response({"ok": True, "token": tok, "url": BASE_URL})

    async def device_del(self, req):
        s = req["s"]
        self.db.x("UPDATE devices SET revoked=1 WHERE id=? AND user_id=?", (req.match_info["id"], s["user_id"]))
        self.db.audit(s["user_id"], "device_revoked", req.match_info["id"])
        return web.json_response({"ok": True})

    # -------- chats

    def ud(self, req):
        return UserData((req.get("s") or req.get("dev"))["user_id"])

    async def chats(self, req):
        ud = self.ud(req)
        lst = ud.list_chats()
        busy = {j.cid for j in self.engine.running(ud.uid)}
        for c in lst:
            c["busy"] = c["id"] in busy
        return web.json_response({"chats": lst})

    async def chat_get(self, req):
        ud = self.ud(req)
        c = ud.get_chat(req.match_info["id"])
        if not c:
            return jerr(404, "chat", "المحادثة غير موجودة.")
        job = self.engine.jobs.get((ud.uid, c["id"]))
        out = {k: v for k, v in c.items() if k in ("id", "title", "updated", "pinned", "archived", "settings", "compacts", "_rev", "ctx")}
        out["msgs"] = [{k: v for k, v in m.items() if k in ("role", "shown", "content", "names", "files", "dl", "up", "sources", "reasoning", "dur", "notes", "cut", "via")}
                       for m in c.get("msgs") or []]
        for m in out["msgs"]:
            if m.get("role") == "user" and m.get("shown"):
                m.pop("content", None)  # attachments' full text stays on the server
            if isinstance(m.get("content"), list):
                m["content"] = " ".join(b.get("text", "") for b in m["content"] if isinstance(b, dict))
            m.pop("files", None)  # desktop file paths mean nothing here
        out["compacts"] = [{"upto": x.get("upto"), "at": x.get("at")} for x in c.get("compacts") or []]
        out["busy"] = bool(job and not job.done)
        return web.json_response(out)

    async def chat_new(self, req):
        d = await body_json(req, 5000)
        ud = self.ud(req)
        cid = uuid.uuid4().hex
        chat = {"id": cid, "title": str(d.get("title") or "")[:80], "updated": time.time(), "msgs": [], "project": "", "auto_titled": False,
                "settings": {}, "via": "web"}
        ud.put_chat(chat)
        return web.json_response({"id": cid})

    async def chat_patch(self, req):
        d = await body_json(req, 5000)
        ud = self.ud(req)
        c = ud.get_chat(req.match_info["id"])
        if not c:
            return jerr(404, "chat", "المحادثة غير موجودة.")
        if "title" in d:
            c["title"] = re.sub(r"\s+", " ", str(d["title"])).strip()[:80]
            c["renamed"] = True
        for k in ("pinned", "archived"):
            if k in d:
                c[k] = bool(d[k])
        if "model" in d or "thinking" in d:
            cs = c.setdefault("settings", {}) if isinstance(c.get("settings"), dict) else {}
            if d.get("model") in MODELS:
                cs["model"] = d["model"]
            if d.get("thinking") in THINKING_LEVELS:
                cs["thinking"] = d["thinking"]
            c["settings"] = cs
        c["updated"] = time.time()
        ud.put_chat(c)
        return web.json_response({"ok": True, "rev": c["_rev"]})

    async def chat_delete(self, req):
        ud = self.ud(req)
        cid = req.match_info["id"]
        job = self.engine.jobs.get((ud.uid, cid))
        if job and not job.done:
            job.stop.set()
        ud.delete_chat(cid)
        self.db.audit(ud.uid, "chat_deleted", cid)
        return web.json_response({"ok": True})

    async def send(self, req):
        d = await body_json(req, 200000)
        ud = self.ud(req)
        cid = req.match_info["id"]
        c = ud.get_chat(cid)
        if not c:
            return jerr(404, "chat", "المحادثة غير موجودة.")
        if too_many(req, "send", account=ud.uid, ip_limit=120, acct_limit=60, window=600):
            return jerr(429, "rate", "رسائل كثيرة، انتظر شوي.")
        text = str(d.get("text") or "").strip()
        files = [f for f in (d.get("files") or []) if isinstance(f, str) and re.fullmatch(r"[0-9a-f]{32}", f)][:20]
        if not text and not files:
            return jerr(400, "empty", "اكتب رسالة.")
        if len(text) > 400000:
            return jerr(400, "long", "الرسالة طويلة مرة. أرسلها كملف.")
        for f in files:
            if not os.path.exists(ud.file_path(f) + ".meta"):
                return jerr(400, "file", "واحد من الملفات ما وصل. أرفقه من جديد.")
        job = self.engine.jobs.get((ud.uid, cid))
        if job and not job.done:
            return jerr(409, "busy", "خبيلان يكتب رد في هذي المحادثة. انتظره أو أوقفه.")
        st = ud.settings()
        cs = c.get("settings") or {}
        model = cs.get("model") if cs.get("model") in MODELS else (st.get("model") if st.get("model") in MODELS else MODELS[0])
        content, names = build_user_content(ud, text, files, model)
        msg = {"role": "user", "content": content, "shown": text, "names": names, "via": "web"}
        if files:
            msg["up"] = [{"id": f, "name": n} for f, n in zip(files, names)]
        if d.get("regen") and c["msgs"] and c["msgs"][-1].get("role") == "assistant":
            c["msgs"].pop()
        c["msgs"].append(msg)
        c["updated"] = time.time()
        ud.put_chat(c)
        try:
            self.engine.start_job(ud, cid)
        except RuntimeError as e:
            c = ud.get_chat(cid)
            c["msgs"].pop()
            ud.put_chat(c)
            txt = {"busy": "خبيلان يكتب رد في هذي المحادثة.", "user_limit": "عندك ردين شغالين. انتظر واحد يخلص.",
                   "server_limit": "السيرفر مشغول الحين. جرّب بعد دقيقة."}.get(str(e), "ما قدرت أبدأ الرد.")
            return jerr(429, str(e), txt)
        return web.json_response({"ok": True})

    async def stop(self, req):
        ud = self.ud(req)
        job = self.engine.jobs.get((ud.uid, req.match_info["id"]))
        if job and not job.done:
            job.stop.set()
        return web.json_response({"ok": True})

    async def stream(self, req):
        """SSE of the reply being written. ?from=N replays from event N, so a dropped connection loses nothing."""
        ud = self.ud(req)
        cid = req.match_info["id"]
        try:
            n = max(0, int(req.query.get("from", "0")))
        except ValueError:
            n = 0
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-store", "X-Accel-Buffering": "no"})
        self.headers(resp)
        await resp.prepare(req)
        job = self.engine.jobs.get((ud.uid, cid))
        if not job:
            await resp.write(b"event: idle\ndata: {}\n\n")
            return resp
        last_beat = time.time()
        try:
            while True:
                while n < len(job.events):
                    ev = job.events[n]
                    n += 1
                    await resp.write(("id: %d\ndata: %s\n\n" % (n, json.dumps(ev, ensure_ascii=False))).encode())
                if job.done and n >= len(job.events):
                    await resp.write(b"event: end\ndata: {}\n\n")
                    break
                await job.wait_new(n, 15)
                if time.time() - last_beat >= 15:
                    await resp.write(b": beat\n\n")
                    last_beat = time.time()
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        return resp

    # -------- files

    async def upload(self, req):
        ud = self.ud(req)
        if too_many(req, "upload", account=ud.uid, ip_limit=200, acct_limit=100, window=600):
            return jerr(429, "rate", "ملفات كثيرة، انتظر شوي.")
        if req.content_length and req.content_length > MAX_UPLOAD + 10000:
            return jerr(413, "big", "الملف أكبر من %d ميقا." % (MAX_UPLOAD // 1048576))
        reader = await req.multipart()
        part = await reader.next()
        if part is None or part.name != "file":
            return jerr(400, "file", "ما وصل ملف.")
        name = safe_name(part.filename)
        fid = secrets.token_hex(16)
        path = ud.file_path(fid)
        size = 0
        tmp = path + ".part"
        try:
            with open(tmp, "wb") as f:
                while True:
                    chunk = await part.read_chunk(256 * 1024)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > MAX_UPLOAD:
                        raise ValueError("big")
                    f.write(chunk)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        except ValueError:
            try:
                os.remove(tmp)
            except OSError:
                pass
            return jerr(413, "big", "الملف أكبر من %d ميقا." % (MAX_UPLOAD // 1048576))
        text = await asyncio.get_running_loop().run_in_executor(None, extract_text, path, name)
        store.write_json(path + ".meta", {"name": name, "size": size, "text": text, "ts": time.time()})
        return web.json_response({"id": fid, "name": name, "size": size, "readable": text is not None})

    async def download(self, req):
        ud = self.ud(req)
        fid = req.match_info["id"]
        try:
            path = ud.file_path(fid)
        except ValueError:
            return jerr(404, "file", "غير موجود.")
        meta = store.read_json(path + ".meta")
        if not meta or not os.path.exists(path):
            return jerr(404, "file", "غير موجود.")
        from urllib.parse import quote
        resp = web.FileResponse(path, headers={
            "Content-Type": "application/octet-stream",
            "Content-Disposition": "attachment; filename*=UTF-8''%s" % quote(meta["name"]),
            "Cache-Control": "private, no-store"})
        return resp

    # -------- memory

    async def memory_get(self, req):
        return web.json_response({"text": self.ud(req).memory()})

    async def memory_put(self, req):
        d = await body_json(req, 100000)
        self.ud(req).set_memory(str(d.get("text") or ""))
        return web.json_response({"ok": True})

    # -------- admin

    def need_admin(self, req):
        if not req["s"]["is_admin"]:
            raise web.HTTPForbidden(text="admin only")

    async def admin_users(self, req):
        self.need_admin(req)
        rows = self.db.q("SELECT id, username, is_admin, disabled, created, last_login, locked_until FROM users ORDER BY created")
        out = []
        for r in rows:
            d = dict(r)
            d["sessions"] = self.db.one("SELECT COUNT(*) n FROM sessions WHERE user_id=?", (r["id"],))["n"]
            d["devices"] = self.db.one("SELECT COUNT(*) n FROM devices WHERE user_id=? AND revoked=0", (r["id"],))["n"]
            try:
                d["disk"] = UserData(r["id"]).disk_usage()
            except Exception:
                d["disk"] = 0
            out.append(d)
        inv = self.db.q("SELECT created, expires, is_admin, used_at, note FROM invites WHERE used_by IS NULL AND expires>? ORDER BY created DESC", (now(),))
        return web.json_response({"users": out, "invites": [dict(r) for r in inv], "me": req["s"]["user_id"]})

    async def admin_invite(self, req):
        self.need_admin(req)
        d = await body_json(req, 5000)
        link = create_invite(self.db, bool(d.get("admin")), req["s"]["user_id"], str(d.get("note") or "")[:60], days=int(d.get("days") or 7))
        return web.json_response({"ok": True, "link": link})

    async def admin_action(self, req):
        self.need_admin(req)
        d = await body_json(req, 5000)
        uid, act = str(d.get("user") or ""), str(d.get("action") or "")
        u = self.db.one("SELECT * FROM users WHERE id=?", (uid,))
        if not u:
            return jerr(404, "user", "المستخدم غير موجود.")
        me = req["s"]["user_id"]
        if act == "disable":
            if uid == me:
                return jerr(400, "self", "ما تقدر توقف حسابك.")
            disable_user(self.db, uid)
            for j in self.engine.running(uid):
                j.stop.set()
        elif act == "enable":
            self.db.x("UPDATE users SET disabled=0, failed=0, locked_until=0 WHERE id=?", (uid,))
        elif act == "reset":
            return web.json_response({"ok": True, "link": create_reset(self.db, uid)})
        elif act == "logout":
            self.db.x("DELETE FROM sessions WHERE user_id=?", (uid,))
        elif act == "delete":
            if uid == me:
                return jerr(400, "self", "ما تقدر تحذف حسابك.")
            if str(d.get("confirm") or "") != u["username"]:
                return jerr(400, "confirm", "اكتب اسم المستخدم بالضبط عشان تأكد الحذف.")
            for j in self.engine.running(uid):
                j.stop.set()
            delete_user(self.db, uid)
        else:
            return jerr(400, "action", "أمر غير معروف.")
        self.db.audit(me, "admin_" + act, uid)
        return web.json_response({"ok": True})

    # -------- sync for the desktop app

    async def sync_state(self, req):
        ud = self.ud(req)
        chats = [{"id": c["id"], "rev": c["rev"], "updated": c["updated"]} for c in ud.list_chats()]
        busy = [j.cid for j in self.engine.running(ud.uid)]
        return web.json_response({"chats": chats, "deleted": ud.tombstones(), "memory": ud.memory_meta(), "busy": busy, "server": VERSION})

    async def sync_chat_get(self, req):
        ud = self.ud(req)
        try:
            c = ud.get_chat(req.match_info["id"])
        except ValueError:
            return jerr(400, "id", "bad id")
        if not c:
            return jerr(404, "chat", "not found")
        return web.json_response(c)

    async def sync_chat_put(self, req):
        """The desktop sends a chat with the revision it last saw. Same revision: it wins. Otherwise the longer history wins when one
        is the start of the other; a real conflict keeps the server copy and stores the desktop's as a separate chat."""
        ud = self.ud(req)
        cid = req.match_info["id"]
        try:
            ud.chat_path(cid)
        except ValueError:
            return jerr(400, "id", "bad id")
        incoming = await body_json(req, MAX_UPLOAD)
        base = int(incoming.pop("_base_rev", 0) or 0)
        incoming["id"] = cid
        if not isinstance(incoming.get("msgs"), list):
            return jerr(400, "msgs", "msgs missing")
        job = self.engine.jobs.get((ud.uid, cid))
        cur = ud.get_chat(cid)
        if cid in ud.tombstones() and not cur:
            return web.json_response({"result": "deleted"})
        if job and not job.done:
            return jerr(409, "busy", "a reply is being written on the server")
        if not cur or int(cur.get("_rev") or 0) == base:
            incoming["_rev"] = int((cur or {}).get("_rev") or 0)
            out = ud.put_chat(incoming)
            return web.json_response({"result": "saved", "rev": out["_rev"]})

        def sig(m):
            return (m.get("role"), sha256(json.dumps(m.get("content"), ensure_ascii=False, sort_keys=True)))

        a, b = [sig(m) for m in cur.get("msgs") or []], [sig(m) for m in incoming["msgs"]]
        if b[:len(a)] == a and len(b) >= len(a):
            incoming["_rev"] = cur["_rev"]
            if cur.get("renamed") and not incoming.get("renamed"):  # a name given on the web stays
                incoming["title"], incoming["renamed"] = cur.get("title"), True
            out = ud.put_chat(incoming)
            return web.json_response({"result": "saved", "rev": out["_rev"]})
        if a[:len(b)] == b:
            return web.json_response({"result": "server_newer", "rev": cur["_rev"], "chat": cur})
        copy_id = (cid[:60] + "-pc" + secrets.token_hex(3))
        incoming["id"] = copy_id
        incoming["title"] = (incoming.get("title") or "محادثة") + " (نسخة الجهاز)"
        incoming["_rev"] = 0
        ud.put_chat(incoming)
        return web.json_response({"result": "conflict", "rev": cur["_rev"], "chat": cur, "copy_id": copy_id})

    async def sync_chat_delete(self, req):
        ud = self.ud(req)
        try:
            ud.delete_chat(req.match_info["id"])
        except ValueError:
            return jerr(400, "id", "bad id")
        return web.json_response({"ok": True})

    async def sync_memory_get(self, req):
        ud = self.ud(req)
        return web.json_response(dict(ud.memory_meta(), text=ud.memory()))

    async def sync_memory_put(self, req):
        d = await body_json(req, 200000)
        ud = self.ud(req)
        if d.get("base_hash") and d["base_hash"] != ud.memory_meta()["hash"]:
            return web.json_response({"result": "server_newer", "text": ud.memory(), **ud.memory_meta()})
        ud.set_memory(str(d.get("text") or ""))
        return web.json_response({"result": "saved", **ud.memory_meta()})

    async def sync_file_get(self, req):
        return await self.download(req)

    # -------- startup

    def routes(self, app):
        r = app.router
        r.add_get("/healthz", self.healthz)
        r.add_get("/readyz", self.readyz)
        r.add_get("/", self.page)
        for p in ("/invite/{t}", "/reset/{t}", "/c/{id}", "/admin", "/settings", "/login"):
            r.add_get(p, self.page)
        r.add_static("/static/", STATIC, show_index=False, append_version=False)
        r.add_post("/api/login", self.login)
        r.add_post("/api/logout", self.logout)
        r.add_get("/api/me", self.me)
        r.add_post("/api/invite/info", self.invite_info)
        r.add_post("/api/invite", self.invite_use)
        r.add_post("/api/reset/info", self.reset_info)
        r.add_post("/api/reset", self.reset_use)
        r.add_post("/api/password", self.change_password)
        r.add_post("/api/settings", self.save_settings)
        r.add_get("/api/devices", self.devices)
        r.add_post("/api/devices", self.device_add)
        r.add_delete("/api/devices/{id}", self.device_del)
        r.add_get("/api/chats", self.chats)
        r.add_post("/api/chats", self.chat_new)
        r.add_get("/api/chats/{id}", self.chat_get)
        r.add_post("/api/chats/{id}", self.chat_patch)
        r.add_delete("/api/chats/{id}", self.chat_delete)
        r.add_post("/api/chats/{id}/send", self.send)
        r.add_post("/api/chats/{id}/stop", self.stop)
        r.add_get("/api/chats/{id}/stream", self.stream)
        r.add_post("/api/upload", self.upload)
        r.add_get("/api/files/{id}", self.download)
        r.add_get("/api/memory", self.memory_get)
        r.add_post("/api/memory", self.memory_put)
        r.add_get("/api/admin/users", self.admin_users)
        r.add_post("/api/admin/invite", self.admin_invite)
        r.add_post("/api/admin/action", self.admin_action)
        r.add_get("/api/sync/state", self.sync_state)
        r.add_get("/api/sync/chats/{id}", self.sync_chat_get)
        r.add_put("/api/sync/chats/{id}", self.sync_chat_put)
        r.add_delete("/api/sync/chats/{id}", self.sync_chat_delete)
        r.add_get("/api/sync/memory", self.sync_memory_get)
        r.add_put("/api/sync/memory", self.sync_memory_put)
        r.add_get("/api/sync/files/{id}", self.sync_file_get)


# ---------------------------------------------------------------- admin actions shared with the CLI

def create_invite(db, is_admin, by="", note="", days=7):
    tok = new_token(24)
    db.x("INSERT INTO invites(token_hash, is_admin, created_by, created, expires, note) VALUES(?,?,?,?,?,?)",
         (sha256(tok), 1 if is_admin else 0, by, now(), now() + max(1, min(days, 30)) * 86400, note))
    db.audit(by, "invite_created", "admin" if is_admin else "")
    return "%s/invite/%s" % (BASE_URL, tok)


def create_reset(db, uid, hours=24):
    tok = new_token(24)
    db.x("INSERT INTO resets(token_hash, user_id, created, expires) VALUES(?,?,?,?)", (sha256(tok), uid, now(), now() + hours * 3600))
    db.audit(uid, "reset_created")
    return "%s/reset/%s" % (BASE_URL, tok)


def disable_user(db, uid):
    db.x("UPDATE users SET disabled=1 WHERE id=?", (uid,))
    db.x("DELETE FROM sessions WHERE user_id=?", (uid,))
    db.x("UPDATE devices SET revoked=1 WHERE user_id=?", (uid,))


def delete_user(db, uid):
    import shutil
    disable_user(db, uid)
    shutil.rmtree(store.user_dir(uid), ignore_errors=True)
    db.x("DELETE FROM devices WHERE user_id=?", (uid,))
    db.x("DELETE FROM resets WHERE user_id=?", (uid,))
    db.x("DELETE FROM users WHERE id=?", (uid,))


# ---------------------------------------------------------------- main

def main():
    setup_logging()
    a = App()
    app = web.Application(middlewares=[a.mw], client_max_size=MAX_UPLOAD + 1024 * 1024)
    a.routes(app)

    async def on_start(_):
        await a.engine.start()
        a.ready = True
        log.info(json.dumps({"msg": "5belan server started", "version": VERSION, "listen": LISTEN}))

    async def on_stop(_):
        a.ready = False
        await a.engine.close()
        log.info(json.dumps({"msg": "5belan server stopped"}))

    app.on_startup.append(on_start)
    app.on_shutdown.append(on_stop)
    host, _, port = LISTEN.rpartition(":")
    web.run_app(app, host=host or "0.0.0.0", port=int(port), access_log=None, print=None, shutdown_timeout=20, handle_signals=True)


if __name__ == "__main__":
    main()
