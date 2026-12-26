"""MTGA 详细日志（Player.log / UTC_Log）增量解析与流式追踪模块。"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

# 仅关心包含对局房间、GRE 事件、客户端请求或人抓/快抓轮抓事件的日志行
_INTERESTING_MARKERS = (
    "greToClientEvent",
    "matchGameRoomStateChangedEvent",
    "ClientToMatchServiceMessage",
    "Draft.Notify",
    "PackCards",
    "DraftPack",
    "PickedCards",
    "DraftStatus",
    "BotDraft",
    "EventPlayerDraft",
    "PlayerDraftMakePick",
    "GrpId",  # 不带事件名前缀的选牌回执，也包括 GrpIds
    "InternalEventName",
    "LogBusinessEvents",
)


@dataclass
class LogEvent:
    """从单条日志中提取出的结构化 JSON 事件。"""

    line_number: int
    payload: dict[str, Any]


def _try_parse_json_line(line: str) -> dict[str, Any] | None:
    """尝试从日志行中提取 JSON 对象（支持纯 JSON 行与带前缀的日志行）。"""
    s = line.strip()
    if not s or "{" not in s:
        return None
    if not any(marker in s for marker in _INTERESTING_MARKERS):
        return None

    start = s.find("{")
    end = s.rfind("}")
    if start < 0 or end <= start:
        return None

    raw = s[start : end + 1]
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


class _EventParser:
    """增量与回放共用解析器，识别客户端分行记录的取消请求。"""

    def __init__(self) -> None:
        self.awaiting_cancel_id = False

    def parse(self, line: str) -> dict[str, Any] | None:
        """只提取取消请求的状态号，不保留客户端请求中的其他内容。"""
        if self.awaiting_cancel_id:
            self.awaiting_cancel_id = False
            match = re.fullmatch(r'\s*"gameStateId"\s*:\s*(\d+)\s*,?\s*', line)
            if match:
                return {"cancelActionStateId": int(match[1])}
        if "ClientMessageType_CancelActionReq" in line:
            if re.fullmatch(r'\s*"type"\s*:\s*"ClientMessageType_CancelActionReq"\s*,\s*', line):
                self.awaiting_cancel_id = True
                return None
            try:
                obj = json.loads(line[line.index("{") : line.rindex("}") + 1])
            except ValueError:
                return None
            if isinstance(obj, dict):
                request = obj.get("payload", obj)
                if (
                    isinstance(request, dict)
                    and request.get("type") == "ClientMessageType_CancelActionReq"
                    and isinstance(request.get("gameStateId"), int)
                ):
                    return {"cancelActionStateId": request["gameStateId"]}
        return _try_parse_json_line(line)


def iter_log_events(log_path: Path) -> Iterator[LogEvent]:
    """顺序遍历完整日志文件中的全部有效事件（用于离线回放）。"""
    parser = _EventParser()
    with log_path.open("r", encoding="utf-8", errors="ignore") as f:
        for idx, line in enumerate(f, start=1):
            payload = parser.parse(line)
            if payload is not None:
                yield LogEvent(line_number=idx, payload=payload)


class IncrementalLogTailer:
    """支持文件截断与轮转检测的实时增量日志读取器。"""

    def __init__(self, log_path: Path) -> None:
        """初始化增量读取器。

        参数:
            log_path: 需要监听的 MTGA 日志文件路径。
        """
        self.log_path = log_path
        self._offset: int = 0
        self._line_number: int = 0
        self._identity: tuple[int, int] | None = None
        self._remainder = b""
        self._anchor = b""
        self._parser = _EventParser()

    def reset(self) -> None:
        """重置读取游标到文件开头。"""
        self._offset = 0
        self._line_number = 0
        self._identity = None
        self._remainder = b""
        self._anchor = b""
        self._parser = _EventParser()

    def switch_file(self, new_log_path: Path) -> None:
        """切换到新的日志文件并从头读取。"""
        self.log_path = new_log_path
        self.reset()

    def poll(self) -> tuple[bool, list[LogEvent]]:
        """拉取自上次读取以来新增的全部日志事件。

        返回:
            (was_reset, events):
            was_reset 为 True 表示检测到文件被重建/截断并已从头读取；
            events 为本次新增解析出的事件列表。
        """
        try:
            stream = self.log_path.open("rb")
        except FileNotFoundError:
            # 轮转时旧文件可能已经移走，等下一次轮询。
            return False, []

        with stream:
            stat = os.fstat(stream.fileno())
            identity = (stat.st_dev, stat.st_ino)
            was_reset = self._identity is not None and (
                identity != self._identity or stat.st_size < self._offset
            )
            # 原文件被清空后可能在两次轮询间重新长到旧偏移以上。
            if not was_reset and self._anchor:
                stream.seek(self._offset - len(self._anchor))
                was_reset = stream.read(len(self._anchor)) != self._anchor
            if was_reset:
                self.reset()
            self._identity = identity
            if stat.st_size == self._offset:
                return was_reset, []
            stream.seek(self._offset)
            chunk = stream.read()
            self._offset = stream.tell()
            self._anchor = (self._anchor + chunk[-64:])[-64:]

        # 按字节拼接半行，避免在中文字符或 CRLF 中间拆分解码。
        lines = (self._remainder + chunk).split(b"\n")
        self._remainder = lines.pop()
        events: list[LogEvent] = []
        for line in lines:
            self._line_number += 1
            payload = self._parser.parse(line.decode("utf-8", errors="replace"))
            if payload is not None:
                events.append(LogEvent(line_number=self._line_number, payload=payload))
        return was_reset, events
