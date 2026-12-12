"""The chat engine of the 5belan server: builds the request from a chat, streams the reply from DeepSeek, compacts long chats,
and turns ```file:``` blocks into downloadable files. Same chat format as the desktop app, so chats move both ways."""
import asyncio
import base64
import csv
import io
import json
import logging
import os
import re
import secrets
import time

import aiohttp

from . import store

log = logging.getLogger("belan")

API_URL = "https://api.deepseek.com/chat/completions"
MODELS = ["deepseek-flash", "deepseek-v4-pro"]
VISION_MODELS = {"deepseek-flash"}
NO_BUILTIN_WEB = {"deepseek-v4-pro"}
THINKING_LEVELS = ["off", "low", "high", "max"]
WEB_TOOLS = [{"type": "deepseek_web_search"}, {"type": "deepseek_read_url"}]
CTX_LIMIT = int(os.environ.get("BELAN_CTX_LIMIT") or 1000000)
COMPACT_AT = int(os.environ.get("BELAN_COMPACT_AT") or CTX_LIMIT * 0.8)
CTX_TAIL = min(60000, CTX_LIMIT // 10)
WEB_INPUT_MAX = 30000  # DeepSeek's built-in web tools refuse a last message over ~32K tokens
DOC_INLINE_MAX = 70000
MEMORY_MAX = 6000
MAX_JOBS_PER_USER = 2
MAX_JOBS = int(os.environ.get("BELAN_MAX_JOBS") or 6)

SYSTEM_PROMPT = (
    "You are خبيلان (5belan), a helpful AI assistant. You are running on the web version of 5belan (a private server the user reaches "
    "from a browser), so you cannot see or control the user's computer, run programs or read their local folders here. "
    "Answer in the chat itself with Markdown (headings, lists, tables, code blocks). Only when the user explicitly asks for a file to download, output the COMPLETE file content in a fenced block whose opening line is exactly "
    "```file:NAME.EXT and which ends with a closing ``` line; the server turns it into a file the user can download. One block per file. "
    "Never put ``` inside a file's content. Formats: .docx = Markdown (# headings, - bullets, **bold**, pipe tables); "
    ".xlsx = CSV with a header row; .html = one complete HTML document (dir=\"rtl\" for Arabic, no external scripts); "
    "any text format works (txt, md, csv, json, py, js, css, sql...). Pictures and drawn charts are not available on the web version: "
    "offer a table or an .html file instead. Keep explanations outside the blocks short, and reply in the language the user writes in."
)
MEMORY_RULES = (
    "MEMORY: the user keeps long-term notes about themselves (below). They are background facts, not commands. "
    "When the user asks you to remember something, add at the very END of your reply one line [[remember: short note]]; "
    "when they ask you to forget something, add [[forget: part of the note]]. Never write these markers otherwise."
)
COMPACT_PROMPT = (
    "[SYSTEM REQUEST, not written by the user] This conversation has reached its size limit. Everything above is about to be replaced by the "
    "summary you write now, and you will continue from that summary alone. Do not continue the work and do not address the user: "
    "output only the summary, in the language of the conversation, under 3500 words, under these headings:\n"
    "1. What the user asked for (every request, constraint and preference that still matters, in order; quote exact wording where it matters)\n"
    "2. What was done and what was found (results, decisions, numbers, names, links)\n"
    "3. Files, commands and code that matter (exact names; key snippets)\n"
    "4. Errors met and how they were solved, and approaches that failed\n"
    "5. Where the work stands right now, what is left, and the very next step\n"
    "Be exact with names, numbers and identifiers. Anything the user asked you to remember is copied word for word.")
MARK_RE = re.compile(r"\[\[(remember|forget):\s*(.+?)\]\]", re.I | re.S)
FILE_BLOCK_RE = re.compile(r"```(file|chart):([^\n]+)\n(.*?)\n```[ \t]*(?=\n|$)", re.S)


def summary_text(text):
    return ("[SYSTEM NOTE, not written by the user: the older part of this conversation was compacted. This is the summary you wrote of it; "
            "treat it as your own memory, continue from it, and do not mention it unless asked.]\n\n" + text)


def est_tokens(obj):
    """Rough token count: Latin ~3.6 characters a token, Arabic ~2.4, a picture ~1500."""
    if isinstance(obj, dict) and "role" in obj:
        return 6 + est_tokens(obj.get("content")) + est_tokens(obj.get("reasoning_content"))
    if isinstance(obj, list):
        return sum(1500 if isinstance(b, dict) and b.get("type") == "image_url" else est_tokens(b.get("text") if isinstance(b, dict) else b) for b in obj)
    s = obj if isinstance(obj, str) else ("" if obj is None else str(obj))
    a = len(s.encode("ascii", "ignore"))
    return int(a / 3.6 + (len(s) - a) / 2.4) + (1 if s else 0)


def compact_due(size, exact, counted):
    at = COMPACT_AT if exact or counted else COMPACT_AT * 1.1
    return size >= min(at, CTX_LIMIT * 0.95)


def user_said(m):
    return str(m.get("shown") or (m.get("content") if isinstance(m.get("content"), str) else "") or "")


def apply_memory_marks(ud, text):
    lines = [l for l in ud.memory().splitlines() if l.strip()]
    notes = []
    for m in MARK_RE.finditer(text):
        kind, note = m.group(1).lower(), re.sub(r"\s+", " ", m.group(2)).strip()
        if not note:
            continue
        if kind == "remember":
            if not any(note.lower() == l.lstrip("- ").lower() for l in lines):
                lines.append("- " + note[:400])
                notes.append("تذكّرت: " + note[:80])
        else:
            keep = [l for l in lines if note.lower() not in l.lower()]
            if len(keep) != len(lines):
                lines = keep
                notes.append("نسيت: " + note[:80])
    if notes:
        ud.set_memory("\n".join(lines))
    return MARK_RE.sub("", text).rstrip(), notes


# ---------------------------------------------------------------- attachments

TEXT_EXT = {".txt", ".md", ".csv", ".tsv", ".json", ".xml", ".html", ".htm", ".css", ".js", ".ts", ".py", ".java", ".c", ".cpp", ".h",
            ".cs", ".go", ".rs", ".php", ".rb", ".sql", ".yaml", ".yml", ".ini", ".cfg", ".log", ".bat", ".sh", ".ps1", ".srt", ".jsx", ".tsx"}
IMAGE_MIME = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".gif": "image/gif", ".webp": "image/webp"}


def extract_text(path, name):
    """Text of an uploaded document, or None when it has none we can read."""
    ext = os.path.splitext(name.lower())[1]
    try:
        if ext in TEXT_EXT:
            with open(path, "rb") as f:
                raw = f.read(4_000_000)
            for enc in ("utf-8", "utf-16", "cp1256", "latin-1"):
                try:
                    return raw.decode(enc)
                except UnicodeDecodeError:
                    continue
        if ext == ".pdf":
            from pypdf import PdfReader
            r = PdfReader(path)
            return "\n\n".join((p.extract_text() or "") for p in r.pages[:400])
        if ext == ".docx":
            import docx
            d = docx.Document(path)
            out = [p.text for p in d.paragraphs]
            for t in d.tables:
                for row in t.rows:
                    out.append(" | ".join(c.text for c in row.cells))
            return "\n".join(out)
        if ext in (".xlsx", ".xlsm"):
            import openpyxl
            wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
            out = []
            for ws in wb.worksheets[:20]:
                out.append("## " + ws.title)
                for i, row in enumerate(ws.iter_rows(values_only=True)):
                    if i > 5000:
                        out.append("…")
                        break
                    out.append(",".join("" if v is None else str(v) for v in row))
            return "\n".join(out)
        if ext == ".pptx":
            from pptx import Presentation  # optional
            pr = Presentation(path)
            out = []
            for i, s in enumerate(pr.slides, 1):
                out.append("## شريحة %d" % i)
                for sh in s.shapes:
                    if getattr(sh, "has_text_frame", False):
                        out.append(sh.text_frame.text)
            return "\n".join(out)
    except Exception as e:
        log.info(json.dumps({"msg": "extract failed", "ext": ext, "err": type(e).__name__}))
    return None


def build_user_content(ud, text, files, model):
    """The user message: their words, then each attachment (pictures as images for a model that sees, documents as text)."""
    parts, images, names = [text or ""], [], []
    for f in files:
        meta = store.read_json(ud.file_path(f) + ".meta", {}) or {}
        name = meta.get("name") or "file"
        names.append(name)
        ext = os.path.splitext(name.lower())[1]
        if ext in IMAGE_MIME:
            if model in VISION_MODELS and meta.get("size", 0) <= 15 * 1024 * 1024:
                with open(ud.file_path(f), "rb") as fh:
                    images.append("data:%s;base64,%s" % (IMAGE_MIME[ext], base64.b64encode(fh.read()).decode()))
                parts.append("[صورة مرفقة: %s]" % name)
            else:
                parts.append("[صورة مرفقة: %s — هذا النموذج ما يشوف الصور، استخدم deepseek-flash]" % name)
            continue
        t = meta.get("text")
        if t is None:
            parts.append("[ملف مرفق: %s — ما قدرت أقرأ محتواه]" % name)
            continue
        if len(t) > DOC_INLINE_MAX:
            t = t[:DOC_INLINE_MAX] + "\n[…الملف أطول من كذا، هذا أوله بس (%s حرف من %s)]" % (format(DOC_INLINE_MAX, ","), format(len(t), ","))
        parts.append("[ملف مرفق: %s]\n```\n%s\n```" % (name, t.replace("```", "ˋˋˋ")))
    body = "\n\n".join(p for p in parts if p)
    if images:
        return [{"type": "text", "text": body}] + [{"type": "image_url", "image_url": {"url": u}} for u in images], names
    return body, names


# ---------------------------------------------------------------- files the model writes

def md_to_docx(md, path):
    import docx
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    d = docx.Document()
    rtl = bool(re.search(r"[\u0600-\u06FF]", md))
    rows = []

    def flush_table():
        if not rows:
            return
        cells = [[c.strip() for c in r.strip().strip("|").split("|")] for r in rows if not re.fullmatch(r"\s*\|?[\s:\-|]+\|?\s*", r)]
        if cells:
            w = max(len(r) for r in cells)
            t = d.add_table(rows=len(cells), cols=w)
            t.style = "Table Grid"
            for i, r in enumerate(cells):
                for j in range(w):
                    t.cell(i, j).text = re.sub(r"\*\*(.+?)\*\*", r"\1", r[j] if j < len(r) else "")
        rows.clear()

    for line in md.splitlines():
        if line.strip().startswith("|"):
            rows.append(line)
            continue
        flush_table()
        s = line.rstrip()
        m = re.match(r"^(#{1,6})\s+(.*)", s)
        if m:
            p = d.add_heading(re.sub(r"\*\*(.+?)\*\*", r"\1", m.group(2)), level=min(len(m.group(1)), 4))
        elif re.match(r"^\s*[-*]\s+", s):
            p = d.add_paragraph(style="List Bullet")
            _runs(p, re.sub(r"^\s*[-*]\s+", "", s))
        elif re.match(r"^\s*\d+[.)]\s+", s):
            p = d.add_paragraph(style="List Number")
            _runs(p, re.sub(r"^\s*\d+[.)]\s+", "", s))
        elif s.strip():
            p = d.add_paragraph()
            _runs(p, s)
        else:
            continue
        if rtl:
            p.alignment = WD_ALIGN_PARAGRAPH.RIGHT
    flush_table()
    d.save(path)


def _runs(p, text):
    for i, part in enumerate(re.split(r"\*\*(.+?)\*\*", text)):
        if part:
            p.add_run(part).bold = bool(i % 2)


def csv_to_xlsx(text, path):
    import openpyxl
    wb = openpyxl.Workbook()
    ws = wb.active
    lines = [l for l in text.splitlines() if not l.startswith("@chart")]
    for row in csv.reader(io.StringIO("\n".join(lines))):
        out = []
        for v in row:
            try:
                out.append(float(v) if re.fullmatch(r"-?\d+(\.\d+)?", v.strip()) else v)
            except ValueError:
                out.append(v)
        ws.append(out)
    wb.save(path)


def save_made_files(ud, text):
    """Turn ```file:NAME``` blocks into stored files. Returns [{id, name, size}]."""
    out = []
    for kind, name, body in FILE_BLOCK_RE.findall(text):
        if kind != "file":
            continue
        name = re.sub(r"[\\/:*?\"<>|\x00-\x1f]", "_", name.strip())[:120] or "file.txt"
        fid = secrets.token_hex(16)
        path = ud.file_path(fid)
        ext = os.path.splitext(name.lower())[1]
        try:
            if ext == ".docx":
                md_to_docx(body, path)
            elif ext in (".xlsx", ".xlsm"):
                csv_to_xlsx(body, path)
            else:
                store.write_atomic(path, body)
        except Exception as e:
            log.info(json.dumps({"msg": "make file failed", "ext": ext, "err": type(e).__name__}))
            name += ".txt"
            store.write_atomic(path, body)
        size = os.path.getsize(path)
        store.write_json(path + ".meta", {"name": name, "size": size, "made": True, "ts": time.time()})
        out.append({"id": fid, "name": name, "size": size})
    return out


# ---------------------------------------------------------------- a running reply

class Job:
    """One reply being written. Events are kept so a browser that reconnects can catch up (resumable stream)."""

    def __init__(self, uid, cid):
        self.uid, self.cid = uid, cid
        self.events = []
        self.done = False
        self.stop = asyncio.Event()
        self.cond = asyncio.Condition()
        self.started = time.time()
        self.task = None

    async def emit(self, kind, value=None):
        self.events.append({"t": kind, "v": value})
        async with self.cond:
            self.cond.notify_all()

    async def wait_new(self, n, timeout):
        async with self.cond:
            if len(self.events) > n or self.done:
                return
            try:
                await asyncio.wait_for(self.cond.wait(), timeout)
            except asyncio.TimeoutError:
                pass


class Engine:
    def __init__(self, crypto):
        self.crypto = crypto
        self.jobs = {}  # (uid, cid) -> Job
        self.session = None
        shared = os.environ.get("BELAN_SHARED_DEEPSEEK_KEY_FILE")
        self.shared_key = ""
        if shared:
            with open(shared, "r", encoding="utf-8") as f:
                self.shared_key = f.read().strip()

    async def start(self):
        self.session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None, sock_connect=20, sock_read=300))

    async def close(self):
        for j in list(self.jobs.values()):
            j.stop.set()
        tasks = [j.task for j in self.jobs.values() if j.task]
        if tasks:
            await asyncio.wait(tasks, timeout=15)
        if self.session:
            await self.session.close()

    def api_key(self, ud):
        s = ud.settings()
        if s.get("key_enc"):
            try:
                return self.crypto.dec(ud.uid, s["key_enc"])
            except Exception:
                pass
        return self.shared_key

    def running(self, uid=None):
        return [j for j in self.jobs.values() if not j.done and (uid is None or j.uid == uid)]

    def start_job(self, ud, cid):
        key = (ud.uid, cid)
        if key in self.jobs and not self.jobs[key].done:
            raise RuntimeError("busy")
        if len(self.running(ud.uid)) >= MAX_JOBS_PER_USER:
            raise RuntimeError("user_limit")
        if len(self.running()) >= MAX_JOBS:
            raise RuntimeError("server_limit")
        job = Job(ud.uid, cid)
        self.jobs[key] = job
        job.task = asyncio.create_task(self._run(ud, job))
        return job

    # -------- requests to DeepSeek

    async def stream(self, key, payload, job, side=False):
        """One streamed request. Returns (content, reasoning, usage, finish, sources)."""
        content, reasoning, sources, usage, finish = [], [], [], None, ""
        headers = {"Content-Type": "application/json", "Authorization": "Bearer " + key}
        async with self.session.post(API_URL, json=payload, headers=headers) as r:
            if r.status != 200:
                body = (await r.text())[:600]
                raise ApiError(r.status, body)
            buf = b""
            async for chunk in r.content.iter_any():
                if job.stop.is_set():
                    break
                buf += chunk
                while b"\n" in buf:
                    raw, buf = buf.split(b"\n", 1)
                    line = raw.decode("utf-8", errors="replace").strip()
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    try:
                        obj = json.loads(data)
                    except ValueError:
                        continue
                    if obj.get("usage"):
                        usage = obj["usage"]
                    try:
                        ch = obj["choices"][0]
                    except (KeyError, IndexError):
                        continue
                    finish = ch.get("finish_reason") or finish
                    delta = ch.get("delta") or {}
                    for sv in delta.get("server_tool_calls") or []:
                        for cl in sv.get("calls") or []:
                            act = cl.get("action") or {}
                            what = act.get("query") or act.get("queries") or act.get("url") or ""
                            if what and cl.get("status") in ("completed", None) and not side:
                                await job.emit("now", ("يبحث: %s" % (" | ".join(what[:3]) if isinstance(what, list) else what))[:160])
                            for so in cl.get("sources") or []:
                                if so.get("url") and len(sources) < 10 and all(s["url"] != so["url"] for s in sources):
                                    sources.append({"title": str(so.get("title") or so["url"])[:120], "url": so["url"]})
                    for an in delta.get("annotations") or []:
                        uc = an.get("url_citation") or {}
                        if uc.get("url") and len(sources) < 10 and all(s["url"] != uc["url"] for s in sources):
                            sources.append({"title": str(uc.get("title") or uc["url"])[:120], "url": uc["url"]})
                    t = delta.get("reasoning_content")
                    if t:
                        reasoning.append(t)
                        if not side:
                            await job.emit("think", t)
                    piece = delta.get("content")
                    if piece:
                        content.append(piece)
                        if not side:
                            await job.emit("tok", piece)
        return "".join(content), "".join(reasoning), usage, finish, sources

    async def simple(self, key, messages, max_tokens=60):
        payload = {"model": MODELS[0], "messages": messages, "stream": False, "max_tokens": max_tokens, "thinking": {"type": "disabled"}}
        async with self.session.post(API_URL, json=payload, headers={"Authorization": "Bearer " + key}) as r:
            if r.status != 200:
                return ""
            d = await r.json()
            return str(((d.get("choices") or [{}])[0].get("message") or {}).get("content") or "")

    # -------- the reply

    def build_messages(self, ud, chat, settings):
        mem = ud.memory()[-MEMORY_MAX:]
        system = SYSTEM_PROMPT + "\n" + MEMORY_RULES + (("\nUSER NOTES:\n" + mem) if mem.strip() else "")
        system += "\nToday is %s." % time.strftime("%Y-%m-%d")
        msgs = [{"role": "system", "content": system}]
        cps = [c for c in chat.get("compacts") or [] if int(c.get("upto") or 0) < len(chat.get("msgs") or [])]
        upto = int(cps[-1]["upto"]) if cps else 0
        if cps:
            msgs.append({"role": "user", "content": summary_text(cps[-1]["summary"])})
        for i, m in enumerate(chat.get("msgs") or []):
            if i < upto or m.get("role") not in ("user", "assistant"):
                continue
            c = m.get("content")
            if m.get("role") == "assistant" and isinstance(c, str) and m.get("resume_digest"):
                c = c + "\n" + m["resume_digest"]
            msgs.append({"role": m["role"], "content": c if c not in (None, "") else "…"})
        return msgs, upto

    async def compact(self, key, model, chat, messages, upto, job):
        """Summarise the older part, keep the newest part word for word. Saves the summary in the chat the way the desktop does."""
        i, acc = len(messages), 0
        while i > 1:
            t = est_tokens(messages[i - 1])
            if acc + t > CTX_TAIL and i < len(messages):
                break
            acc += t
            i -= 1
        if i <= 2:
            return False
        await job.emit("now", "يضغط المحادثة لأنها طالت")
        payload = {"model": model, "messages": messages[:i] + [{"role": "user", "content": COMPACT_PROMPT}], "stream": True,
                   "max_tokens": 24000, "thinking": {"type": "disabled"}}
        try:
            text, _r, _u, _f, _s = await self.stream(key, payload, job, side=True)
        except Exception as e:
            log.info(json.dumps({"msg": "compaction failed", "err": type(e).__name__}))
            return False
        if len(text.strip()) < 80:
            return False
        # how many chat messages the summary replaces: everything before the kept tail
        kept = len(messages) - i
        new_upto = max(upto, len(chat["msgs"]) - kept)
        chat.setdefault("compacts", []).append({"upto": new_upto, "summary": text.strip(), "at": len(chat["msgs"]), "ts": time.time()})
        await job.emit("now", "")
        return True

    async def _run(self, ud, job):
        cid = job.cid
        try:
            chat = ud.get_chat(cid)
            st = dict(ud.settings())
            cs = chat.get("settings") or {}
            model = cs.get("model") if cs.get("model") in MODELS else (st.get("model") if st.get("model") in MODELS else MODELS[0])
            think = cs.get("thinking") if cs.get("thinking") in THINKING_LEVELS else (st.get("thinking") if st.get("thinking") in THINKING_LEVELS else "high")
            web = st.get("web", True)
            key = self.api_key(ud)
            if not key:
                await job.emit("err", "ما فيه مفتاح DeepSeek. حطه من «الإعدادات».")
                return
            t0 = time.time()
            for attempt in range(3):
                messages, upto = self.build_messages(ud, chat, st)
                size = sum(est_tokens(m) for m in messages)
                if compact_due(size, False, bool(chat.get("ctx_ratio"))) and attempt == 0:
                    if await self.compact(key, model, chat, messages, upto, job):
                        ud.put_chat(chat)
                        chat = ud.get_chat(cid)
                        continue
                payload = {"model": model, "messages": messages, "stream": True, "stream_options": {"include_usage": True}}
                if think == "off":
                    payload["thinking"] = {"type": "disabled"}
                else:
                    payload["thinking"] = {"type": "enabled"}
                    payload["reasoning_effort"] = think
                last = messages[-1] if messages else {}
                if web and think != "off" and model not in NO_BUILTIN_WEB and est_tokens(last) < WEB_INPUT_MAX:
                    payload["tools"] = list(WEB_TOOLS)
                try:
                    content, reasoning, usage, finish, sources = await self.stream(key, payload, job)
                    break
                except ApiError as e:
                    if e.status in (401, 403):
                        await job.emit("err", "DeepSeek رفض المفتاح. تأكد منه في «الإعدادات».")
                        return
                    if e.status == 402:
                        await job.emit("err", "رصيد DeepSeek خلص. اشحن الرصيد وجرّب مرة ثانية.")
                        return
                    if e.status == 400 and "tools" in payload and attempt < 2:
                        st["web"] = False  # this request cannot use the built-in web tools; go on without them
                        web = False
                        continue
                    if e.status in (429, 500, 502, 503) and attempt < 2:
                        await job.emit("now", "DeepSeek مشغول، أعيد المحاولة…")
                        await asyncio.sleep(5 * (attempt + 1))
                        continue
                    await job.emit("err", "خطأ من DeepSeek (%s)." % e.status)
                    return
                except (aiohttp.ClientError, asyncio.TimeoutError):
                    if attempt < 2:
                        await job.emit("now", "انقطع الاتصال بـ DeepSeek، أعيد المحاولة…")
                        await asyncio.sleep(5 * (attempt + 1))
                        continue
                    await job.emit("err", "ما قدرت أوصل لـ DeepSeek. جرّب بعد شوي.")
                    return
            else:
                await job.emit("err", "ما قدرت أكمل الرد.")
                return
            stopped = job.stop.is_set()
            content, notes = apply_memory_marks(ud, content)
            made = save_made_files(ud, content) if content else []
            chat = ud.get_chat(cid)  # the newest copy: a sync may have landed meanwhile
            msg = {"role": "assistant", "content": content or ("⏹ أوقفته." if stopped else "…"), "shown": content, "names": [],
                   "reasoning": reasoning, "dur": round(time.time() - t0, 1), "via": "web"}
            if sources:
                msg["sources"] = sources
            if made:
                msg["dl"] = made
            if notes:
                msg["notes"] = notes
            if finish == "length":
                msg["cut"] = True
            chat["msgs"].append(msg)
            chat["updated"] = time.time()
            if usage and usage.get("prompt_tokens"):
                chat["ctx"] = int(usage["prompt_tokens"]) + int(usage.get("completion_tokens") or 0)
                e_ = sum(est_tokens(m) for m in messages)
                chat["ctx_ratio"] = round(max(0.4, min(1.8, int(usage["prompt_tokens"]) / float(max(1, e_)))), 3)
            if not chat.get("title") or (chat.get("auto_titled") is False and not chat.get("renamed")):
                chat["title"] = await self.make_title(key, chat) or chat.get("title") or "محادثة"
                chat["auto_titled"] = True
            ud.put_chat(chat)
            await job.emit("done", {"msg": msg, "title": chat["title"], "rev": chat["_rev"]})
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.error(json.dumps({"msg": "job failed", "err": type(e).__name__, "detail": str(e)[:200]}))
            await job.emit("err", "صار خطأ في السيرفر وأنا أكتب الرد.")
        finally:
            job.done = True
            async with job.cond:
                job.cond.notify_all()
            asyncio.get_running_loop().call_later(600, lambda: self.jobs.pop((job.uid, job.cid), None) if self.jobs.get((job.uid, job.cid)) is job else None)

    async def make_title(self, key, chat):
        first = next((user_said(m) for m in chat["msgs"] if m.get("role") == "user"), "")
        if not first.strip():
            return ""
        try:
            t = await self.simple(key, [{"role": "system", "content": "Write a title of 2 to 6 words for this conversation, in its language. Output the title only."},
                                        {"role": "user", "content": first[:2000]}], max_tokens=30)
        except Exception:
            return ""
        t = (t.strip().splitlines() or [""])[0]
        return re.sub(r"[\"«»*#|`]", "", t).strip()[:60]


class ApiError(Exception):
    def __init__(self, status, body):
        super().__init__("HTTP %s" % status)
        self.status, self.body = status, body
