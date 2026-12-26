"""本机 OBS 只读输出。网页仅读取显示快照，不访问 Qt、消息队列或历史记录。"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from mtga_coach.pet_states import ASSET_DIR, PET_STATES

_WEB = Path(__file__).parent / "assets" / "obs"
_FILES = {
    "/obs": ("text/html; charset=utf-8", _WEB / "index.html"),
    "/obs/overlay.css": ("text/css; charset=utf-8", _WEB / "overlay.css"),
    "/obs/overlay.js": ("text/javascript; charset=utf-8", _WEB / "overlay.js"),
}
for _name in {item[0] for item in PET_STATES.values()} | {"blink"}:
    _FILES[f"/obs/{_name}.png"] = ("image/png", ASSET_DIR / f"{_name}.png")


@dataclass(frozen=True)
class _Frame:
    """仅包含允许展示的字段，不携带运行路径、用户消息队列或其他内部数据。"""

    badge: str = "INFO"
    action: str = ""
    warning: str = ""
    reason: str = ""
    meta: str = ""
    timestamp: str = ""
    thinking: bool = False
    question: str = ""


class ObsSource:
    """Qt 主线程以替换不可变对象的方式发布快照，HTTP 线程只读。"""

    def __init__(self) -> None:
        self._public = self._chat = _Frame()

    def publish(
        self, badge: str, action: str, warning: str, reason: str, meta: str, timestamp: str
    ) -> None:
        """普通建议更新两份视图，旁聊答复只进入显式开启旁聊的视图。"""
        frame = _Frame(badge, action, warning, reason, meta, timestamp)
        if badge == "CHAT":
            self._chat = replace(frame, question=self._chat.question)
            self._public = replace(self._public, thinking=False)
        else:
            self._public = self._chat = frame

    def question(self, text: str) -> None:
        """仅保留当前提问，不复制聊天历史。"""
        self._chat = _Frame(badge="CHAT", question=text, thinking=True)

    def status(self, thinking: bool) -> None:
        """仅同步思考状态，不转发可能含有私人内容的状态文字。"""
        self._public = replace(self._public, thinking=thinking)
        self._chat = replace(self._chat, thinking=thinking)

    def response(self, target: str) -> tuple[str, bytes] | None:
        """按固定路径返回资源，未知路径返回空；URL 不能指定本地文件。"""
        url = urlsplit(target)
        path = url.path.rstrip("/")
        if path == "/obs/state":
            show_chat = parse_qs(url.query).get("chat") == ["1"]
            frame = self._chat if show_chat else self._public
            data = asdict(frame)
            if not show_chat:
                data.pop("question")
            state = "THINKING" if frame.thinking else frame.badge
            data["face"], data["accent"] = PET_STATES.get(state, PET_STATES["INFO"])
            return "application/json; charset=utf-8", json.dumps(data, ensure_ascii=False).encode()
        if path not in _FILES:
            return None
        mime, asset = _FILES[path]
        return mime, asset.read_bytes()
