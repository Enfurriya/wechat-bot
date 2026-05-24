"""
WeChat Bot Web Server v2 - Flask + SSE
两阶段启动: 先开网页 -> 用户选择联系人并确认 -> 才开始操控微信

Usage:
    python bot_server.py [--port 8765] [--timeout 30]
"""

import sys
import time
import re
import json
import subprocess
import threading
from datetime import datetime
from pathlib import Path
from queue import Queue, Empty

from flask import Flask, Response, request, jsonify, send_from_directory
from wechat_driver import WeChatDriver, load_history, save_history, list_contacts, BASE_DIR

# ============================================================
# Config
# ============================================================

PORT = 8765
AUTO_TIMEOUT = 30  # seconds before auto-send
BIND_HOST = "127.0.0.1"

app = Flask(__name__, static_folder="static", static_url_path="")

# Global state
message_queue = Queue()
pending_replies = {}  # reply_id -> PendingReply
pending_lock = threading.Lock()
clients = []  # active SSE client queues
clients_lock = threading.Lock()
driver = None
chat_name = ""  # set after /api/start
auto_timeout = AUTO_TIMEOUT
auto_mode = False
history = {}

# Deduplication
_sent_fps = {}
_sent_lock = threading.Lock()

# Background thread references
_msg_consumer_thread = None
_timeout_monitor_thread = None


class PendingReply:
    __slots__ = ("id", "time", "sender", "content", "ai_reply",
                 "created_at", "timeout", "status")

    def __init__(self, rid, msg_time, sender, content, ai_reply, timeout):
        self.id = rid
        self.time = msg_time
        self.sender = sender
        self.content = content
        self.ai_reply = ai_reply
        self.created_at = time.time()
        self.timeout = timeout
        self.status = "pending"

    def to_dict(self):
        remaining = max(0, int(self.timeout - (time.time() - self.created_at)))
        return {
            "id": self.id,
            "time": self.time,
            "sender": self.sender,
            "content": self.content,
            "ai_reply": self.ai_reply,
            "remaining": remaining,
            "status": self.status,
        }


# ============================================================
# SSE broadcast
# ============================================================

def broadcast(event, data):
    with clients_lock:
        dead = []
        for q in clients:
            try:
                q.put_nowait((event, data))
            except Exception:
                dead.append(q)
        for q in dead:
            clients.remove(q)


# ============================================================
# opencode AI integration
# ============================================================

_SAFE_NAME = re.compile(r"^[\w\u4e00-\u9fff\s\-_@.+]{1,80}$")


def _sanitize(text):
    if not text:
        return ""
    t = "".join(c for c in text if c.isprintable() or c in "\n\r\t")
    return t[:2000]


def ask_opencode(sender, message_text):
    if not _SAFE_NAME.match(sender):
        sender = "对方"

    safe_content = _sanitize(message_text)
    if not safe_content.strip():
        return ""

    prompt = (
        f"你是一个微信自动回复助手。\n"
        f"聊天对象: {sender}\n"
        f"对方发了: {safe_content}\n\n"
        f"请用中文回复一条简短、自然的消息（不超过100字），直接给出回复内容，不要加引号或说明。"
    )

    try:
        result = subprocess.run(
            ["opencode", "--no-interactive", "--prompt", prompt],
            capture_output=True,
            text=True,
            timeout=30,
            cwd=str(BASE_DIR),
        )
        reply = result.stdout.strip()
        if reply:
            return reply[:500]
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass

    return ""


# ============================================================
# Timeout monitor (auto-send after timeout, only in auto mode)
# ============================================================

def timeout_monitor():
    global pending_replies, driver, auto_mode
    while True:
        time.sleep(1)
        with pending_lock:
            now = time.time()
            for rid, pr in list(pending_replies.items()):
                if pr.status != "pending":
                    continue
                if now - pr.created_at >= pr.timeout:
                    pr.status = "timeout"
                    if auto_mode and driver and pr.ai_reply:
                        _execute_send(pr)
                    broadcast("timeout", pr.to_dict())
                    del pending_replies[rid]


def _execute_send(pr):
    try:
        driver.send(pr.ai_reply)
    except Exception:
        pass

    with _sent_lock:
        fp = f"{pr.sender}|{pr.content}"
        _sent_fps[fp] = time.time()

    ts = datetime.now().strftime("%H:%M:%S")
    if "我(自动)" not in history:
        history["我(自动)"] = []
    history["我(自动)"].append(
        {"time": ts, "sender": "我(自动)", "content": pr.ai_reply}
    )
    save_history(history)

    broadcast("sent", {**pr.to_dict(), "status": "sent"})


# ============================================================
# Flask Routes
# ============================================================

@app.route("/")
def index():
    return send_from_directory("static", "index.html")


@app.route("/api/stream")
def stream():
    """SSE endpoint for real-time updates."""

    def event_stream():
        q = Queue()
        with clients_lock:
            clients.append(q)
        try:
            while True:
                try:
                    event, data = q.get(timeout=15)
                    yield f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
                except Empty:
                    yield ": keepalive\n\n"
        except GeneratorExit:
            pass
        finally:
            with clients_lock:
                if q in clients:
                    clients.remove(q)

    return Response(
        event_stream(),
        mimetype="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


@app.route("/api/start", methods=["POST"])
def start_driver():
    """
    用户确认联系人后调用此端点启动 driver。
    body: {"chat": "联系人名称"}
    """
    global driver, chat_name, _msg_consumer_thread, _timeout_monitor_thread

    if driver is not None and driver.is_connected():
        return jsonify({"ok": False, "error": "driver already running"}), 400

    data = request.get_json(silent=True) or {}
    new_chat = str(data.get("chat", "")).strip()
    if not new_chat:
        return jsonify({"ok": False, "error": "chat name required"}), 400

    chat_name = new_chat

    try:
        driver = WeChatDriver(chat_name, message_queue, interval=1.5)
        driver.start()
        time.sleep(0.6)
    except Exception as e:
        driver = None
        chat_name = ""
        return jsonify({"ok": False, "error": str(e)}), 500

    connected = driver.is_connected()

    # Start background threads if not started
    if _msg_consumer_thread is None or not _msg_consumer_thread.is_alive():
        _msg_consumer_thread = threading.Thread(
            target=message_consumer, daemon=True, name="msg-consumer"
        )
        _msg_consumer_thread.start()
    if _timeout_monitor_thread is None or not _timeout_monitor_thread.is_alive():
        _timeout_monitor_thread = threading.Thread(
            target=timeout_monitor, daemon=True, name="timeout-monitor"
        )
        _timeout_monitor_thread.start()

    broadcast("status", {
        "connected": connected,
        "chat": chat_name,
        "pending": len(pending_replies),
        "timeout": auto_timeout,
        "auto_mode": auto_mode,
    })

    return jsonify({
        "ok": True,
        "connected": connected,
        "chat": chat_name,
    })


@app.route("/api/stop", methods=["POST"])
def stop_driver():
    """停止 driver"""
    global driver, chat_name
    if driver is not None:
        driver.stop()
        driver = None
    chat_name = ""
    broadcast("status", {
        "connected": False,
        "chat": "",
        "pending": len(pending_replies),
        "timeout": auto_timeout,
        "auto_mode": auto_mode,
    })
    return jsonify({"ok": True})


@app.route("/api/reply", methods=["POST"])
def handle_reply():
    data = request.get_json(silent=True) or {}
    rid = str(data.get("id", ""))
    action = str(data.get("action", ""))
    modified = str(data.get("text", ""))[:2000]

    if not rid:
        return jsonify({"ok": False, "error": "missing id"}), 400

    with pending_lock:
        pr = pending_replies.get(rid)
        if not pr:
            return jsonify({"ok": False, "error": "reply not found or expired"}), 404

        if action == "approve":
            pr.status = "approved"
            broadcast("approved", pr.to_dict())
            _execute_send(pr)
            del pending_replies[rid]
            return jsonify({"ok": True, "action": "approved"})

        elif action == "modify":
            modified = modified.strip()
            if not modified:
                return jsonify({"ok": False, "error": "empty reply"}), 400
            pr.ai_reply = modified
            pr.status = "approved"
            broadcast("approved", pr.to_dict())
            _execute_send(pr)
            del pending_replies[rid]
            return jsonify({"ok": True, "action": "modified", "text": modified})

        elif action == "reject":
            pr.status = "rejected"
            broadcast("rejected", pr.to_dict())
            del pending_replies[rid]
            return jsonify({"ok": True, "action": "rejected"})

        return jsonify({"ok": False, "error": f"unknown action: {action}"}), 400


@app.route("/api/send", methods=["POST"])
def manual_send():
    if not driver or not driver.is_connected():
        return jsonify({"ok": False, "error": "driver not connected"}), 503

    data = request.get_json(silent=True) or {}
    text = str(data.get("text", "")).strip()
    if not text:
        return jsonify({"ok": False, "error": "empty message"}), 400

    try:
        driver.send(text[:2000])
        return jsonify({"ok": True, "sent": text[:2000]})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/status")
def status():
    connected = driver is not None and driver.is_connected()
    with pending_lock:
        pending_count = len(pending_replies)
    return jsonify({
        "connected": connected,
        "chat": chat_name,
        "pending": pending_count,
        "timeout": auto_timeout,
        "auto_mode": auto_mode,
    })


@app.route("/api/toggle", methods=["POST"])
def toggle_auto():
    global auto_mode
    data = request.get_json(silent=True) or {}
    auto_mode = bool(data.get("enabled", False))
    broadcast("status", {
        "connected": driver is not None and driver.is_connected(),
        "chat": chat_name,
        "pending": len(pending_replies),
        "timeout": auto_timeout,
        "auto_mode": auto_mode,
    })
    return jsonify({"ok": True, "auto_mode": auto_mode})


@app.route("/api/generate", methods=["POST"])
def generate_reply():
    data = request.get_json(silent=True) or {}
    rid = str(data.get("id", ""))
    if not rid:
        return jsonify({"ok": False, "error": "missing id"}), 400

    with pending_lock:
        pr = pending_replies.get(rid)
        if not pr:
            return jsonify({"ok": False, "error": "reply not found or expired"}), 404
        if pr.status != "pending":
            return jsonify({"ok": False, "error": "reply already handled"}), 400

    ai_reply = ask_opencode(pr.sender, pr.content)
    with pending_lock:
        if rid in pending_replies:
            pr2 = pending_replies[rid]
            pr2.ai_reply = ai_reply
            broadcast("generated", pr2.to_dict())

    return jsonify({"ok": True, "ai_reply": ai_reply, "id": rid})


@app.route("/api/contacts")
def get_contacts():
    """获取微信会话列表中的联系人"""
    result = list_contacts()
    return jsonify(result)


# ============================================================
# Message consumer (background)
# ============================================================

def message_consumer():
    global pending_replies, history, auto_timeout

    history = load_history()
    _counter = [0]

    while True:
        try:
            msg = message_queue.get(timeout=1)
        except Empty:
            continue

        sender = msg.get("sender", "")
        content = msg.get("content", "")

        fp_key = f"{sender}|{content}"
        with _sent_lock:
            if fp_key in _sent_fps:
                if time.time() - _sent_fps[fp_key] < 300:
                    continue
                del _sent_fps[fp_key]

        ai_reply = ""
        if auto_mode:
            ai_reply = ask_opencode(sender, content)

        _counter[0] += 1
        rid = f"r{_counter[0]:06d}"
        pr = PendingReply(
            rid=rid,
            msg_time=msg.get("time", ""),
            sender=sender,
            content=content,
            ai_reply=ai_reply,
            timeout=auto_timeout,
        )

        with pending_lock:
            now = time.time()
            for k, v in list(pending_replies.items()):
                if v.status != "pending" or now - v.created_at > 600:
                    del pending_replies[k]
            pending_replies[rid] = pr

        broadcast("new_message", pr.to_dict())


# ============================================================
# Entry point
# ============================================================

def parse_args():
    args = {"port": PORT, "timeout": AUTO_TIMEOUT}
    argv = sys.argv[1:]
    i = 0
    while i < len(argv):
        if argv[i] == "--port" and i + 1 < len(argv):
            args["port"] = int(argv[i + 1])
            i += 2
        elif argv[i] == "--timeout" and i + 1 < len(argv):
            args["timeout"] = int(argv[i + 1])
            i += 2
        elif argv[i] in ("-h", "--help"):
            print(__doc__)
            sys.exit(0)
        else:
            i += 1
    return args


def main():
    global auto_timeout

    args = parse_args()
    auto_timeout = args["timeout"]
    port = args["port"]

    print(f"WeChat Bot Web Panel v2")
    print(f"  Timeout: {auto_timeout}s")
    print(f"  URL: http://{BIND_HOST}:{port}")
    print(f"  Open browser, enter contact name, click 'Start' to begin.")
    print(f"  Press Ctrl+C to stop.\n")

    try:
        app.run(host=BIND_HOST, port=port, debug=False,
                threaded=True, use_reloader=False)
    except KeyboardInterrupt:
        pass
    finally:
        if driver:
            driver.stop()
        print("\nStopped.")


if __name__ == "__main__":
    main()
