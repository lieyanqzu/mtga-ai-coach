"""可选的本地单卡注释。仅在启动时读取，不联网或执行文件内容。"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class CardNote:
    """按使用场景分离通用注释与对手在场提示。"""

    note: str = ""
    opponent: str = ""


class RulingStore:
    """按完整英文牌名匹配本地注释，未配置时为空。"""

    def __init__(self, path: Path | None = None) -> None:
        """读取指定文件或用户配置。文件异常时停用注释并保留状态说明。"""
        configured = os.getenv("MTGA_RULINGS_PATH")
        self.path = path or (
            Path(configured).expanduser()
            if configured
            else Path.home() / ".mtga-coach-rulings.json"
        )
        self._cards: dict[str, CardNote] = {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8-sig"))
            self._cards = self._parse(data)
        except FileNotFoundError:
            self.status = "未找到指定文件" if configured or path else "未配置"
        except (OSError, ValueError, RecursionError):
            self.status = "读取失败，已停用。请检查文件权限、JSON 格式和版本"
        else:
            self.status = f"已加载 {len(self._cards)} 条"

    @staticmethod
    def _parse(data: object) -> dict[str, CardNote]:
        """校验第一版文件，遇到无效条目或重复牌名时抛出 ValueError。"""
        if (
            not isinstance(data, dict)
            or data.get("version") != 1
            or not isinstance(data.get("cards"), dict)
        ):
            raise ValueError("需要 version=1 和 cards 对象")
        result = {}
        for name, fields in data["cards"].items():
            key = name.strip().casefold()
            if not key or key in result or not isinstance(fields, dict) or not fields:
                raise ValueError("无效的牌名或注释")
            if fields.keys() - {"note", "opponent"} or any(
                not isinstance(text, str) or not text.strip() for text in fields.values()
            ):
                raise ValueError("仅接受非空的 note 和 opponent 文本")
            result[key] = CardNote(**{k: " ".join(v.split()) for k, v in fields.items()})
        return result

    def lookup(self, name: str) -> CardNote:
        """返回指定英文牌名的注释，无记录时返回空注释。"""
        return self._cards.get(name.strip().casefold(), CardNote())
