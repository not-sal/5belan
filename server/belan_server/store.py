"""Storage for the 5belan server: accounts and sessions in SQLite, each user's chats and files in their own folder.

Layout under BELAN_DATA_ROOT (default /data):
  system/belan.db                     accounts, invites, sessions, devices, reset links, audit log (SQLite, WAL)
  users/<user-id>/chats/<chat-id>.json one chat each, written atomically
  users/<user-id>/memory.md           long-term notes
  users/<user-id>/settings.json       model and thinking defaults, the DeepSeek key (encrypted)
  users/<user-id>/files/<random>      uploaded files
  users/<user-id>/tombstones.json     chats deleted on any device, so the delete reaches the others
"""
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import struct
import threading
import time

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

SCHEMA_VERSION = 1


def env(name, default=""):
    return os.environ.get(name, default)


DATA_ROOT = env("BELAN_DATA_ROOT", "/data")


def system_dir():
    return os.path.join(DATA_ROOT, "system")


def user_dir(uid):
    if not re.fullmatch(r"u[0-9a-f]{16}", uid or ""):
        raise ValueError("bad user id")
    return os.path.join(DATA_ROOT, "users", uid)


def now():
    return int(time.time())


def sha256(s):
    return hashlib.sha256(s.encode("utf-8") if isinstance(s, str) else s).hexdigest()


def new_token(n=32):
    return secrets.token_urlsafe(n)


# ---------------------------------------------------------------- atomic files

def write_atomic(path, data):
    """Temp file, fsync, rename: a backup never sees half a file."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = "%s.%s.tmp" % (path, secrets.token_hex(4))
    with open(tmp, "wb") as f:
        f.write(data if isinstance(data, bytes) else data.encode("utf-8"))
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def write_json(path, obj):
    write_atomic(path, json.dumps(obj, ensure_ascii=False, separators=(",", ":")))


def read_json(path, default=None):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


# ---------------------------------------------------------------- secrets at rest

def _read_key_file(var):
    p = env(var)
    if not p:
        return None
    with open(p, "rb") as f:
        raw = f.read().strip()
    try:
        key = base64.b64decode(raw, validate=True)
    except Exception:
        key = raw
    if len(key) != 32:
        key = hashlib.sha256(raw).digest()  # any long random secret works; 32 base64 bytes is the documented form
    return key


class Crypto:
    """AES-256-GCM with the user id as associated data, so a secret cannot be copied to another account."""

    def __init__(self):
        self.key = _read_key_file("BELAN_MASTER_KEY_FILE")
        self.old = _read_key_file("BELAN_MASTER_KEY_OLD_FILE")
        if not self.key:
            raise SystemExit("BELAN_MASTER_KEY_FILE is not set")

    def enc(self, uid, text):
        if not text:
            return ""
        nonce = os.urandom(12)
        ct = AESGCM(self.key).encrypt(nonce, text.encode("utf-8"), uid.encode())
        return "v1:" + base64.b64encode(nonce + ct).decode()

    def dec(self, uid, blob):
        if not blob:
            return ""
        raw = base64.b64decode(blob.split(":", 1)[1])
        for k in (self.key, self.old):
            if not k:
                continue
            try:
                return AESGCM(k).decrypt(raw[:12], raw[12:], uid.encode()).decode("utf-8")
            except Exception:
                continue
        raise ValueError("cannot decrypt")


def session_key():
    k = _read_key_file("BELAN_SESSION_KEY_FILE")
    if not k:
        raise SystemExit("BELAN_SESSION_KEY_FILE is not set")
    return k


# ---------------------------------------------------------------- TOTP (RFC 6238, 30 s, 6 digits, SHA-1)

def totp_new_secret():
    return base64.b32encode(os.urandom(20)).decode().rstrip("=")


def totp_at(secret, step):
    key = base64.b32decode(secret + "=" * (-len(secret) % 8))
    h = hmac.new(key, struct.pack(">Q", step), hashlib.sha1).digest()
    o = h[-1] & 15
    return "%06d" % ((struct.unpack(">I", h[o:o + 4])[0] & 0x7FFFFFFF) % 1000000)


def totp_check(secret, code, last_step=0):
    """The matching time step (to refuse a code used twice), or 0."""
    code = re.sub(r"\D", "", code or "")
    if len(code) != 6 or not secret:
        return 0
    cur = int(time.time() // 30)
    for st in (cur, cur - 1, cur + 1):
        if st > last_step and hmac.compare_digest(totp_at(secret, st), code):
            return st
    return 0


# ---------------------------------------------------------------- database

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS users (
  id TEXT PRIMARY KEY, username TEXT UNIQUE COLLATE NOCASE, pw_hash TEXT, totp_enc TEXT, totp_step INTEGER DEFAULT 0,
  is_admin INTEGER DEFAULT 0, disabled INTEGER DEFAULT 0, failed INTEGER DEFAULT 0, locked_until INTEGER DEFAULT 0,
  created INTEGER, last_login INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS invites (
  token_hash TEXT PRIMARY KEY, is_admin INTEGER DEFAULT 0, created_by TEXT, created INTEGER, expires INTEGER,
  used_by TEXT, used_at INTEGER, note TEXT);
CREATE TABLE IF NOT EXISTS resets (
  token_hash TEXT PRIMARY KEY, user_id TEXT, created INTEGER, expires INTEGER, used_at INTEGER, redo_2fa INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS sessions (
  id_hash TEXT PRIMARY KEY, user_id TEXT, csrf TEXT, created INTEGER, last_seen INTEGER, expires INTEGER, ip TEXT, agent TEXT);
CREATE TABLE IF NOT EXISTS devices (
  id TEXT PRIMARY KEY, user_id TEXT, name TEXT, token_hash TEXT UNIQUE, created INTEGER, last_used INTEGER DEFAULT 0,
  revoked INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS audit (ts INTEGER, user_id TEXT, action TEXT, detail TEXT);
CREATE INDEX IF NOT EXISTS sessions_user ON sessions(user_id);
CREATE INDEX IF NOT EXISTS devices_user ON devices(user_id);
"""


class DB:
    def __init__(self, path=None):
        self.path = path or os.path.join(system_dir(), "belan.db")
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self.lock = threading.RLock()
        self.c = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self.c.row_factory = sqlite3.Row
        self.c.execute("PRAGMA journal_mode=WAL")
        self.c.execute("PRAGMA synchronous=FULL")
        self.c.execute("PRAGMA foreign_keys=ON")
        self.migrate()

    def migrate(self):
        with self.lock:
            self.c.executescript(SCHEMA)
            row = self.c.execute("SELECT v FROM meta WHERE k='schema'").fetchone()
            have = int(row["v"]) if row else 0
            if have > SCHEMA_VERSION:
                raise SystemExit("data schema %d is newer than this version knows (%d): refusing to start" % (have, SCHEMA_VERSION))
            # future migrations go here: if have < 2: ...
            self.c.execute("INSERT OR REPLACE INTO meta(k, v) VALUES('schema', ?)", (str(SCHEMA_VERSION),))

    def q(self, sql, args=()):
        with self.lock:
            return self.c.execute(sql, args).fetchall()

    def one(self, sql, args=()):
        with self.lock:
            return self.c.execute(sql, args).fetchone()

    def x(self, sql, args=()):
        with self.lock:
            cur = self.c.execute(sql, args)
            return cur.rowcount

    def audit(self, uid, action, detail=""):
        self.x("INSERT INTO audit VALUES(?,?,?,?)", (now(), uid or "", action, str(detail)[:300]))

    def backup(self, dest):
        os.makedirs(os.path.dirname(os.path.abspath(dest)), exist_ok=True)
        with self.lock:
            out = sqlite3.connect(dest)
            self.c.backup(out)
            out.close()


# ---------------------------------------------------------------- one user's folder

CHAT_ID_RE = re.compile(r"^[A-Za-z0-9_\-]{1,80}$")


class UserData:
    def __init__(self, uid):
        self.uid = uid
        self.root = user_dir(uid)
        self.chats_dir = os.path.join(self.root, "chats")
        self.files_dir = os.path.join(self.root, "files")
        os.makedirs(self.chats_dir, exist_ok=True)
        os.makedirs(self.files_dir, exist_ok=True)

    def chat_path(self, cid):
        if not CHAT_ID_RE.match(cid or ""):
            raise ValueError("bad chat id")
        return os.path.join(self.chats_dir, cid + ".json")

    def list_chats(self):
        out = []
        for n in os.listdir(self.chats_dir):
            if not n.endswith(".json"):
                continue
            c = read_json(os.path.join(self.chats_dir, n))
            if not isinstance(c, dict):
                continue
            last = next((m for m in reversed(c.get("msgs") or []) if m.get("role") in ("user", "assistant")), None)
            out.append({"id": c.get("id"), "title": c.get("title") or "", "updated": c.get("updated") or 0,
                        "pinned": bool(c.get("pinned")), "archived": bool(c.get("archived")), "rev": c.get("_rev", 0),
                        "n": len(c.get("msgs") or []),
                        "preview": str((last or {}).get("shown") or (last or {}).get("content") or "")[:120] if last else ""})
        out.sort(key=lambda x: (not x["pinned"], -float(x["updated"] or 0)))
        return out

    def get_chat(self, cid):
        return read_json(self.chat_path(cid))

    def put_chat(self, chat):
        chat["_rev"] = int(chat.get("_rev") or 0) + 1
        chat["_srv_updated"] = time.time()
        write_json(self.chat_path(chat["id"]), chat)
        return chat

    def delete_chat(self, cid):
        try:
            os.remove(self.chat_path(cid))
        except FileNotFoundError:
            pass
        t = self.tombstones()
        t[cid] = time.time()
        write_json(os.path.join(self.root, "tombstones.json"), t)

    def tombstones(self):
        t = read_json(os.path.join(self.root, "tombstones.json"), {})
        cut = time.time() - 180 * 86400
        return {k: v for k, v in t.items() if v > cut}

    def memory(self):
        try:
            with open(os.path.join(self.root, "memory.md"), "r", encoding="utf-8") as f:
                return f.read()
        except OSError:
            return ""

    def memory_meta(self):
        p = os.path.join(self.root, "memory.md")
        return {"updated": os.path.getmtime(p) if os.path.exists(p) else 0, "hash": sha256(self.memory())}

    def set_memory(self, text):
        write_atomic(os.path.join(self.root, "memory.md"), (text or "").strip()[:40000] + "\n")

    def settings(self):
        return read_json(os.path.join(self.root, "settings.json"), {}) or {}

    def save_settings(self, s):
        write_json(os.path.join(self.root, "settings.json"), s)

    def file_path(self, fid):
        if not re.fullmatch(r"[0-9a-f]{32}", fid or ""):
            raise ValueError("bad file id")
        return os.path.join(self.files_dir, fid)

    def disk_usage(self):
        n = 0
        for d, _, fs in os.walk(self.root):
            for f in fs:
                try:
                    n += os.path.getsize(os.path.join(d, f))
                except OSError:
                    pass
        return n
