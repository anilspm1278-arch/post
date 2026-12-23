import os
import re
import json
import time
import uuid
import threading
from collections import deque
from datetime import datetime
from flask import Flask, request, jsonify, Response
from curl_cffi import requests as creq

# ═══════════════════════════════════════════════════════════
#  AYUSH FB COMMANDER — Premium Flask Server v6
#  ~ Power Off Mahakal 🔱
#  Chhote chunks (10-12 words) + Photo URL comment support
# ═══════════════════════════════════════════════════════════

app = Flask(__name__)
PORT = int(os.environ.get("PORT", 3000))
UA = (
    "Mozilla/5.0 (Linux; Android 11; RMX2144 Build/RKQ1.201217.002; wv) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/124.0.0.0 "
    "Mobile Safari/537.36 [FB_IAB/FB4A;FBAV/375.1.0.28.111;]"
)

tasks = {}
tasks_lock = threading.Lock()

logs_buf = deque(maxlen=1500)
logs_lock = threading.Lock()
_log_seq = 0
_orig_print = print


def ts():
    return datetime.now().strftime("%H:%M:%S")


def log(level, msg):
    global _log_seq
    with logs_lock:
        _log_seq += 1
        entry = {"seq": _log_seq, "time": ts(), "level": level, "msg": str(msg)}
        logs_buf.append(entry)
    _orig_print(f"[{entry['time']}] [{level}] {entry['msg']}")


def fmt_uptime(ms):
    s = int(ms // 1000)
    d = s // 86400
    h = (s % 86400) // 3600
    m = (s % 3600) // 60
    sc = s % 60
    return f"{d:02d}:{h:02d}:{m:02d}:{sc:02d}"


def make_id():
    return uuid.uuid4().hex[:10]


# ─── Comment Chunk Splitter (No More Long Error) ─────────────

def clean_text(text):
    text = str(text or "")
    text = text.replace("\r", " ").replace("\n", " ")
    text = re.sub(r"\s+", " ", text).strip()
    return text


def split_into_chunks(text, words_per_chunk=12, max_chars=220):
    """
    Long comment ko 10-12 word ke chhote chunks me todta hai.
    Har chunk alag comment ban kar jayega.
    """
    text = clean_text(text)
    if not text:
        return []
    words = text.split()
    chunks = []
    cur = []
    cur_len = 0

    for w in words:
        add_len = len(w) + (1 if cur else 0)
        if cur and (len(cur) >= words_per_chunk or cur_len + add_len > max_chars):
            chunks.append(" ".join(cur))
            cur = [w]
            cur_len = len(w)
        else:
            cur.append(w)
            cur_len += add_len

    if cur:
        chunks.append(" ".join(cur))

    return chunks


# ─── FB Error Decoder ────────────────────────────────────────

FB_ERROR_MAP = {
    (190, 458): "Session expired (app logout)",
    (190, 460): "Password changed — cookie dead",
    (190, 463): "Session expired — fresh cookie lo",
    (190, 467): "Invalid session token",
    (190, None): "Access token expired / invalid",
    (10, None): "Permission denied (app not authorized)",
    (100, None): "Invalid parameter (post ID / photo URL galat)",
    (200, None): "Permission error — comment ki ijaazat nahi",
    (368, None): "Temporarily blocked — spam/rate limit",
    (506, None): "Duplicate comment — same text pehle bhej diya",
    (613, None): "Rate limit — thoda ruk ke try karo",
    (1701, 1446011): "Post/comment bahut lamba (chunk chhota karke retry karo)",
}


def decode_fb_error(err):
    if not isinstance(err, dict):
        return f"Unknown error: {str(err)[:200]}"
    code = err.get("code")
    sub = err.get("error_subcode")
    msg = err.get("message", "no message")
    typ = err.get("type", "")
    trace = err.get("fbtrace_id", "")

    reason = FB_ERROR_MAP.get((code, sub)) or FB_ERROR_MAP.get((code, None)) or msg
    parts = [f"code={code}"]
    if sub:
        parts.append(f"sub={sub}")
    if typ:
        parts.append(f"type={typ}")
    parts.append(f"reason='{reason}'")
    if msg and msg != reason:
        parts.append(f"raw='{msg[:120]}'")
    if trace:
        parts.append(f"trace={trace[:10]}")
    return " | ".join(parts)


# ─── Cookie & Token Helpers ──────────────────────────────────

def parse_cookie_to_dict(raw):
    raw = (raw or "").strip()
    if not raw:
        return {}
    if raw.startswith("["):
        try:
            arr = json.loads(raw)
            out = {}
            for c in arr:
                if isinstance(c, dict):
                    k = c.get("key") or c.get("name")
                    v = c.get("value")
                    if k and v is not None:
                        out[str(k)] = str(v)
            return out
        except Exception:
            pass
    out = {}
    for part in raw.split(";"):
        part = part.strip()
        if "=" in part:
            k, v = part.split("=", 1)
            k, v = k.strip(), v.strip()
            if k:
                out[k] = v
    return out


def is_access_token(s):
    s = (s or "").strip()
    return bool(re.match(r"^EAA[A-Za-z0-9]+$", s)) and len(s) > 30


def make_session(cookies):
    sess = creq.Session(impersonate="chrome")
    try:
        sess.cookies.update(cookies)
    except Exception:
        for k, v in cookies.items():
            try:
                sess.cookies.set(k, v, domain=".facebook.com")
            except Exception:
                pass
    return sess


def get_meta_tokens(sess):
    urls = [
        "https://business.facebook.com/",
        "https://www.facebook.com/",
        "https://mbasic.facebook.com/",
    ]
    dtsg, lsd, source = None, None, None
    for url in urls:
        try:
            r = sess.get(url, timeout=25, allow_redirects=True)
            u = str(r.url).lower()
            if "login" in u or "checkpoint" in u:
                continue
            txt = r.text or ""
            for pat in (
                r'"DTSGInitialData",\[\],\{[^{}]*"token":"([^"]+)"',
                r'name="fb_dtsg"\s+value="([^"]+)"',
                r'"fb_dtsg":"([^"]+)"',
            ):
                m = re.search(pat, txt)
                if m:
                    dtsg = m.group(1)
                    break
            if not dtsg:
                continue
            for pat in (
                r'"LSD",\[\],\{[^{}]*"token":"([^"]+)"',
                r'name="lsd"\s+value="([^"]+)"',
                r'"lsd":"([^"]+)"',
            ):
                m = re.search(pat, txt)
                if m:
                    lsd = m.group(1)
                    break
            source = url
            break
        except Exception:
            continue
    if not dtsg:
        return None, None, None, None
    jazoest = "2" + str(sum(ord(c) for c in dtsg))
    return dtsg, lsd, jazoest, source


def safe_json(resp):
    if resp is None:
        return None
    try:
        t = resp.text.strip()
        if t.startswith("for (;;);"):
            t = t[9:]
        return json.loads(t)
    except Exception:
        return None


def extract_token_regex(text):
    if not text:
        return None
    m = re.search(r"(EAAG[A-Za-z0-9]+)", text)
    if m:
        return m.group(1)
    m = re.search(r"(EAA[A-Za-z0-9]{40,})", text)
    if m:
        return m.group(1)
    m = re.search(r"(EAA[A-Za-z0-9]{20,})", text)
    if m:
        return m.group(1)
    return None


def verify_token(sess, token):
    try:
        r = sess.get(
            "https://graph.facebook.com/me",
            params={"fields": "id,name", "access_token": token},
            timeout=20,
        )
        d = r.json()
        if "error" in d:
            return None, d["error"]
        return d, None
    except Exception as e:
        return None, {"message": str(e)}


def extract_user_token(sess):
    for url in (
        "https://business.facebook.com/business_locations",
        "https://mbasic.facebook.com/business_locations",
        "https://www.facebook.com/",
    ):
        try:
            r = sess.get(url, timeout=25)
            tok = extract_token_regex(r.text)
            if tok:
                return tok
        except Exception:
            continue
    return None


def extract_page_token(sess, dtsg, lsd, jazoest, uid, page_id):
    headers = {
        "user-agent": UA,
        "accept": "*/*",
        "accept-language": "en-US,en;q=0.9",
        "content-type": "application/x-www-form-urlencoded",
        "origin": "https://business.facebook.com",
        "referer": "https://business.facebook.com/",
        "x-fb-lsd": lsd or "",
    }
    payload = {
        "page_id": str(page_id),
        "fb_dtsg": dtsg,
        "jazoest": jazoest,
        "lsd": lsd or "",
        "__a": "1",
        "__req": "1",
        "__user": str(uid or ""),
        "av": "0",
    }
    try:
        r = sess.post(
            "https://business.facebook.com/business/biz_tools/get_page_access_token",
            data=payload,
            headers=headers,
            timeout=25,
        )
        j = safe_json(r)
        if isinstance(j, dict):
            for k in ("access_token", "token", "page_access_token"):
                v = j.get(k)
                if isinstance(v, str) and v.startswith("EAA"):
                    return v
            d = j.get("data")
            if isinstance(d, dict):
                for k in ("access_token", "token"):
                    if isinstance(d.get(k), str):
                        return d[k]
    except Exception:
        pass
    try:
        gql = {
            "fb_dtsg": dtsg,
            "jazoest": jazoest,
            "lsd": lsd or "",
            "__a": "1",
            "__user": str(uid or ""),
            "q": f"node({page_id}){{access_token}}",
        }
        r = sess.post(
            "https://www.facebook.com/api/graphql/",
            data=gql,
            headers={
                "user-agent": UA,
                "content-type": "application/x-www-form-urlencoded",
                "referer": "https://www.facebook.com/",
            },
            timeout=25,
        )
        j = safe_json(r)
        s = json.dumps(j or {})
        m = re.search(r"(EAA[A-Za-z0-9]{20,})", s)
        if m:
            return m.group(1)
    except Exception:
        pass
    return None


def resolve_entry(raw_entry, index, page_id="", target_type="auto"):
    entry = (raw_entry or "").strip()
    if not entry:
        return None, None, None, "empty cookie line"

    if is_access_token(entry):
        log("STEP", f"Cookie #{index+1}: Direct token detect hua — verifying...")
        sess = creq.Session(impersonate="chrome")
        info, err = verify_token(sess, entry)
        if info:
            label = f"token:{info.get('name','?')}"
            log("OK", f"Cookie #{index+1}: ✅ Direct token valid — {label}")
            return entry, label, sess, None
        log("FAIL", f"Cookie #{index+1}: ❌ Direct token INVALID — {decode_fb_error(err)}")
        return None, None, None, decode_fb_error(err)

    cdict = parse_cookie_to_dict(entry)
    if not cdict.get("c_user") or not cdict.get("xs"):
        reason = f"c_user={bool(cdict.get('c_user'))} xs={bool(cdict.get('xs'))} — missing"
        log("FAIL", f"Cookie #{index+1}: ❌ {reason}")
        return None, None, None, reason

    log("STEP", f"Cookie #{index+1}: c_user={cdict.get('c_user')} — session bana raha hoon...")
    sess = make_session(cdict)
    uid = cdict.get("c_user")
    dtsg, lsd, jazoest, source = get_meta_tokens(sess)
    if dtsg:
        log("INFO", f"Cookie #{index+1}: fb_dtsg mila ({source}) — uid={uid}")
    else:
        log("WARN", f"Cookie #{index+1}: fb_dtsg nahi mila (IP block ya cookie expired?)")

    if page_id and str(page_id).strip():
        pid = str(page_id).strip()
        if not dtsg:
            reason = "page token ke liye fb_dtsg chahiye (cookie expired ya IP block)"
            log("FAIL", f"Cookie #{index+1}: ❌ {reason}")
            return None, None, None, reason
        log("STEP", f"Cookie #{index+1}: Page {pid} ka token nikaal raha hoon...")
        tok = extract_page_token(sess, dtsg, lsd, jazoest, uid, pid)
        if tok:
            info, err = verify_token(sess, tok)
            if info:
                label = f"page:{pid}:{info.get('name','page')}"
                log("OK", f"Cookie #{index+1}: ✅ Page token ready — {label}")
                return tok, label, sess, None
            reason = f"page token bana par verify fail — {decode_fb_error(err)}"
            log("FAIL", f"Cookie #{index+1}: ❌ {reason}")
            return None, None, None, reason
        reason = f"Page {pid} ka token nahi mila (admin check karo)"
        log("FAIL", f"Cookie #{index+1}: ❌ {reason}")
        return None, None, None, reason

    log("STEP", f"Cookie #{index+1}: Main ID user token nikaal raha hoon...")
    utok = extract_user_token(sess)
    if utok:
        info, err = verify_token(sess, utok)
        if info:
            label = f"main:{info.get('name','profile')}"
            log("OK", f"Cookie #{index+1}: ✅ Main ID token ready — {label}")
            return utok, label, sess, None
        reason = f"user token verify fail — {decode_fb_error(err)}"
        log("FAIL", f"Cookie #{index+1}: ❌ {reason}")
        return None, None, None, reason

    reason = "koi token nahi mila (cookie expired / IP block / Page ID do)"
    log("FAIL", f"Cookie #{index+1}: ❌ {reason}")
    return None, None, None, reason


# ─── Comment Posting (Chunk + Photo URL) ─────────────────────

def post_one_comment(client, post_id, message, token, photo_url=""):
    url = f"https://graph.facebook.com/{post_id}/comments/"
    data = {"message": message, "access_token": token}
    if photo_url:
        data["attachment_url"] = photo_url

    try:
        r = client.post(url, data=data, timeout=30)
        j = r.json()
        if "id" in j:
            return True, {"id": j["id"], "raw": j, "photo": bool(photo_url)}
        err = j.get("error") or {}
        return False, {"error": decode_fb_error(err), "raw": err}
    except Exception as e:
        return False, {"error": f"network/exception: {e}", "raw": {}}


def send_comment(token, post_id, message, page_id="", sess=None, photo_url=""):
    """
    Ek chunk bhejta hai. Agar photo_url diya hai to attachment_url ke saath.
    Agar photo fail ho to text-only retry karta hai.
    """
    post_id = str(post_id).strip()
    client = sess or creq.Session(impersonate="chrome")

    ok, info = post_one_comment(client, post_id, message, token, photo_url)
    if ok:
        return True, info

    # underscore missing -> pageId_postId retry
    if "_" not in post_id and page_id and str(page_id).strip():
        alt = f"{str(page_id).strip()}_{post_id}"
        ok2, info2 = post_one_comment(client, alt, message, token, photo_url)
        if ok2:
            info2["via"] = alt
            return True, info2
        info = info2

    # photo URL galat ho to text-only retry
    if photo_url:
        log("WARN", f"    ⚠️ Photo attach fail — text-only retry: {info.get('error','')[:120]}")
        ok3, info3 = post_one_comment(client, post_id, message, token, "")
        if ok3:
            info3["photo_failed"] = True
            return True, info3
        info = info3

    return False, info


# ─── Task Runner ─────────────────────────────────────────────

def run_task(task):
    task["status"] = "logging_in"
    log("STEP", "══════════════════════════════════════════")
    log("STEP", f"Task {task['id']} STARTED")
    log("INFO", f"  Post ID  : {task['postId']}")
    log("INFO", f"  Page ID  : {task.get('pageId') or 'MAIN / AUTO'}")
    log("INFO", f"  Target   : {task.get('targetType','auto').upper()}")
    log("INFO", f"  Cookies  : {len(task['cookies'])}")
    log("INFO", f"  Delay    : {task['delay']}s")
    log("INFO", f"  Mode     : {task['mode']}")
    log("INFO", f"  PhotoURLs: {len(task.get('photoUrls') or [])}")
    log("INFO", f"  Split    : {task.get('wordsPerChunk', 12)} words/chunk")
    log("STEP", "══════════════════════════════════════════")

    apis = []
    for i, raw in enumerate(task["cookies"]):
        if task["status"] == "stopped":
            log("WARN", f"Task {task['id']} — stopped while logging in cookies")
            return
        tok, label, sess, err_reason = resolve_entry(
            raw, i,
            page_id=task.get("pageId", ""),
            target_type=task.get("targetType", "auto"),
        )
        if tok:
            apis.append({
                "token": tok,
                "label": label,
                "sess": sess,
                "page_id": task.get("pageId", ""),
                "idx": i,
            })

    if not apis:
        task["status"] = "error"
        task["errorMsg"] = "All cookies failed to login"
        log("FAIL", f"Task {task['id']} — ❌ Saari cookies fail. Koi comment nahi jayega.")
        return

    log("OK", f"Task {task['id']} — ✅ {len(apis)}/{len(task['cookies'])} cookies ready. Chunk comment loop start.")
    task["status"] = "running"
    task["activeCookies"] = len(apis)

    comment_idx = 0
    api_idx = 0
    cycle = 0
    words_per_chunk = int(task.get("wordsPerChunk") or 12)
    photo_urls = task.get("photoUrls") or []

    while task["status"] in ("running", "paused"):
        if task["status"] == "paused":
            time.sleep(0.4)
            continue

        api = apis[api_idx % len(apis)] if task["mode"] == "multi" else apis[0]
        raw_c = task["comments"][comment_idx % len(task["comments"])]

        # Photo URL: ek line ka pehla chunk photo ke saath
        photo_url = ""
        if photo_urls:
            photo_url = photo_urls[comment_idx % len(photo_urls)]

        chunks = split_into_chunks(raw_c, words_per_chunk=words_per_chunk, max_chars=220)
        if not chunks:
            comment_idx += 1
            continue

        log("STEP", f"[Cycle {cycle+1}] Cookie#{api['idx']+1} ({api['label']}) → Post {task['postId']} → {len(chunks)} chunk(s), photo={'YES' if photo_url else 'NO'}")

        for ci, chunk in enumerate(chunks):
            if task["status"] == "stopped":
                break
            if task["status"] == "paused":
                while task["status"] == "paused" and task["status"] != "stopped":
                    time.sleep(0.3)
                if task["status"] == "stopped":
                    break

            message = f"{task['prefix']} {chunk}".strip() if task.get("prefix") else chunk
            use_photo = photo_url if ci == 0 else ""
            preview = message[:60] + ("..." if len(message) > 60 else "")

            log("STEP", f"  [Chunk {ci+1}/{len(chunks)}] → \"{preview}\"")

            ok, info = send_comment(
                api["token"],
                task["postId"],
                message,
                page_id=api.get("page_id") or task.get("pageId", ""),
                sess=api.get("sess"),
                photo_url=use_photo,
            )

            if ok:
                task["sent"] += 1
                cid = info.get("id", "?")
                via = f" via {info['via']}" if info.get("via") else ""
                tag = " [PHOTO]" if info.get("photo") else ""
                if info.get("photo_failed"):
                    tag = " [PHOTO FAIL→TEXT]"
                log("OK", f"Task {task['id']} [#{task['sent']}] ✅ SENT{tag} — id={cid}{via} — Cookie#{api['idx']+1}")
            else:
                task["errors"] += 1
                reason = info.get("error", "unknown")
                log("FAIL", f"Task {task['id']} [ERR#{task['errors']}] ❌ FAIL — Cookie#{api['idx']+1}")
                log("FAIL", f"    ↳ Post {task['postId']} | Reason: {reason}")
                log("FAIL", f"    ↳ Chunk: \"{preview}\"")

            # Chunk ke beech chhota gap
            if ci < len(chunks) - 1:
                gap = min(task["delay"], 2)
                end_at = time.time() + gap
                while time.time() < end_at:
                    if task["status"] == "stopped":
                        break
                    time.sleep(0.15)

        comment_idx += 1
        if comment_idx >= len(task["comments"]):
            comment_idx = 0
            cycle += 1
        if task["mode"] == "multi":
            api_idx += 1

        end_at = time.time() + task["delay"]
        while time.time() < end_at:
            if task["status"] == "stopped":
                break
            if task["status"] == "paused":
                time.sleep(0.3)
                end_at += 0.3
                continue
            time.sleep(0.15)

    if task["status"] == "stopped":
        log("STEP", f"Task {task['id']} STOPPED — Sent={task['sent']} | Failed={task['errors']}")
        time.sleep(0.8)
        with tasks_lock:
            tasks.pop(task["id"], None)


# ─── Status Builder ──────────────────────────────────────────

def build_status():
    with tasks_lock:
        lst = list(tasks.values())

    out_tasks = []
    for t in lst:
        out_tasks.append({
            "id": t["id"],
            "postId": t["postId"],
            "pageId": t.get("pageId", ""),
            "targetType": t.get("targetType", "auto"),
            "prefix": t["prefix"],
            "mode": t["mode"],
            "status": t["status"],
            "errorMsg": t.get("errorMsg", ""),
            "sent": t["sent"],
            "errors": t["errors"],
            "cookies": len(t["cookies"]),
            "activeCookies": t.get("activeCookies", 0),
            "delay": t["delay"],
            "uptime": fmt_uptime(int((time.time() - t["startedAt"]) * 1000)),
            "createdAt": t["createdAt"],
            "comments": len(t["comments"]),
        })

    return {
        "totalTasks": len(out_tasks),
        "running": sum(1 for t in out_tasks if t["status"] == "running"),
        "paused": sum(1 for t in out_tasks if t["status"] == "paused"),
        "totalSent": sum(t["sent"] for t in out_tasks),
        "totalErrors": sum(t["errors"] for t in out_tasks),
        "tasks": out_tasks,
        "logSeq": _log_seq,
    }


# ─── API Routes ──────────────────────────────────────────────

@app.route("/api/start", methods=["POST"])
def api_start():
    d = request.get_json(silent=True) or {}
    cookies = d.get("cookies") or []
    if isinstance(cookies, str):
        cookies = [c.strip() for c in cookies.splitlines() if c.strip()]
    if not cookies:
        return jsonify({"error": "At least one cookie required"}), 400

    post_id = (d.get("postId") or "").strip()
    if not post_id:
        return jsonify({"error": "Post ID required"}), 400

    comments = d.get("comments") or []
    if isinstance(comments, str):
        comments = [c.strip() for c in comments.splitlines() if c.strip()]
    if not comments:
        return jsonify({"error": "Comments required"}), 400

    photo_urls = d.get("photoUrls") or []
    if isinstance(photo_urls, str):
        photo_urls = [p.strip() for p in photo_urls.splitlines() if p.strip()]
    else:
        photo_urls = [str(p).strip() for p in photo_urls if str(p).strip()]

    tid = make_id()
    task = {
        "id": tid,
        "cookies": [str(c).strip() for c in cookies if str(c).strip()],
        "postId": post_id,
        "pageId": (d.get("pageId") or "").strip(),
        "targetType": (d.get("targetType") or "auto").strip().lower(),
        "prefix": d.get("prefix") or "",
        "delay": max(1, int(d.get("delay") or 5)),
        "comments": [str(c).strip() for c in comments if str(c).strip()],
        "photoUrls": photo_urls,
        "wordsPerChunk": max(5, min(30, int(d.get("wordsPerChunk") or 12))),
        "mode": d.get("mode") or "multi",
        "status": "starting",
        "sent": 0,
        "errors": 0,
        "activeCookies": 0,
        "errorMsg": "",
        "createdAt": datetime.utcnow().isoformat() + "Z",
        "startedAt": time.time(),
    }
    with tasks_lock:
        tasks[tid] = task
    log("STEP", f"New task: {tid} — Post={post_id}, Page={task['pageId'] or 'AUTO'}, Cookies={len(task['cookies'])}, Photos={len(photo_urls)}")

    threading.Thread(target=run_task, args=(task,), daemon=True).start()
    return jsonify({"taskId": tid, "message": "Task started"})


@app.route("/api/stop", methods=["POST"])
def api_stop():
    d = request.get_json(silent=True) or {}
    tid = d.get("taskId")
    with tasks_lock:
        task = tasks.get(tid)
        if not task:
            return jsonify({"error": "Task not found"}), 404
        task["status"] = "stopped"
        tasks.pop(tid, None)
    log("WARN", f"Stop requested for task {tid}")
    return jsonify({"message": "Task stopped"})


@app.route("/api/pause", methods=["POST"])
def api_pause():
    d = request.get_json(silent=True) or {}
    tid = d.get("taskId")
    with tasks_lock:
        task = tasks.get(tid)
        if not task:
            return jsonify({"error": "Task not found"}), 404
        task["status"] = "paused" if task["status"] == "running" else "running"
        st = task["status"]
    log("WARN" if st == "paused" else "OK", f"Task {tid} — {st.upper()}")
    return jsonify({"status": st})


@app.route("/api/restart", methods=["POST"])
def api_restart():
    d = request.get_json(silent=True) or {}
    old_id = d.get("taskId")
    with tasks_lock:
        old = tasks.get(old_id)
        if not old:
            return jsonify({"error": "Task not found"}), 404
        old["status"] = "stopped"
        tasks.pop(old_id, None)
        tid = make_id()
        task = dict(old)
        task.update({
            "id": tid,
            "status": "starting",
            "sent": 0,
            "errors": 0,
            "activeCookies": 0,
            "errorMsg": "",
            "createdAt": datetime.utcnow().isoformat() + "Z",
            "startedAt": time.time(),
        })
        tasks[tid] = task
    log("STEP", f"Task {old_id} restarted → new id {tid}")
    threading.Thread(target=run_task, args=(task,), daemon=True).start()
    return jsonify({"taskId": tid, "message": "Task restarted"})


@app.route("/api/edit", methods=["POST"])
def api_edit():
    d = request.get_json(silent=True) or {}
    tid = d.get("taskId")
    with tasks_lock:
        task = tasks.get(tid)
        if not task:
            return jsonify({"error": "Task not found"}), 404
        if d.get("postId"):
            task["postId"] = str(d["postId"]).strip()
        if d.get("pageId") is not None:
            task["pageId"] = str(d["pageId"]).strip()
        if d.get("targetType"):
            task["targetType"] = str(d["targetType"]).strip().lower()
        if d.get("prefix") is not None:
            task["prefix"] = d["prefix"]
        if d.get("delay"):
            task["delay"] = max(1, int(d["delay"]))
        if d.get("comments"):
            cms = d["comments"]
            if isinstance(cms, str):
                cms = [x.strip() for x in cms.splitlines() if x.strip()]
            task["comments"] = [str(c).strip() for c in cms if str(c).strip()]
        if d.get("photoUrls") is not None:
            pus = d["photoUrls"]
            if isinstance(pus, str):
                pus = [p.strip() for p in pus.splitlines() if p.strip()]
            task["photoUrls"] = [str(p).strip() for p in pus if str(p).strip()]
        if d.get("wordsPerChunk"):
            task["wordsPerChunk"] = max(5, min(30, int(d["wordsPerChunk"])))
    log("INFO", f"Task {tid} edited — postId={task.get('postId')} delay={task.get('delay')} chunk={task.get('wordsPerChunk')}")
    return jsonify({"message": "Task updated"})


@app.route("/api/status")
def api_status():
    return jsonify(build_status())


@app.route("/api/logs")
def api_logs():
    try:
        since = int(request.args.get("since", 0))
    except Exception:
        since = 0
    with logs_lock:
        all_logs = list(logs_buf)
        current_seq = _log_seq
    new_logs = [l for l in all_logs if l["seq"] > since]
    return jsonify({
        "logs": new_logs,
        "currentSeq": current_seq,
        "totalLogs": len(all_logs),
    })


@app.route("/api/logs/clear", methods=["POST"])
def api_logs_clear():
    global _log_seq
    with logs_lock:
        logs_buf.clear()
        _log_seq = 0
    _orig_print("[INFO] Log buffer cleared")
    return jsonify({"message": "Logs cleared", "currentSeq": 0})


@app.route("/api/upload/<tp>", methods=["POST"])
def api_upload(tp):
    f = request.files.get("file")
    if not f:
        return jsonify({"error": "No file uploaded"}), 400
    raw = f.read().decode("utf-8", errors="ignore")
    lines = [l.strip() for l in raw.splitlines() if l.strip()]
    log("INFO", f"File upload [{tp}] — {len(lines)} lines")
    return jsonify({"lines": lines, "count": len(lines)})


@app.route("/health")
def health():
    return jsonify({"status": "ok", "app": "AYUSH FB COMMANDER v6", "time": time.time()})


# ─── Frontend ────────────────────────────────────────────────

HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>AYUSH FB COMMANDER — Power Off Mahakal 🔱</title>
<style>
:root{
  --bg:#070508; --bg2:#0f0a12; --card:#140d17; --line:#3b1728;
  --crimson:#ef233c; --crimson2:#ff3d60; --gold:#f5b041; --gold2:#ffd700;
  --txt:#f8f1f4; --muted:#b89aa8; --green:#22c55e; --amber:#f59e0b;
}
*{box-sizing:border-box;margin:0;padding:0}
body{
  font-family:ui-sans-serif,system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;
  background:
    radial-gradient(900px 500px at 50% -10%, rgba(239,35,60,.35), transparent 60%),
    radial-gradient(700px 400px at 0% 100%, rgba(245,176,65,.15), transparent 60%),
    var(--bg);
  color:var(--txt); min-height:100vh; padding:16px 12px 60px;
}
.wrap{max-width:1280px;margin:0 auto}
header{
  display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;
  padding:16px 20px;border:1px solid var(--line);border-radius:18px;
  background:linear-gradient(135deg,rgba(239,35,60,.18),rgba(245,176,65,.08));
  box-shadow:0 0 40px rgba(239,35,60,.15); margin-bottom:16px;
}
.brand{display:flex;align-items:center;gap:14px}
.trishul{
  width:48px;height:48px;border-radius:14px;display:grid;place-items:center;
  font-size:26px;background:linear-gradient(135deg,var(--crimson),var(--gold));
  box-shadow:0 0 22px rgba(245,176,65,.45);
}
.brand h1{
  font-size:20px;letter-spacing:.5px;
  background:linear-gradient(90deg,#fff,#ffd700,#ff3d60);
  -webkit-background-clip:text;-webkit-text-fill-color:transparent;
}
.brand p{font-size:12px;color:var(--muted);margin-top:2px}
.voice-btn{
  background:linear-gradient(135deg,#ef233c,#f5b041);border:none;color:#12070a;
  font-weight:800;padding:10px 14px;border-radius:12px;cursor:pointer;font-size:12.5px;
  box-shadow:0 6px 18px rgba(239,35,60,.35);
}
.voice-btn:hover{transform:translateY(-1px)}

.stats{display:grid;grid-template-columns:repeat(5,1fr);gap:10px;margin-bottom:16px}
@media(max-width:820px){.stats{grid-template-columns:repeat(2,1fr)}}
.stat{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:13px}
.stat .k{font-size:10.5px;color:var(--muted);text-transform:uppercase;letter-spacing:.7px}
.stat .v{font-size:21px;font-weight:900;margin-top:5px;color:#fff}
.stat .v.red{color:#ff6b81}
.stat .v.gold{color:#ffd700}
.stat .v.green{color:#86efac}

.grid{display:grid;grid-template-columns:1fr 1fr;gap:16px}
@media(max-width:960px){.grid{grid-template-columns:1fr}}
.card{
  background:linear-gradient(180deg,rgba(255,255,255,.03),rgba(255,255,255,.01));
  border:1px solid var(--line);border-radius:16px;padding:18px;margin-bottom:16px;
}
.card h2{font-size:14px;color:#ffd700;margin-bottom:12px;letter-spacing:.4px;display:flex;align-items:center;justify-content:space-between}
label{display:block;font-size:11.5px;color:var(--muted);margin:10px 0 5px;text-transform:uppercase;letter-spacing:.5px}
input,textarea,select{
  width:100%;padding:11px 12px;border-radius:10px;border:1px solid var(--line);
  background:#0a0610;color:var(--txt);font-size:13px;outline:none;font-family:inherit;
}
textarea{min-height:95px;font-family:ui-monospace,monospace;font-size:12px;resize:vertical}
input:focus,textarea:focus,select:focus{border-color:var(--crimson);box-shadow:0 0 0 3px rgba(239,35,60,.18)}
.row{display:grid;grid-template-columns:1fr 1fr;gap:10px}
.row3{display:grid;grid-template-columns:1fr 1fr 1fr;gap:10px}
@media(max-width:600px){.row,.row3{grid-template-columns:1fr}}

.btn{
  border:none;cursor:pointer;font-weight:800;font-size:13.5px;
  padding:12px 18px;border-radius:12px;color:#150508;
  background:linear-gradient(135deg,#ef233c,#f5b041);
  box-shadow:0 8px 22px rgba(239,35,60,.3);
  transition:.15s;
}
.btn:hover{transform:translateY(-1px)}
.btn:disabled{opacity:.5;cursor:not-allowed}
.btn.ghost{background:rgba(255,255,255,.06);color:#f8f1f4;border:1px solid var(--line);box-shadow:none}
.btn.sm{padding:7px 10px;font-size:11.5px;border-radius:9px}
.btn.green{background:linear-gradient(135deg,#16a34a,#4ade80);color:#04140a}
.btn.red{background:linear-gradient(135deg,#b91c1c,#ef4444);color:#fff}
.btn.amber{background:linear-gradient(135deg,#d97706,#fbbf24);color:#1c0e00}
.mt{margin-top:12px}
.flex{display:flex;gap:8px;flex-wrap:wrap;align-items:center}

table{width:100%;border-collapse:collapse;font-size:12px}
th,td{padding:9px 8px;text-align:left;border-bottom:1px solid rgba(255,255,255,.07)}
th{color:#f5b041;font-size:10.5px;text-transform:uppercase}
.badge{padding:3px 8px;border-radius:999px;font-size:10px;font-weight:800}
.b-run{background:rgba(34,197,94,.18);color:#86efac;border:1px solid rgba(34,197,94,.4)}
.b-pause{background:rgba(245,158,11,.18);color:#fbbf24;border:1px solid rgba(245,158,11,.4)}
.b-err{background:rgba(239,68,68,.18);color:#fca5a5;border:1px solid rgba(239,68,68,.4)}
.b-start{background:rgba(255,215,0,.15);color:#ffd700;border:1px solid rgba(255,215,0,.35)}
.b-stop{background:rgba(255,255,255,.1);color:#ccc}

.terminal-card{padding:0;overflow:hidden}
.term-head{
  display:flex;align-items:center;justify-content:space-between;
  padding:12px 16px;border-bottom:1px solid var(--line);
  background:linear-gradient(180deg,rgba(239,35,60,.12),transparent);
}
.term-head h2{margin:0}
.term-controls{display:flex;gap:8px;align-items:center}
.term-dot{width:9px;height:9px;border-radius:50%;background:#22c55e;box-shadow:0 0 8px #22c55e;animation:p 1.2s infinite}
.term-dot.off{background:#666;box-shadow:none;animation:none}
@keyframes p{50%{opacity:.4}}

.term-filters{display:flex;gap:6px;padding:10px 16px;border-bottom:1px solid var(--line);flex-wrap:wrap}
.filter-btn{
  padding:5px 10px;border-radius:8px;font-size:11px;font-weight:700;
  border:1px solid var(--line);background:rgba(255,255,255,.04);color:var(--muted);
  cursor:pointer;transition:.15s;
}
.filter-btn.active{background:linear-gradient(135deg,#ef233c,#f5b041);color:#12070a;border-color:transparent}

.term-body{
  background:#030205;height:440px;overflow-y:auto;padding:12px 14px;
  font-family:ui-monospace,"JetBrains Mono",Menlo,monospace;
  font-size:12px;line-height:1.55;
}
.term-body::-webkit-scrollbar{width:8px}
.term-body::-webkit-scrollbar-thumb{background:#3b1728;border-radius:4px}
.term-body::-webkit-scrollbar-track{background:#0a0610}

.log-line{display:flex;gap:8px;padding:2px 0;word-break:break-word;border-bottom:1px dashed rgba(255,255,255,.03)}
.log-ts{color:#7a5f70;min-width:60px;flex-shrink:0}
.log-lvl{min-width:46px;font-weight:800;flex-shrink:0;font-size:11px}
.log-msg{flex:1;white-space:pre-wrap;word-break:break-word}
.log-INFO .log-lvl{color:#94a3b8}
.log-INFO .log-msg{color:#c7c7d1}
.log-OK .log-lvl{color:#22c55e}
.log-OK .log-msg{color:#86efac}
.log-FAIL .log-lvl{color:#ef4444}
.log-FAIL .log-msg{color:#fca5a5}
.log-WARN .log-lvl{color:#f59e0b}
.log-WARN .log-msg{color:#fbbf24}
.log-STEP .log-lvl{color:#ffd700}
.log-STEP .log-msg{color:#ffd700;font-weight:700}

.term-empty{color:#5a4a55;text-align:center;padding:30px;font-size:12px}
.hint{font-size:11.5px;color:var(--muted);line-height:1.5;margin-top:8px}
</style>
</head>
<body>
<div class="wrap">

  <header>
    <div class="brand">
      <div class="trishul">🔱</div>
      <div>
        <h1>AYUSH FB COMMANDER</h1>
        <p>Premium Server v6 · Chunk Comments · Photo URL · Live Terminal · <b>Power Off Mahakal</b></p>
      </div>
    </div>
    <button class="voice-btn" id="voiceBtn">🔊 POWER OFF MAHAKAL</button>
  </header>

  <div class="stats">
    <div class="stat"><div class="k">Total Tasks</div><div class="v" id="st_total">0</div></div>
    <div class="stat"><div class="k">Running</div><div class="v green" id="st_run">0</div></div>
    <div class="stat"><div class="k">Paused</div><div class="v gold" id="st_pause">0</div></div>
    <div class="stat"><div class="k">Sent</div><div class="v green" id="st_sent">0</div></div>
    <div class="stat"><div class="k">Errors</div><div class="v red" id="st_err">0</div></div>
  </div>

  <div class="grid">
    <div class="card">
      <h2>⚔️ START NEW TASK</h2>

      <div class="row">
        <div>
          <label>Post ID (ya pageId_postId)</label>
          <input id="postId" placeholder="123456789_987654321 ya 987654321">
        </div>
        <div>
          <label>Page ID (Page se comment karna ho to)</label>
          <input id="pageId" placeholder="Optional — khali chhodo to Main ID / Auto">
        </div>
      </div>

      <div class="row3">
        <div>
          <label>Target</label>
          <select id="targetType">
            <option value="auto">Auto (Main / Page)</option>
            <option value="page">Page ID (Page Cookie)</option>
            <option value="main">Main ID (Profile)</option>
          </select>
        </div>
        <div>
          <label>Commenter Prefix / Name</label>
          <input id="prefix" placeholder="e.g. Ayush">
        </div>
        <div>
          <label>Delay (Seconds)</label>
          <input id="delay" type="number" min="1" value="5">
        </div>
      </div>

      <div class="row3">
        <div>
          <label>Words Per Chunk</label>
          <input id="wordsPerChunk" type="number" min="5" max="30" value="12">
        </div>
        <div>
          <label>Mode</label>
          <select id="mode">
            <option value="multi">Multi Cookie Round-Robin</option>
            <option value="single">Single (First Valid)</option>
          </select>
        </div>
        <div>
          <label>Upload Cookies (.txt)</label>
          <input type="file" id="ckFile" accept=".txt">
        </div>
      </div>

      <label>Cookies / Tokens (ek line par ek)</label>
      <textarea id="cookies" placeholder="c_user=...; xs=...; datr=...;
EAA... (direct page/user token)"></textarea>

      <div class="flex mt">
        <label style="margin:0">Upload Comments (.txt)</label>
        <input type="file" id="cmFile" accept=".txt" style="flex:1;min-width:160px">
      </div>

      <label>Comments (ek line par ek — auto 12-word chunks me split hoga)</label>
      <textarea id="comments" placeholder="Comment 1
Comment 2"></textarea>

      <label>Photo URLs (optional — ek line par ek direct image URL)</label>
      <textarea id="photoUrls" placeholder="https://example.com/photo.jpg
https://example.com/photo2.png"></textarea>

      <div class="flex mt">
        <button class="btn" id="startBtn">🚀 START TASK</button>
        <button class="btn ghost" id="clearBtn">Clear</button>
      </div>
      <p class="hint">
        🔱 <b>Page se comment:</b> Page ID daalo + Cookie (jis Main ID ko us Page ka admin hai) ya direct <code>EAA...</code> page token daalo.<br>
        📸 <b>Photo:</b> Photo URL line me direct image link do — pehle chunk ke saath photo attach hogi. Photo fail hui to text-only chala jayega.
      </p>
    </div>

    <div class="card">
      <h2>🔥 ACTIVE TASKS</h2>
      <div style="overflow-x:auto">
        <table>
          <thead>
            <tr>
              <th>ID</th><th>Post</th><th>Target</th><th>Status</th>
              <th>Sent</th><th>Err</th><th>Cook</th><th>Delay</th><th>Up</th><th>Actions</th>
            </tr>
          </thead>
          <tbody id="taskBody"></tbody>
        </table>
      </div>
      <p class="hint" id="emptyTasks" style="text-align:center">Koi active task nahi. Left side se naya task start karo.</p>
    </div>
  </div>

  <div class="card terminal-card">
    <div class="term-head">
      <h2>💻 LIVE TERMINAL — Full Debug Stream <span class="term-dot" id="termDot"></span></h2>
      <div class="term-controls">
        <button class="btn sm ghost" id="termClear">🗑️ Clear</button>
        <button class="btn sm ghost" id="termPause">⏸ Pause Scroll</button>
      </div>
    </div>
    <div class="term-filters" id="filters">
      <button class="filter-btn active" data-f="ALL">ALL</button>
      <button class="filter-btn" data-f="OK">✅ OK</button>
      <button class="filter-btn" data-f="FAIL">❌ FAIL</button>
      <button class="filter-btn" data-f="WARN">⚠️ WARN</button>
      <button class="filter-btn" data-f="STEP">🔷 STEP</button>
      <button class="filter-btn" data-f="INFO">ℹ️ INFO</button>
    </div>
    <div class="term-body" id="termBody">
      <div class="term-empty">Terminal khali hai. Cookie daalo aur START dabao — yahan sab live aayega.</div>
    </div>
  </div>

</div>

<script>
let hasSpoken = false;
function speakMahakal(force){
  if(hasSpoken && !force) return;
  hasSpoken = true;
  try {
    if('speechSynthesis' in window){
      window.speechSynthesis.cancel();
      const u = new SpeechSynthesisUtterance("Power off Mahakal");
      u.lang = "hi-IN";
      u.rate = 0.95;
      u.pitch = 0.8;
      window.speechSynthesis.speak(u);
    }
  } catch(e){}
}
window.addEventListener('load', () => setTimeout(() => speakMahakal(false), 300));
document.addEventListener('click', () => { if(!hasSpoken) speakMahakal(false); }, { once: true });
document.addEventListener('touchstart', () => { if(!hasSpoken) speakMahakal(false); }, { once: true });
document.getElementById('voiceBtn').onclick = () => speakMahakal(true);

async function uploadFile(inputEl, textareaEl){
  const f = inputEl.files[0];
  if(!f) return;
  const fd = new FormData();
  fd.append('file', f);
  const tp = inputEl.id === 'ckFile' ? 'cookies' : 'comments';
  const r = await fetch('/api/upload/' + tp, { method:'POST', body: fd });
  const d = await r.json();
  if(d.lines) textareaEl.value = d.lines.join('\n');
}
document.getElementById('ckFile').onchange = function(){ uploadFile(this, document.getElementById('cookies')); };
document.getElementById('cmFile').onchange = function(){ uploadFile(this, document.getElementById('comments')); };

document.getElementById('startBtn').onclick = async () => {
  const btn = document.getElementById('startBtn');
  const payload = {
    postId: document.getElementById('postId').value.trim(),
    pageId: document.getElementById('pageId').value.trim(),
    targetType: document.getElementById('targetType').value,
    prefix: document.getElementById('prefix').value.trim(),
    delay: parseInt(document.getElementById('delay').value) || 5,
    wordsPerChunk: parseInt(document.getElementById('wordsPerChunk').value) || 12,
    mode: document.getElementById('mode').value,
    cookies: document.getElementById('cookies').value.split(/\r?\n/).map(x=>x.trim()).filter(Boolean),
    comments: document.getElementById('comments').value.split(/\r?\n/).map(x=>x.trim()).filter(Boolean),
    photoUrls: document.getElementById('photoUrls').value.split(/\r?\n/).map(x=>x.trim()).filter(Boolean),
  };
  if(!payload.cookies.length){ alert('Cookies daalo'); return; }
  if(!payload.postId){ alert('Post ID daalo'); return; }
  if(!payload.comments.length){ alert('Comments daalo'); return; }

  btn.disabled = true; btn.textContent = '⏳ Starting...';
  try {
    const r = await fetch('/api/start', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify(payload)
    });
    const d = await r.json();
    if(d.error){ alert('❌ ' + d.error); }
    else { speakMahakal(true); }
  } catch(e){ alert('❌ ' + e.message); }
  finally { btn.disabled = false; btn.textContent = '🚀 START TASK'; }
};

document.getElementById('clearBtn').onclick = () => {
  ['postId','pageId','prefix','cookies','comments','photoUrls'].forEach(id => document.getElementById(id).value = '');
};

async function taskAction(action, id, extra){
  const body = Object.assign({taskId: id}, extra || {});
  const r = await fetch('/api/' + action, {
    method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify(body)
  });
  return r.json();
}
function esc(s){ return String(s||'').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c])); }
function badgeCls(st){
  if(st === 'running') return 'b-run';
  if(st === 'paused') return 'b-pause';
  if(st === 'error') return 'b-err';
  if(st === 'stopped') return 'b-stop';
  return 'b-start';
}

let LOG_SEQ = 0;
let ALL_LOGS = [];
let ACTIVE_FILTER = 'ALL';
let PAUSE_SCROLL = false;
const termBody = document.getElementById('termBody');
const termDot  = document.getElementById('termDot');

function renderLogs(){
  if(!ALL_LOGS.length){
    termBody.innerHTML = '<div class="term-empty">Terminal khali hai. Cookie daalo aur START dabao — yahan sab live aayega.</div>';
    return;
  }
  const filtered = ACTIVE_FILTER === 'ALL'
    ? ALL_LOGS
    : ALL_LOGS.filter(l => l.level === ACTIVE_FILTER);

  if(!filtered.length){
    termBody.innerHTML = '<div class="term-empty">Is filter me koi log nahi.</div>';
    return;
  }

  const html = filtered.map(l =>
    `<div class="log-line log-${esc(l.level)}">
      <span class="log-ts">[${esc(l.time)}]</span>
      <span class="log-lvl">${esc(l.level)}</span>
      <span class="log-msg">${esc(l.msg)}</span>
    </div>`
  ).join('');

  const wasAtBottom = termBody.scrollTop + termBody.clientHeight >= termBody.scrollHeight - 40;
  termBody.innerHTML = html;
  if(!PAUSE_SCROLL && wasAtBottom) termBody.scrollTop = termBody.scrollHeight;
}

async function pollLogs(){
  try {
    const r = await fetch('/api/logs?since=' + LOG_SEQ);
    const d = await r.json();
    if(d.logs && d.logs.length){
      ALL_LOGS = ALL_LOGS.concat(d.logs);
      if(ALL_LOGS.length > 2000) ALL_LOGS = ALL_LOGS.slice(-2000);
      LOG_SEQ = d.currentSeq;
      renderLogs();
    }
    termDot.classList.toggle('off', !(d.logs && d.logs.length));
  } catch(e){}
}

document.getElementById('termClear').onclick = async () => {
  try {
    await fetch('/api/logs/clear', { method:'POST' });
    ALL_LOGS = []; LOG_SEQ = 0;
    renderLogs();
  } catch(e){}
};

document.getElementById('termPause').onclick = function(){
  PAUSE_SCROLL = !PAUSE_SCROLL;
  this.textContent = PAUSE_SCROLL ? '▶ Resume Scroll' : '⏸ Pause Scroll';
};

document.getElementById('filters').addEventListener('click', e => {
  const b = e.target.closest('.filter-btn');
  if(!b) return;
  document.querySelectorAll('.filter-btn').forEach(x => x.classList.remove('active'));
  b.classList.add('active');
  ACTIVE_FILTER = b.dataset.f;
  renderLogs();
});

async function poll(){
  try {
    const r = await fetch('/api/status');
    const d = await r.json();

    document.getElementById('st_total').textContent = d.totalTasks;
    document.getElementById('st_run').textContent = d.running;
    document.getElementById('st_pause').textContent = d.paused;
    document.getElementById('st_sent').textContent = d.totalSent;
    document.getElementById('st_err').textContent = d.totalErrors;

    const tb = document.getElementById('taskBody');
    tb.innerHTML = '';
    const emptyMsg = document.getElementById('emptyTasks');
    if(!d.tasks || !d.tasks.length){
      emptyMsg.style.display = 'block';
    } else {
      emptyMsg.style.display = 'none';
    }

    (d.tasks || []).forEach(t => {
      const tr = document.createElement('tr');
      const target = t.pageId ? ('Page: ' + t.pageId) : (t.targetType === 'main' ? 'Main' : 'Auto');
      tr.innerHTML = `
        <td><code>${esc(t.id)}</code></td>
        <td><code>${esc(t.postId)}</code></td>
        <td>${esc(target)}</td>
        <td><span class="badge ${badgeCls(t.status)}">${esc(t.status.toUpperCase())}</span>
            ${t.errorMsg ? '<div style="color:#fca5a5;font-size:10px">'+esc(t.errorMsg)+'</div>' : ''}</td>
        <td style="color:#86efac;font-weight:800">${t.sent}</td>
        <td style="color:#fca5a5;font-weight:800">${t.errors}</td>
        <td>${t.activeCookies}/${t.cookies}</td>
        <td>${t.delay}s</td>
        <td>${esc(t.uptime)}</td>
        <td>
          <div class="flex">
            <button class="btn sm amber" onclick="doPause('${t.id}')">${t.status==='paused'?'▶':'⏸'}</button>
            <button class="btn sm green" onclick="doRestart('${t.id}')">🔄</button>
            <button class="btn sm ghost" onclick="doEdit('${t.id}')">✏️</button>
            <button class="btn sm red" onclick="doStop('${t.id}')">⛔</button>
          </div>
        </td>
      `;
      tb.appendChild(tr);
    });
  } catch(e){}
}

window.doPause = async (id) => { await taskAction('pause', id); poll(); };
window.doStop  = async (id) => { await taskAction('stop', id); poll(); };
window.doRestart = async (id) => { await taskAction('restart', id); poll(); };
window.doEdit = async (id) => {
  const postId = prompt('Naya Post ID:');
  if(postId === null) return;
  const delay = prompt('Naya Delay (seconds):');
  const extra = {};
  if(postId.trim()) extra.postId = postId.trim();
  if(delay && parseInt(delay)) extra.delay = parseInt(delay);
  await taskAction('edit', id, extra);
  poll();
};

setInterval(poll, 1000);
setInterval(pollLogs, 500);
poll();
pollLogs();
</script>
</body>
</html>
"""


@app.route("/")
def home():
    return Response(HTML, mimetype="text/html")


if __name__ == "__main__":
    log("STEP", f"[AYUSH] ⚡ FB Commander → http://localhost:{PORT}")
    log("STEP", "[AYUSH] Ready. Power Off Mahakal 🔱")
    app.run(host="0.0.0.0", port=PORT, threaded=True)
