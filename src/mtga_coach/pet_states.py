"""桌宠与 OBS 共用的表情和素材定义，不依赖 Qt。"""

from pathlib import Path

ASSET_DIR = Path(__file__).resolve().parent / "assets" / "gpt_niang"
SPRITE_WIDTH = 220
SPRITE_HEIGHT = 280
PET_STATES: dict[str, tuple[str, str]] = {
    "INFO": ("neutral", "#B99ACF"),
    "THINKING": ("thinking", "#A6AED7"),
    "SUGGEST": ("determined", "#A9C9BC"),
    "DRAFT": ("thinking", "#A6C6D8"),
    "PRETHINK": ("thinking", "#D4C1A0"),
    "WARNING": ("warning", "#D5ABAC"),
    "WIN": ("happy", "#D7C6A5"),
    "MULLIGAN": ("thinking", "#A9CBCD"),
    "CHAT": ("wink", "#BEA6D2"),
}
