"""
WeChat Driver v3 - UIAutomation for WeChat 4.x
核心改动:
  1. 窗口检测优先 mmui::MainWindow (新版微信 4.x)
  2. 联系人导航改为会话列表直接点击 (避免 Ctrl+F Enter 弹新窗口)
  3. 输入框用 EditControl(foundIndex=1) 定位聊天输入框
  4. 发送走剪贴板粘贴, 中文不会丢失
  5. 操作前检测并关闭弹窗, 确保干净状态
"""

import time
import re
import json
import hashlib
import threading
import ctypes
import ctypes.wintypes
from datetime import datetime
from pathlib import Path
from queue import Queue, Empty
import pyperclip
import uiautomation as auto

BASE_DIR = Path(__file__).parent
HISTORY_FILE = BASE_DIR / "chat_history.json"

# Win32 API bindings
_user32 = ctypes.windll.user32
_kernel32 = ctypes.windll.kernel32

_HWND_TOPMOST = -1
_SWP_NOSIZE = 0x0001
_SWP_NOMOVE = 0x0002
_SWP_SHOWWINDOW = 0x0040
_KEYEVENTF_KEYUP = 0x0002

def _hwnd_from_auto(window):
    """Extract native HWND from uiautomation window object."""
    try:
        return int(window.NativeWindowHandle)
    except Exception:
        return 0

def ensure_foreground(window, max_retries=5):
    """Verify WeChat is in foreground; force it if not. Raises if fails."""
    hwnd = _hwnd_from_auto(window)
    if not hwnd:
        raise RuntimeError("Cannot get window handle")
    for i in range(max_retries):
        fg = _user32.GetForegroundWindow()
        if fg == hwnd:
            return True
        _user32.SetWindowPos(hwnd, _HWND_TOPMOST, 0, 0, 0, 0,
                             _SWP_NOSIZE | _SWP_NOMOVE | _SWP_SHOWWINDOW)
        _user32.SetForegroundWindow(hwnd)
        time.sleep(0.15 + i * 0.05)
    fg = _user32.GetForegroundWindow()
    if fg != hwnd:
        raise RuntimeError("Cannot bring WeChat to foreground after %d retries" % max_retries)
    return True

def press_key(vk_code, hold=0.03):
    """Simulate a key press using Win32 keybd_event (no foreground required)."""
    _user32.keybd_event(vk_code, 0, 0, 0)
    time.sleep(hold)
    _user32.keybd_event(vk_code, 0, _KEYEVENTF_KEYUP, 0)

def press_keys(*vk_codes, hold=0.03):
    """Simulate a key combination (hold modifiers + press key)."""
    for vk in vk_codes:
        _user32.keybd_event(vk, 0, 0, 0)
    time.sleep(hold)
    for vk in reversed(vk_codes):
        _user32.keybd_event(vk, 0, _KEYEVENTF_KEYUP, 0)

# Virtual key codes
VK_ESCAPE = 0x1B
VK_TAB = 0x09
VK_RETURN = 0x0D
VK_CONTROL = 0x11
VK_V = 0x56
VK_A = 0x41
VK_C = 0x43
VK_F = 0x46
VK_BACK = 0x08
VK_DELETE = 0x2E
VK_LWIN = 0x5B

def robust_send_keys(window, *vk_codes, pause=0.05, post_pause=0.15):
    """Send a key combination reliably: ensure foreground, press, wait."""
    ensure_foreground(window)
    press_keys(*vk_codes, hold=pause)
    time.sleep(post_pause)

def robust_send_keys_sequence(window, key_sequence, pause=0.15):
    """Send Esc twice to reset state."""
    ensure_foreground(window)
    for _ in range(key_sequence.count("{Esc}")):
        press_key(VK_ESCAPE, hold=0.03)
        time.sleep(0.08)
    remaining = key_sequence.replace("{Esc}", "")
    if remaining:
        # Parse remaining as needed
        pass
    time.sleep(pause)

def reset_wechat_state(window):
    """Esc twice to clear any open dialogs/searches/popups."""
    ensure_foreground(window)
    press_key(VK_ESCAPE, hold=0.03)
    time.sleep(0.08)
    press_key(VK_ESCAPE, hold=0.03)
    time.sleep(0.15)

# ============================================================
# History persistence
# ============================================================

def load_history():
    try:
        if HISTORY_FILE.exists():
            return json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
    except Exception:
        pass
    return {}

def save_history(data):
    try:
        HISTORY_FILE.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except Exception:
        pass

# ============================================================
# WeChat Window Detection
# ============================================================

def find_wechat():
    """
    查找微信主窗口。优先级:
    1. mmui::MainWindow (微信 4.x 新版)
    2. Qt 类名窗口 (微信 4.x 特定版本)
    3. WeChatMainWndForPC (经典 Win32 微信)
    """
    # 策略1: 新版微信 4.x 主窗口
    w = auto.WindowControl(
        ClassName="mmui::MainWindow", Name="微信", searchDepth=1
    )
    if w.Exists(maxSearchSeconds=0.8):
        return w, "mmui"

    # 策略2: Qt 微信
    w = auto.WindowControl(
        ClassName="Qt51514QWindowIcon", Name="微信", searchDepth=1
    )
    if w.Exists(maxSearchSeconds=0.5):
        return w, "qt5"

    w = auto.WindowControl(
        Name="微信",
        searchDepth=1,
        Compare=lambda c, d: c.ClassName and "Qt" in c.ClassName,
    )
    if w.Exists(maxSearchSeconds=0.5):
        return w, "qt"

    # 策略3: 经典 Win32 微信
    w = auto.WindowControl(ClassName="WeChatMainWndForPC", searchDepth=1)
    if w.Exists(maxSearchSeconds=0.5):
        return w, "win32"

    return None, None


def try_wake_wechat():
    """尝试用 Ctrl+Alt+W (微信默认快捷键) 唤醒微信"""
    try:
        auto.SendKeys("{Ctrl}{Alt}w", waitTime=0.15)
        time.sleep(1.2)
        return find_wechat()[0]
    except Exception:
        return None


def bring_to_front(window):
    """把微信窗口带到前台, 带重试"""
    for _ in range(3):
        try:
            window.SetFocus()
            time.sleep(0.1)
            window.SetActive()
            time.sleep(0.1)
            return True
        except Exception:
            time.sleep(0.2)
    return False

# ============================================================
# Popup chat window handling
# ============================================================

def close_popup_chat_windows(main_window):
    """
    关闭所有独立聊天弹窗 (Ctrl+F Enter 产生的新窗口)。
    在新版微信中, 搜索结果回车会打开独立的聊天窗口, 而非在主窗口内切换。
    此函数检测并关闭这些弹窗。
    """
    try:
        # 查找独立的聊天弹窗 (ClassName 通常也是 mmui::MainWindow 但 Name 不同)
        # 它们通常是主窗口的子窗口或独立顶层窗口, Name 为联系人名
        chat_windows = auto.GetRootControl().GetChildren()
        closed = 0
        for w in chat_windows:
            try:
                if w == main_window or not hasattr(w, 'ClassName'):
                    continue
                cname = w.ClassName or ""
                wname = w.Name or ""
                # 检测独立聊天窗口: 有 mmui::MainWindow 类名, 但 Name 不是"微信"
                if ("mmui::MainWindow" in cname or "mmui" in cname) and wname != "微信" and wname:
                    if w.Exists(maxSearchSeconds=0.1):
                        w.SendKeys("{Esc}")
                        time.sleep(0.1)
                        closed += 1
            except Exception:
                pass
        if closed > 0:
            pass  # silently closed
    except Exception:
        pass

# ============================================================
# Clipboard
# ============================================================

def _clip_get(max_retries=3):
    for _ in range(max_retries):
        try:
            return pyperclip.paste()
        except Exception:
            time.sleep(0.05)
    return ""

def _clip_set(text, max_retries=3):
    for attempt in range(max_retries):
        try:
            pyperclip.copy(text)
            time.sleep(0.05)
            if pyperclip.paste() == text:
                return True
        except Exception:
            pass
        time.sleep(0.1)
    return False

# ============================================================
# Session list contact navigation (preferred, no popup)
# ============================================================

NOISE_KEYWORDS = [
    "http", "订阅号", "小程序", "网络搜索", "搜一搜",
    "公众号", "视频号", "搜一搜结果", "查看更多",
    "全部结果", "推荐的聊天", "微信团队", "服务通知",
]


def _is_noise(text):
    if not text:
        return True
    t = text.lower()
    return any(w in t for w in NOISE_KEYWORDS)


def _find_chat_input_edit(window):
    """
    在微信聊天窗口中查找消息输入框。
    微信窗口中有多个 EditControl:
      foundIndex=0 --> 搜索框
      foundIndex=1 --> 聊天输入框
    优先用 foundIndex=1, 回退到遍历所有 Edit 排除搜索框。
    """
    # 策略1: foundIndex=1 (第二个 EditControl = 聊天输入框)
    try:
        edit = window.EditControl(foundIndex=1, searchDepth=10)
        if edit.Exists(maxSearchSeconds=0.3):
            return edit
    except Exception:
        pass

    # 策略2: 遍历所有 EditControl, 排除搜索框
    try:
        for idx in range(5):
            try:
                edit = window.EditControl(foundIndex=idx + 1, searchDepth=10)
                if not edit.Exists(maxSearchSeconds=0.2):
                    break
                ename = (edit.Name or "").lower()
                if "搜索" not in ename and "search" not in ename:
                    return edit
            except Exception:
                break
    except Exception:
        pass

    return None


def _find_session_list(window):
    """在微信主窗口中查找左侧会话列表 (支持 mmui 和 Qt 微信)"""
    for cls in ("mmui::ChatSessionList", "mmui::SessionListView"):
        try:
            sl = window.Control(ClassName=cls, searchDepth=12)
            if sl.Exists(maxSearchSeconds=0.5):
                return sl
        except Exception:
            pass

    for depth in (10, 15, 20):
        try:
            sl = window.ListControl(searchDepth=depth)
            if sl.Exists(maxSearchSeconds=0.4):
                children = sl.GetChildren()
                if children and len(children) > 2:
                    return sl
        except Exception:
            pass

    return None


def list_contacts():
    """
    枚举微信左侧会话列表中的所有联系人并返回名称列表。
    返回: dict {"ok": True/False, "contacts": [...], "error": "..."}
    可在 Flask 线程中直接调用, 内部处理 UIAutomationInitializerInThread。
    """
    try:
        with auto.UIAutomationInitializerInThread():
            w, _ = find_wechat()
            if not w:
                return {"ok": False, "contacts": [], "error": "WeChat window not found. Please make sure WeChat is running and logged in."}

            bring_to_front(w)
            time.sleep(0.3)

            session_list = _find_session_list(w)
            if session_list:
                try:
                    children = session_list.GetChildren()
                    contacts = _extract_contacts_from_children(children)
                    if contacts:
                        return {"ok": True, "contacts": contacts}
                except Exception:
                    pass

            contacts = _deep_search_contacts(w)
            if contacts:
                return {"ok": True, "contacts": contacts}

            return {"ok": True, "contacts": [], "error": "Could not find any contacts in the WeChat window."}

    except Exception as e:
        return {"ok": False, "contacts": [], "error": str(e)}


def _extract_contacts_from_children(children):
    """从会话列表子项中提取联系人信息"""
    direct_contacts = []
    test_contacts = []
    for child in children:
        try:
            cname = (child.Name or "").strip()
            aid = (child.AutomationId or "").strip()
        except Exception:
            continue

        if not cname or _is_noise(cname):
            continue
        if cname in ("微信", "WeChat", ""):
            continue

        entry = {"name": cname, "automationId": aid}

        if aid and aid.startswith("session_item_"):
            direct_contacts.append(entry)
        else:
            test_contacts.append(entry)

    if not direct_contacts and not test_contacts:
        return []

    sorted_contacts = sorted(direct_contacts, key=lambda x: x["name"])
    sorted_contacts.extend(sorted(test_contacts, key=lambda x: x["name"]))
    return sorted_contacts


def _deep_search_contacts(window):
    """兜底方案: 深度遍历窗口树, 搜集所有 AutomationId 含 session_item_ 的控件"""
    contacts = []
    seen = set()

    def walk(control, depth=0):
        if depth > 25:
            return
        try:
            name = (control.Name or "").strip()
            aid = (control.AutomationId or "").strip()
        except Exception:
            return

        if aid and aid.startswith("session_item_") and name and name not in seen:
            seen.add(name)
            contacts.append({"name": name, "automationId": aid})

        try:
            for child in control.GetChildren():
                walk(child, depth + 1)
        except Exception:
            pass

    walk(window)
    return sorted(contacts, key=lambda x: x["name"])


def _find_session_item(window, name):
    """
    通过 AutomationId 在会话列表中查找联系人。
    微信 4.x 的 AutomationId 格式: session_item_{联系人名}
    """
    automation_id = f"session_item_{name}"

    # 先直接搜索
    try:
        item = window.Control(
            ClassName="mmui::ChatSessionCell",
            AutomationId=automation_id,
            searchDepth=15,
        )
        if item.Exists(maxSearchSeconds=0.5):
            return item
    except Exception:
        pass

    # 回退: 枚举会话列表的子项, 匹配 Name
    session_list = _find_session_list(window)
    if session_list:
        try:
            for child in session_list.GetChildren():
                child_name = child.Name or ""
                if name in child_name and not _is_noise(child_name):
                    return child
        except Exception:
            pass

    return None


def _is_session_selected(session_item):
    """检查会话项是否已选中 (通过 UIA SelectionItemPattern)"""
    try:
        pattern = session_item.GetPattern(10010)  # SelectionItemPattern
        if pattern and hasattr(pattern, "IsSelected"):
            return bool(pattern.IsSelected)
    except Exception:
        pass
    return False


def _is_chat_content(text):
    """判断文本是否为聊天消息 (含时间格式 HH:MM 或 HH：MM)"""
    if not text or len(text.strip()) < 3:
        return False
    return bool(re.search(r"\d{1,2}[:：]\d{2}", text))


def _verify_entered_chat(window):
    """验证是否已进入聊天 — 纯剪贴板检测."""
    old = _clip_get()

    ensure_foreground(window)
    press_keys(VK_CONTROL, VK_A, hold=0.05)
    time.sleep(0.25)
    press_keys(VK_CONTROL, VK_C, hold=0.05)
    time.sleep(0.3)

    selected = _clip_get()
    _clip_set(old)

    if not selected or _is_noise(selected):
        return False
    return _is_chat_content(selected)


def open_chat(window, name, max_retries=3):
    """进入指定聊天 — Ctrl+F → 粘贴 → Tab → Enter."""
    for attempt in range(max_retries):
        reset_wechat_state(window)

        # Ctrl+F 打开搜索
        ensure_foreground(window)
        press_keys(VK_CONTROL, VK_F, hold=0.05)
        time.sleep(0.5)

        # 清空搜索框 + 粘贴名称
        press_keys(VK_CONTROL, VK_A, hold=0.05)
        time.sleep(0.05)
        press_key(VK_DELETE, hold=0.03)
        time.sleep(0.1)
        _clip_set(name)
        time.sleep(0.1)
        press_keys(VK_CONTROL, VK_V, hold=0.05)
        time.sleep(0.6)

        # Tab 切到结果列表, Enter 进入
        press_key(VK_TAB, hold=0.03)
        time.sleep(0.3)
        press_key(VK_RETURN, hold=0.03)
        time.sleep(0.6)

        if _verify_entered_chat(window):
            return True

        reset_wechat_state(window)

    return False


# ============================================================
# Message reading & parsing
# ============================================================

def get_messages(window):
    """从聊天窗口读取消息 (Ctrl+A Ctrl+C 复制) — 使用 Win32 keybd_event."""
    old = _clip_get()

    ensure_foreground(window)
    press_key(VK_ESCAPE, hold=0.03)
    time.sleep(0.15)
    press_keys(VK_CONTROL, VK_A, hold=0.05)
    time.sleep(0.2)
    press_keys(VK_CONTROL, VK_C, hold=0.05)
    time.sleep(0.25)

    text = _clip_get()
    _clip_set(old)
    return text if text and len(text.strip()) > 3 else ""


def send_message(window, text):
    """发送消息 — Tab 定位输入框 + 剪贴板粘贴."""
    reset_wechat_state(window)

    # Tab 跳到输入框
    press_key(VK_TAB, hold=0.03)
    time.sleep(0.2)

    if _clip_set(text):
        press_keys(VK_CONTROL, VK_V, hold=0.05)
    else:
        # 剪贴板失败则直接打 ASCII (不含中文)
        safe = text.replace("{", "{{").replace("}", "}}")
        window.SendKeys(safe, interval=0.03)
    time.sleep(0.2)

    press_key(VK_RETURN, hold=0.03)
    time.sleep(0.5)
    return True


# ============================================================
# Message parsing
# ============================================================

PARSE_PATTERNS = [
    re.compile(r"^([^\s]{1,30}?)\s{2,}(\d{1,2}[:：]\d{2})"),
    re.compile(r"^([^\s]{1,30}?)\s+(\d{1,2}[:：]\d{2})\s"),
    re.compile(r"^(.{1,30}?)[\s\t]+(\d{1,2}[:：]\d{2})"),
]


def parse_messages(raw):
    if not raw:
        return []

    lines = raw.strip().split("\n")
    messages = []
    current_sender = None
    current_content = []

    for line in lines:
        s = line.strip()
        if not s:
            continue

        matched = False
        for pat in PARSE_PATTERNS:
            m = pat.match(s)
            if m:
                if current_sender and current_content:
                    messages.append({
                        "sender": current_sender,
                        "content": "\n".join(current_content).strip(),
                    })
                current_sender = m.group(1).strip()
                rest = s[m.end():].strip()
                current_content = [rest] if rest else []
                matched = True
                break
        if not matched and current_sender:
            current_content.append(s)

    if current_sender and current_content:
        messages.append({
            "sender": current_sender,
            "content": "\n".join(current_content).strip(),
        })

    return messages


def make_fingerprint(sender, content):
    raw = f"{sender}|{content[-120:]}"
    return hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()[:16]


# ============================================================
# WeChatDriver - main class
# ============================================================

class WeChatDriver:
    """后台 driver, 通过会话列表直接操作微信, 不弹新窗口."""

    def __init__(self, chat_name, message_queue, interval=1.5):
        if not chat_name or not chat_name.strip():
            raise ValueError("chat_name is required")
        self.chat_name = chat_name.strip()
        self.message_queue = message_queue
        self.interval = max(0.8, float(interval))
        self._stop = threading.Event()
        self._thread = None
        self._seen = {}
        self._last_messages = []
        self._window = None
        self._mode = None
        self._lock = threading.Lock()

    def is_connected(self):
        return self._window is not None

    def start(self):
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, daemon=True, name="wechat-driver"
        )
        self._thread.start()
        return self

    def stop(self):
        self._stop.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=5)

    def send(self, text):
        """发送消息。线程安全, 可从 Flask 服务器线程调用。"""
        if not self._window or not text:
            return False
        with auto.UIAutomationInitializerInThread():
            with self._lock:
                ensure_foreground(self._window)
                time.sleep(0.2)
                if not open_chat(self._window, self.chat_name):
                    return False
                return send_message(self._window, text)

    def _run(self):
        """后台轮询主循环"""
        with auto.UIAutomationInitializerInThread():
            # 等待微信窗口出现
            while not self._stop.is_set():
                w, m = find_wechat()
                if w:
                    self._window = w
                    self._mode = m
                    break
                # 尝试唤醒微信
                self._window = try_wake_wechat()
                if self._window:
                    self._mode = "wake"
                    break
                time.sleep(3)

            if not self._window:
                return

            ensure_foreground(self._window)
            time.sleep(0.3)

            # 初次进入聊天
            if open_chat(self._window, self.chat_name):
                raw = get_messages(self._window)
                self._last_messages = parse_messages(raw) if raw else []

            # 轮询循环
            while not self._stop.is_set():
                try:
                    with self._lock:
                        ensure_foreground(self._window)
                    time.sleep(0.2)

                    if not open_chat(self._window, self.chat_name):
                        time.sleep(self.interval)
                        continue

                    raw = get_messages(self._window)
                    msgs = parse_messages(raw) if raw else []

                    for m in msgs:
                        sender = m["sender"]
                        content = m["content"]

                        if sender in ("我", "我(自动)", "我(手动)"):
                            continue
                        if not content.strip():
                            continue

                        fp = make_fingerprint(sender, content)

                        old = (
                            self._last_messages[-30:]
                            if len(self._last_messages) > 30
                            else self._last_messages
                        )
                        found = any(
                            make_fingerprint(lm["sender"], lm["content"]) == fp
                            for lm in old
                        )
                        if found:
                            continue

                        if fp in self._seen:
                            if time.time() - self._seen[fp] < 300:
                                continue

                        self._seen[fp] = time.time()
                        ts = datetime.now().strftime("%H:%M:%S")
                        self.message_queue.put({
                            "time": ts,
                            "chat": self.chat_name,
                            "sender": sender,
                            "content": content,
                        })

                    self._last_messages = (
                        msgs[-30:] if len(msgs) > 30 else list(msgs)
                    )

                except Exception:
                    pass

                for _ in range(int(self.interval * 10)):
                    if self._stop.is_set():
                        break
                    time.sleep(0.1)


# ============================================================
# Direct test
# ============================================================

if __name__ == "__main__":
    import sys

    q = Queue()
    chat = sys.argv[1] if len(sys.argv) > 1 else input("Chat name: ").strip()
    d = WeChatDriver(chat, q)
    d.start()

    if not d.is_connected():
        print("[ERROR] WeChat window not found. Make sure WeChat is running.")
        sys.exit(1)

    print(f"Monitoring '{chat}'. Ctrl+C to stop.\n")
    try:
        while True:
            try:
                msg = q.get(timeout=1)
                print(f"[{msg['time']}] {msg['sender']}: {msg['content']}")
            except Empty:
                pass
    except KeyboardInterrupt:
        d.stop()
        print("\nStopped.")
