"""万智牌白龙助手桌宠、对话气泡与本地 HTTP IPC 控制客户端。"""

from __future__ import annotations

import argparse
import ctypes
import json
import math
import os
import queue
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from mtga_coach.obs_source import ObsSource
from mtga_coach.storage import write_json_atomic

DEFAULT_OVERLAY_PORT = int(os.environ.get("MTGA_OVERLAY_PORT", "18765"))
CONFIG_STATE_PATH = Path.home() / ".mtga-coach-overlay.json"


# 不同消息等级对应的顶部色带与标签配色
BADGE_STYLES: dict[str, tuple[str, str]] = {
    "SUGGEST": ("出招建议", "#10B981"),
    "DRAFT": ("🃏 轮抓选牌", "#0EA5E9"),
    "PRETHINK": ("⚡ 预思考", "#F59E0B"),
    "WARNING": ("⚠️ 避坑预警", "#EF4444"),
    "THINKING": ("AI 思考中", "#3B82F6"),
    "WIN": ("🏆 对局结束", "#EAB308"),
    "SIDEBOARD": ("局间换备", "#0D9488"),
    "MULLIGAN": ("开局/调度", "#06B6D4"),
    "CHAT": ("💬 旁聊回复", "#8B5CF6"),
    "INFO": ("系统状态", "#64748B"),
}


def resolve_badge_style(raw_badge: str | None) -> tuple[str, str, str]:
    """智能解析中英文 badge 标签，返回 (展示文字, 色带十六进制颜色, 归一化类别)。"""
    raw = (raw_badge or "SUGGEST").strip()
    upper = raw.upper()
    if upper in BADGE_STYLES:
        label, color = BADGE_STYLES[upper]
        return label, color, upper

    # 兼容模型传入的中文自然标签，保留原中文文字并自动匹配语义色带
    if any(k in raw for k in ("结束", "获胜", "胜利", "失利", "终局", "战报")):
        return raw, "#EAB308", "WIN"
    if any(k in raw for k in ("轮抓", "轮抽", "选牌", "抓牌", "P1", "P2", "P3")):
        return raw, "#0EA5E9", "DRAFT"
    if any(k in raw for k in ("旁聊", "回复", "问答", "对话", "收到")):
        return raw, "#8B5CF6", "CHAT"
    if any(k in raw for k in ("预思", "预案", "下回合")):
        return raw, "#F59E0B", "PRETHINK"
    if any(k in raw for k in ("警", "危", "坑", "防", "注意")):
        return raw, "#EF4444", "WARNING"
    if any(k in raw for k in ("调度", "开局", "留牌", "先手", "后手")):
        return raw, "#06B6D4", "MULLIGAN"
    if any(k in raw for k in ("思考", "分析", "等待")):
        return raw, "#3B82F6", "THINKING"
    if any(k in raw for k in ("状态", "就绪", "系统", "COACH")):
        return raw, "#64748B", "INFO"
    return raw, "#10B981", "SUGGEST"


@dataclass
class OverlayMessage:
    """推送到悬浮窗的一条结构化教练消息。"""

    action: str
    warning: str = ""
    reason: str = ""
    badge: str = "SUGGEST"
    meta: str = ""
    timestamp: str = ""


def _load_saved_prefs() -> dict[str, Any]:
    """读取上次保存的窗口位置、置顶与透明度偏好。"""
    if not CONFIG_STATE_PATH.is_file():
        return {}
    try:
        data = json.loads(CONFIG_STATE_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_prefs(prefs: dict[str, Any]) -> None:
    """持久化窗口位置与用户偏好。"""
    try:
        write_json_atomic(CONFIG_STATE_PATH, prefs)
    except OSError:
        pass


def _bounded_number(value: Any, minimum: float, maximum: float) -> float:
    """校验外观数值并限制范围，拒绝布尔值、NaN 和无穷大。"""
    if isinstance(value, bool):
        raise ValueError("外观参数必须为有限数字")
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("外观参数必须为有限数字") from exc
    if not math.isfinite(number):
        raise ValueError("外观参数必须为有限数字")
    return round(max(minimum, min(maximum, number)), 3)


def _saved_number(
    prefs: dict[str, Any], key: str, default: float, minimum: float, maximum: float
) -> float:
    """损坏的历史设置回退默认值，正常设置继续保留。"""
    try:
        return _bounded_number(prefs.get(key, default), minimum, maximum)
    except ValueError:
        return default


class CoachOverlayApp:
    """管理对白、旁聊、偏好和本机通信，Qt 视图仅在开启桌宠时加载。"""

    def __init__(
        self,
        port: int = DEFAULT_OVERLAY_PORT,
        always_on_top: bool | None = None,
        opacity: float | None = None,
        pet_scale: float | None = None,
    ) -> None:
        try:
            from mtga_coach.overlay_ui import CoachWindow, create_application
        except ImportError as exc:
            raise RuntimeError("桌宠界面依赖缺失，请运行 uv sync --extra overlay --locked") from exc

        self.port = port
        self._prefs = _load_saved_prefs()
        self.always_on_top = (
            bool(self._prefs.get("always_on_top", True))
            if always_on_top is None
            else bool(always_on_top)
        )
        self.opacity = (
            _saved_number(self._prefs, "opacity", 0.94, 0.2, 1.0)
            if opacity is None
            else _bounded_number(opacity, 0.2, 1.0)
        )
        self.pet_scale = (
            _saved_number(self._prefs, "pet_scale", 1.0, 0.5, 2.0)
            if pet_scale is None
            else _bounded_number(pet_scale, 0.5, 2.0)
        )
        self.collapsed = False
        self.message_count = 0
        self._queue: queue.Queue[tuple[str, dict[str, Any]]] = queue.Queue()
        self._history: list[OverlayMessage] = []
        self._view_idx = -1
        self._current_badge = "INFO"
        self.obs = ObsSource()
        self._server: ThreadingHTTPServer | None = None
        self._hotkey_thread_id: int | None = None
        self._inbox_lock = threading.Lock()
        self._user_inbox: list[dict[str, Any]] = []
        self._user_msg_seq = 0
        self._shutting_down = False
        self.application = create_application()
        self.root = CoachWindow(self)
        self._start_http_server()
        self._start_global_hotkey()
        self._render_message(
            OverlayMessage(
                action="我在这里。开始对局或轮抓后，我会把建议说给你听。",
                badge="INFO",
                meta="等下一条建议",
                timestamp=datetime.now().strftime("%H:%M:%S"),
            ),
            record_history=False,
        )
        self.root.show()
        self.root.restore_anchor()

    def _render_message(
        self, msg: OverlayMessage, record_history: bool = True, *, update_ui: bool = True
    ) -> None:
        """保存 msg 的完整对白；record_history 控制历史与 OBS，update_ui 控制立即显示。"""
        _, _, badge = resolve_badge_style(msg.badge)
        if not msg.timestamp:
            msg.timestamp = datetime.now().strftime("%H:%M:%S")
        self._current_badge = badge
        if record_history:
            self.obs.publish(badge, msg.action, msg.warning, msg.reason, msg.meta, msg.timestamp)
        if record_history and badge not in ("INFO", "THINKING"):
            self._history.append(msg)
            self._history = self._history[-20:]
            self._view_idx = len(self._history) - 1
        if update_ui:
            self.root.show_message(msg, badge)

    def _show_prev_history(self) -> None:
        """回看上一条完整建议。"""
        if self._view_idx > 0:
            self._view_idx -= 1
            self._render_message(self._history[self._view_idx], record_history=False)

    def _show_next_history(self) -> None:
        """回看下一条完整建议。"""
        if 0 <= self._view_idx < len(self._history) - 1:
            self._view_idx += 1
            self._render_message(self._history[self._view_idx], record_history=False)

    def _show_latest_history(self) -> None:
        """结束回看并恢复最新一条建议。"""
        if self._history:
            self._view_idx = len(self._history) - 1
            self._render_message(self._history[-1], record_history=False)

    def _persist_prefs(self) -> None:
        """保存位置、缩放、透明度及置顶状态。"""
        anchor = self.root._current_anchor()
        self._prefs.update(
            {
                "avatar_x": anchor.x(),
                "avatar_y": anchor.y(),
                "x": self.root.x(),
                "y": self.root.y(),
                "always_on_top": self.always_on_top,
                "opacity": self.opacity,
                "pet_scale": self.pet_scale,
            }
        )
        _save_prefs(self._prefs)

    def set_always_on_top(self, enabled: bool) -> None:
        """修改置顶并保留玩家的选择。"""
        self.always_on_top = bool(enabled)
        self.root.apply_topmost(self.always_on_top)
        self._persist_prefs()

    def set_opacity(self, value: float) -> None:
        """接受 20% 至 100% 的任意透明度，保持角色边缘的逐像素 Alpha。"""
        self.opacity = _bounded_number(value, 0.2, 1.0)
        self.root.apply_appearance()
        self._persist_prefs()

    def set_pet_scale(self, value: float) -> None:
        """接受 50% 至 200% 的角色缩放，并保持对白字号和功能不变。"""
        self.pet_scale = _bounded_number(value, 0.5, 2.0)
        self.root.apply_appearance()
        self._persist_prefs()

    def set_collapsed(self, collapsed: bool) -> None:
        """收起对白时继续显示角色，新建议到来时自动展开。"""
        self.collapsed = bool(collapsed)
        self.root.set_collapsed(self.collapsed)

    def enqueue_user_message(self, text: str, kind: str = "chat") -> dict[str, Any]:
        """线程安全地保存旁聊或立刻决策请求，并通知 GUI。"""
        with self._inbox_lock:
            self._user_msg_seq += 1
            item = {
                "id": self._user_msg_seq,
                "text": text,
                "kind": kind,
                "timestamp": datetime.now().strftime("%H:%M:%S"),
            }
            self._user_inbox.append(item)
        self._queue.put(("user_sent", item))
        return item

    def pop_user_messages(self) -> list[dict[str, Any]]:
        """原子取出全部等待教练处理的玩家消息。"""
        with self._inbox_lock:
            items = list(self._user_inbox)
            self._user_inbox.clear()
            return items

    def pending_user_message_count(self) -> int:
        """读取尚未处理的玩家消息数量。"""
        with self._inbox_lock:
            return len(self._user_inbox)

    def _trigger_decide_now(self) -> None:
        """保留不经过决策过滤的立即分析入口。"""
        self.enqueue_user_message(
            "请无视降噪，立刻针对当前最新盘面给出这一拍的最优操作建议。",
            kind="decide_now",
        )

    def _return_focus_to_mtga(self) -> None:
        """玩家按 Esc 时将输入焦点交还游戏。"""
        if sys.platform == "win32":
            hwnd = ctypes.windll.user32.FindWindowW(None, "MTGA")
            if hwnd:
                ctypes.windll.user32.SetForegroundWindow(hwnd)

    def _start_global_hotkey(self) -> None:
        """保留 Windows Alt+Q 全局旁聊快捷键，线程只向 GUI 投递消息。"""
        if sys.platform != "win32":
            return

        def worker() -> None:
            from ctypes import wintypes

            user32 = ctypes.windll.user32
            self._hotkey_thread_id = int(ctypes.windll.kernel32.GetCurrentThreadId())
            identifier = 0x4D54
            if not user32.RegisterHotKey(None, identifier, 0x0001 | 0x4000, ord("Q")):
                return
            try:
                message = wintypes.MSG()
                while user32.GetMessageW(ctypes.byref(message), None, 0, 0) > 0:
                    if message.message == 0x0312 and message.wParam == identifier:
                        self._queue.put(("focus_chat", {}))
            finally:
                user32.UnregisterHotKey(None, identifier)

        threading.Thread(target=worker, daemon=True).start()

    def _drain_queue(self) -> None:
        """分批处理消息并合并连续推送，及时把主线程交还输入与绘制事件。"""
        deadline = time.monotonic() + 0.008
        pending_message: tuple[OverlayMessage, str] | None = None

        def flush_message() -> None:
            """在其他命令之前显示最新建议，保留消息与旁聊的先后顺序。"""
            nonlocal pending_message
            if pending_message is not None:
                self.root.show_message(*pending_message)
                pending_message = None

        for _ in range(64):
            if self._shutting_down:
                break
            try:
                command, payload = self._queue.get_nowait()
            except queue.Empty:
                break
            if command != "push":
                flush_message()
            try:
                if command == "push":
                    self.message_count += 1
                    message = OverlayMessage(
                        action=str(payload.get("action", "")),
                        warning=str(payload.get("warning", "")),
                        reason=str(payload.get("reason", "")),
                        badge=str(payload.get("badge", "SUGGEST")),
                        meta=str(payload.get("meta", "")),
                        timestamp=datetime.now().strftime("%H:%M:%S"),
                    )
                    self._render_message(message, update_ui=False)
                    pending_message = message, self._current_badge
                elif command == "user_sent":
                    if payload["kind"] == "decide_now":
                        self.obs.status(True)
                    else:
                        self.obs.question(payload["text"])
                    self.root.show_user_message(payload)
                elif command in ("focus_chat", "focus_chat_now"):
                    self.root.focus_chat()
                elif command == "status":
                    self.obs.status(bool(payload.get("thinking", False)))
                    self.root.set_status(
                        str(payload.get("status_text", "")), bool(payload.get("thinking", False))
                    )
                elif command == "config":
                    if "always_on_top" in payload:
                        self.set_always_on_top(payload["always_on_top"])
                    if "opacity" in payload:
                        self.set_opacity(payload["opacity"])
                    if "pet_scale" in payload:
                        self.set_pet_scale(payload["pet_scale"])
                    if "collapsed" in payload:
                        self.set_collapsed(payload["collapsed"])
                elif command == "close":
                    self.shutdown()
                    return
            except ValueError as exc:
                self.root.set_status(str(exc), False)
            if time.monotonic() >= deadline:
                break
        flush_message()

    def _start_http_server(self) -> None:
        """在后台守护线程启动仅监听 127.0.0.1 的本地控制服务。"""
        app = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, _format: str, *_args: Any) -> None:
                return

            def _send_json(self, status: int, body: dict[str, Any]) -> None:
                raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _allow_local_request(self) -> bool:
                """仅接受本机控制客户端请求，拒绝网页来源和非本机 Host。"""
                if (
                    self.headers.get("Host") != f"127.0.0.1:{self.server.server_port}"
                    or "Origin" in self.headers
                ):
                    self._send_json(403, {"ok": False, "error": "仅接受本机客户端"})
                    return False
                return True

            def do_GET(self) -> None:  # noqa: N802
                if not self._allow_local_request():
                    return
                if self.path == "/obs" or self.path.startswith(("/obs?", "/obs/")):
                    if self.headers.get("Sec-Fetch-Site") in ("cross-site", "same-site"):
                        self._send_json(403, {"ok": False, "error": "拒绝跨站读取"})
                        return
                    try:
                        resource = app.obs.response(self.path)
                    except OSError:
                        resource = None
                    if resource is None:
                        self._send_json(404, {"ok": False, "error": "资源不存在"})
                        return
                    mime, content = resource
                    self.send_response(200)
                    self.send_header("Content-Type", mime)
                    self.send_header("Content-Length", str(len(content)))
                    self.send_header(
                        "Cache-Control",
                        "private, max-age=3600" if mime == "image/png" else "no-store",
                    )
                    self.send_header("X-Content-Type-Options", "nosniff")
                    self.send_header("Cross-Origin-Resource-Policy", "same-origin")
                    self.send_header(
                        "Content-Security-Policy",
                        "default-src 'none'; img-src 'self'; style-src 'self' 'unsafe-inline'; "
                        "script-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'",
                    )
                    self.end_headers()
                    try:
                        self.wfile.write(content)
                    except (BrokenPipeError, ConnectionResetError):
                        pass
                    return
                if self.path == "/health":
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "port": self.server.server_port,
                            "obs_url": f"http://127.0.0.1:{self.server.server_port}/obs",
                            "always_on_top": app.always_on_top,
                            "opacity": app.opacity,
                            "collapsed": app.collapsed,
                            "message_count": app.message_count,
                            "pet_scale": app.pet_scale,
                            "renderer": "qt-alpha",
                            "pending_user_messages": app.pending_user_message_count(),
                        },
                    )
                    return
                self._send_json(404, {"ok": False, "error": "not found"})

            def do_POST(self) -> None:  # noqa: N802
                if not self._allow_local_request():
                    return
                if self.headers.get_content_type() != "application/json":
                    self._send_json(415, {"ok": False, "error": "需要 JSON 请求"})
                    return
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if not 0 < length <= 65536:
                        raise ValueError
                    self.connection.settimeout(2)
                    data = json.loads(self.rfile.read(length).decode("utf-8"))
                    if not isinstance(data, dict):
                        raise ValueError
                except (ValueError, TimeoutError, RecursionError):
                    self._send_json(400, {"ok": False, "error": "请求体无效或超过 64 KiB"})
                    return
                if self.path == "/push":
                    app._queue.put(("push", data))
                    self._send_json(200, {"ok": True})
                elif self.path == "/status":
                    app._queue.put(("status", data))
                    self._send_json(200, {"ok": True})
                elif self.path == "/config":
                    try:
                        for key, low, high in (("opacity", 0.2, 1.0), ("pet_scale", 0.5, 2.0)):
                            if key in data:
                                data[key] = _bounded_number(data[key], low, high)
                        for key in ("always_on_top", "collapsed"):
                            if key in data and not isinstance(data[key], bool):
                                raise ValueError("窗口开关须为布尔值")
                    except ValueError as exc:
                        self._send_json(400, {"ok": False, "error": str(exc)})
                        return
                    app._queue.put(("config", data))
                    self._send_json(200, {"ok": True})
                elif self.path == "/inbox/send":
                    txt = str(data.get("text", "")).strip()
                    kind = str(data.get("kind", "chat")).strip() or "chat"
                    if not txt:
                        self._send_json(400, {"ok": False, "error": "empty text"})
                        return
                    item = app.enqueue_user_message(txt, kind=kind)
                    self._send_json(200, {"ok": True, "item": item})
                elif self.path == "/inbox/pop":
                    msgs = app.pop_user_messages()
                    self._send_json(200, {"ok": True, "messages": msgs})
                elif self.path == "/close":
                    app._queue.put(("close", {}))
                    self._send_json(200, {"ok": True})
                else:
                    self._send_json(404, {"ok": False, "error": "not found"})

        self._server = ThreadingHTTPServer(("127.0.0.1", self.port), _Handler)
        thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        thread.start()

    def shutdown(self) -> None:
        """保存全部外观设置，停止服务与热键，并结束 GUI。"""
        if self._shutting_down:
            return
        self._shutting_down = True
        self._persist_prefs()
        self.root._queue_timer.stop()
        self.root._typing_timer.stop()
        self.root._fit_timer.stop()
        self.root.avatar._timer.stop()
        if sys.platform == "win32" and self._hotkey_thread_id:
            ctypes.windll.user32.PostThreadMessageW(self._hotkey_thread_id, 0x0012, 0, 0)
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        self.root.close()
        self.application.quit()

    def run(self) -> None:
        """运行 Qt 事件循环。"""
        self.application.exec()


class OverlayClient:
    """供 MCP Server 与监听脚本调用的轻量级悬浮窗控制与推送客户端。"""

    def __init__(self, port: int = DEFAULT_OVERLAY_PORT) -> None:
        self.port = port
        self.base_url = f"http://127.0.0.1:{port}"
        # 显式禁用系统代理，防止 Windows 系统代理/Clash 劫持 127.0.0.1 回环请求
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        # 不可达退避时间戳：避免悬浮窗关闭时高频轮询反复触发 TCP 超时拖慢循环
        self._last_fail_ts: float = 0.0

    def _request(
        self, method: str, path: str, payload: dict[str, Any] | None = None, timeout: float = 0.35
    ) -> dict[str, Any] | None:
        data = (
            json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
        )
        headers = {"Content-Type": "application/json; charset=utf-8"} if data is not None else {}
        req = urllib.request.Request(
            self.base_url + path, data=data, headers=headers, method=method
        )
        try:
            with self._opener.open(req, timeout=timeout) as resp:
                self._last_fail_ts = 0.0
                return json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError):
            self._last_fail_ts = time.monotonic()
            return None

    def health(self) -> dict[str, Any] | None:
        """检查悬浮窗进程是否在线并返回其状态。"""
        return self._request("GET", "/health", timeout=0.35)

    def is_running(self) -> bool:
        """返回悬浮窗当前是否在线。"""
        res = self.health()
        return bool(res and res.get("ok"))

    def start(
        self,
        always_on_top: bool | None = None,
        opacity: float | None = None,
        pet_scale: float | None = None,
    ) -> bool:
        """启动桌宠；省略外观参数时保留玩家保存的设置。"""
        if self.is_running():
            return self.configure(
                always_on_top=always_on_top, opacity=opacity, pet_scale=pet_scale, collapsed=False
            )
        command = [sys.executable, "-m", "mtga_coach.overlay", "--port", str(self.port)]
        if always_on_top is not None:
            command.append("--topmost" if always_on_top else "--no-topmost")
        if opacity is not None:
            command.extend(["--opacity", str(opacity)])
        if pet_scale is not None:
            command.extend(["--pet-scale", str(pet_scale)])
        flags = 0
        if sys.platform == "win32":
            flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
        subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
            close_fds=True,
        )
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if self.is_running():
                return True
            time.sleep(0.1)
        return False

    def stop(self) -> bool:
        """通知正在运行的悬浮窗优雅关闭。"""
        if not self.is_running():
            return True
        res = self._request("POST", "/close", {})
        return bool(res and res.get("ok"))

    def configure(
        self,
        always_on_top: bool | None = None,
        opacity: float | None = None,
        collapsed: bool | None = None,
        pet_scale: float | None = None,
    ) -> bool:
        """动态修改悬浮窗置顶、透明度或折叠状态。"""
        body: dict[str, Any] = {}
        if always_on_top is not None:
            body["always_on_top"] = always_on_top
        if opacity is not None:
            body["opacity"] = opacity
        if collapsed is not None:
            body["collapsed"] = collapsed
        if pet_scale is not None:
            body["pet_scale"] = pet_scale
        res = self._request("POST", "/config", body)
        return bool(res and res.get("ok"))

    def push_message(
        self,
        action: str,
        warning: str = "",
        reason: str = "",
        badge: str = "SUGGEST",
        meta: str = "",
    ) -> bool:
        """向悬浮窗推送一条新的教练建议卡片。"""
        res = self._request(
            "POST",
            "/push",
            {
                "action": action,
                "warning": warning,
                "reason": reason,
                "badge": badge,
                "meta": meta,
            },
        )
        return bool(res and res.get("ok"))

    def set_status(self, status_text: str, thinking: bool = False) -> bool:
        """仅更新悬浮窗顶部微状态条（例如 AI 正在思考中）。"""
        res = self._request("POST", "/status", {"status_text": status_text, "thinking": thinking})
        return bool(res and res.get("ok"))

    def send_user_message(self, text: str, kind: str = "chat") -> bool:
        """通过本地 HTTP 模拟/注入一条玩家旁聊消息或 decide_now 强制决策信号。"""
        res = self._request("POST", "/inbox/send", {"text": text, "kind": kind})
        return bool(res and res.get("ok"))

    def pop_user_messages(self, backoff_sec: float = 2.5) -> list[dict[str, Any]]:
        """非阻塞拉取并清空悬浮窗中玩家发送的旁聊消息（未启动时自动退避，零性能损耗）。"""
        if self._last_fail_ts and (time.monotonic() - self._last_fail_ts) < backoff_sec:
            return []
        res = self._request("POST", "/inbox/pop", {}, timeout=0.2)
        if not res or not res.get("ok"):
            return []
        msgs = res.get("messages")
        return msgs if isinstance(msgs, list) else []


def main() -> None:
    """启动透明桌宠，支持显式外观参数或恢复保存的偏好。"""
    parser = argparse.ArgumentParser(description="启动万智牌白龙助手桌宠")
    parser.add_argument("--port", type=int, default=DEFAULT_OVERLAY_PORT, help="本地控制端口")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--topmost", dest="always_on_top", action="store_true", help="开启置顶")
    group.add_argument("--no-topmost", dest="always_on_top", action="store_false", help="取消置顶")
    parser.set_defaults(always_on_top=None)
    parser.add_argument("--opacity", type=float, default=None, help="透明度 0.2 至 1.0")
    parser.add_argument("--pet-scale", type=float, default=None, help="角色大小 0.5 至 2.0")
    args = parser.parse_args()
    client = OverlayClient(args.port)
    if client.is_running():
        client.configure(
            always_on_top=args.always_on_top,
            opacity=args.opacity,
            pet_scale=args.pet_scale,
            collapsed=False,
        )
        return
    try:
        app = CoachOverlayApp(
            port=args.port,
            always_on_top=args.always_on_top,
            opacity=args.opacity,
            pet_scale=args.pet_scale,
        )
    except (RuntimeError, ValueError) as exc:
        parser.error(str(exc))
    app.run()


if __name__ == "__main__":
    main()
