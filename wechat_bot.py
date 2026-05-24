"""
WeChat Auto Reply Bot v3.5 - CLI Mode
======================================
纯 UIAutomation 驱动, 所有 UIA 操作共享 wechat_driver.py 的公共函数。
修复: 输入框定位 (foundIndex=1), 会话列表点击 (避免 Ctrl+F 弹窗)。

启动方式:  python wechat_bot.py listen <联系人> [间隔秒数]
依赖:      pip install uiautomation pyperclip
"""

import time
import re
import json
import sys
import subprocess
from datetime import datetime
from pathlib import Path
import pyperclip

import uiautomation as auto

# 共享 UIA 函数 (从 wechat_driver 导入, 避免代码重复)
from wechat_driver import (
    find_wechat, bring_to_front, open_chat,
    send_message, get_messages, parse_messages,
    close_popup_chat_windows, try_wake_wechat,
    _find_chat_input_edit, _clip_set, _clip_get,
)

# ============================================================
# 配置
# ============================================================

BASE_DIR = Path(__file__).parent
HISTORY_FILE = BASE_DIR / "chat_history.json"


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
# opencode 集成
# ============================================================

def ask_opencode(chat_name, sender, message_text):
    prompt = (
        f"你是一个微信自动回复助手。\n"
        f"聊天对象: {chat_name}\n"
        f"对方发了: {message_text}\n\n"
        f"请用中文回复一条简短、自然的消息（不超过100字），直接给出回复内容，不要加引号或说明。"
    )

    try:
        result = subprocess.run(
            ["opencode", "--no-interactive", "--prompt", prompt],
            capture_output=True, text=True, timeout=30,
            cwd=str(BASE_DIR),
        )
        reply = result.stdout.strip()
        if reply:
            return reply
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass

    # 回退: 写入任务文件等待人工编辑
    task_file = BASE_DIR / "pending_reply.txt"
    task_file.write_text(
        f"聊天: {chat_name}\n发送者: {sender}\n消息: {message_text}\n\n"
        f"请在此输入回复 (保存文件后脚本自动发送):\n",
        encoding="utf-8"
    )
    print(f"\n  [opencode] 消息已写入 {task_file}")
    print(f"  [opencode] 编辑文件输入回复, 脚本会自动检测...")

    last_mtime = task_file.stat().st_mtime
    try:
        while True:
            time.sleep(2)
            try:
                new_mtime = task_file.stat().st_mtime
                if new_mtime > last_mtime:
                    content = task_file.read_text(encoding="utf-8")
                    lines = content.strip().split("\n")
                    reply_lines = []
                    in_reply = False
                    for line in lines:
                        if line.startswith("回复:") or line.startswith("Reply:"):
                            in_reply = True
                            reply_lines.append(
                                line.split(":", 1)[1].strip() if ":" in line else ""
                            )
                        elif (
                            in_reply
                            and line.strip()
                            and not line.startswith("聊天:")
                            and not line.startswith("发送者:")
                            and not line.startswith("消息:")
                            and not line.startswith("请在此")
                        ):
                            reply_lines.append(line.strip())
                    reply = " ".join(filter(None, reply_lines))
                    if reply:
                        task_file.unlink(missing_ok=True)
                        return reply
                    last_mtime = new_mtime
            except Exception:
                pass
    except KeyboardInterrupt:
        task_file.unlink(missing_ok=True)
        return None

    return None


# ============================================================
# 主循环: 监听 + 自动回复
# ============================================================

def main_loop(chat_name, interval=3):
    print("=" * 50)
    print("  WeChat Auto Reply Bot v3.5")
    print("=" * 50)

    print("\n[连接] 检测微信...")
    window, mode = find_wechat()
    if not window:
        print("[连接] 未找到微信窗口, 尝试唤醒...")
        window = try_wake_wechat()
    if not window:
        print("[错误] 找不到微信窗口, 请确保微信已启动并登录")
        return
    print(f"[连接] 已找到微信 ({mode})")

    bring_to_front(window)
    time.sleep(0.2)
    close_popup_chat_windows(window)
    time.sleep(0.2)

    print(f"\n[监听] 聊天: {chat_name}")
    print(f"[监听] 间隔: {interval}s")
    print(f"[监听] 按 Ctrl+C 停止\n")

    last_messages = []
    history = load_history()

    try:
        while True:
            bring_to_front(window)
            time.sleep(0.2)
            close_popup_chat_windows(window)
            time.sleep(0.15)

            if not open_chat(window, chat_name):
                print(f"  [警告] 无法进入聊天 '{chat_name}', 重试...")
                time.sleep(interval)
                continue

            raw = get_messages(window)
            msgs = parse_messages(raw) if raw else []

            new_msgs = []
            for m in msgs:
                fp = f"{m['sender']}|{m['content']}"
                if not last_messages:
                    new_msgs.append(m)
                else:
                    found = any(
                        f"{lm['sender']}|{lm['content']}" == fp
                        for lm in last_messages[-20:]
                    )
                    if not found:
                        new_msgs.append(m)

            last_messages = msgs[-30:] if len(msgs) > 30 else msgs[:]

            for msg in new_msgs:
                sender = msg["sender"]
                content = msg["content"]

                if sender in ("我", "我(自动)", "我(手动)"):
                    continue

                ts = datetime.now().strftime("%H:%M:%S")
                print(f"\n[{ts}] {sender}: {content}")

                if sender not in history:
                    history[sender] = []
                history[sender].append(
                    {"time": ts, "sender": sender, "content": content}
                )
                save_history(history)

                print(f"  [思考] 正在生成回复...")
                reply = ask_opencode(chat_name, sender, content)

                if reply:
                    print(f"  [回复] -> {reply[:80]}")
                    bring_to_front(window)
                    time.sleep(0.3)
                    close_popup_chat_windows(window)
                    time.sleep(0.1)

                    if not open_chat(window, chat_name):
                        print("  [警告] 重新进入聊天失败")
                        continue

                    send_message(window, reply)

                    if "我(自动)" not in history:
                        history["我(自动)"] = []
                    history["我(自动)"].append(
                        {
                            "time": datetime.now().strftime("%H:%M:%S"),
                            "sender": "我(自动)",
                            "content": reply,
                        }
                    )
                    save_history(history)
                elif reply is None:
                    print("  [取消] 跳过此消息")
                else:
                    print("  [跳过] 未生成回复")

            time.sleep(interval)

    except KeyboardInterrupt:
        print("\n[提示] 已停止监听")


# ============================================================
# 快速发送 (不监听)
# ============================================================

def quick_send(chat_name, message):
    window, mode = find_wechat()
    if not window:
        window = try_wake_wechat()
    if not window:
        print("[错误] 找不到微信窗口")
        return False

    bring_to_front(window)
    time.sleep(0.2)
    close_popup_chat_windows(window)
    time.sleep(0.15)

    if not open_chat(window, chat_name):
        print(f"[错误] 无法进入聊天 '{chat_name}'")
        return False

    send_message(window, message)
    return True


# ============================================================
# 入口
# ============================================================

def main():
    if len(sys.argv) < 2:
        print("用法:")
        print("  python wechat_bot.py listen <聊天名称> [间隔秒数]    # 监听+自动回复")
        print("  python wechat_bot.py send <聊天名称> <消息内容>     # 发送单条消息")
        print("  python wechat_bot.py interactive                   # 交互模式")
        return

    cmd = sys.argv[1].lower()

    if cmd == "listen":
        chat = (
            sys.argv[2] if len(sys.argv) > 2 else input("监听哪个聊天: ").strip()
        )
        interval = int(sys.argv[3]) if len(sys.argv) > 3 else 3
        if not chat:
            print("[错误] 请指定聊天名称")
            return
        main_loop(chat, interval)

    elif cmd == "send":
        if len(sys.argv) < 4:
            chat = input("发送给谁: ").strip()
            msg = input("消息内容: ").strip()
        else:
            chat = sys.argv[2]
            msg = " ".join(sys.argv[3:])
        if chat and msg:
            quick_send(chat, msg)
        else:
            print("[错误] 请指定聊天名称和消息内容")

    elif cmd == "interactive":
        window, mode = find_wechat()
        if not window:
            window = try_wake_wechat()
        if not window:
            print("[错误] 找不到微信窗口")
            return
        print(f"[连接] 已找到微信 ({mode})")
        bring_to_front(window)
        time.sleep(0.2)
        close_popup_chat_windows(window)
        time.sleep(0.2)

        while True:
            print("\n" + "-" * 40)
            chat = input("进入聊天 (输入名称, 或 q 退出): ").strip()
            if chat.lower() == "q":
                break
            if not chat:
                continue

            bring_to_front(window)
            time.sleep(0.2)
            close_popup_chat_windows(window)
            time.sleep(0.15)

            if not open_chat(window, chat):
                print(f"[错误] 无法进入 '{chat}'")
                continue

            raw = get_messages(window)
            msgs = parse_messages(raw)
            print(f"\n  [最近 {min(5, len(msgs))} 条消息]")
            for m in msgs[-5:]:
                print(f"    {m['sender']}: {m['content'][:60]}")

            msg = input("\n发送内容 (留空=只看不发): ").strip()
            if msg:
                bring_to_front(window)
                time.sleep(0.2)
                close_popup_chat_windows(window)
                time.sleep(0.15)
                if not open_chat(window, chat):
                    print("[错误] 重新进入聊天失败")
                    continue
                send_message(window, msg)

    else:
        print(f"[错误] 未知命令: {cmd}")


if __name__ == "__main__":
    main()
