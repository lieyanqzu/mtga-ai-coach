"""通用生物类别统计与用户套牌战术笔记。"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Annotated, Literal

from pydantic import ConfigDict, Field, TypeAdapter
from pydantic.dataclasses import dataclass as validated

from mtga_coach.card_db import CardDatabase
from mtga_coach.state_store import MatchState
from mtga_coach.storage import storage_lock, write_json_atomic

DEFAULT_PLAYBOOK_PATH = Path.home() / ".mtga-coach-playbooks.json"


Quantity = Annotated[int, Field(strict=True, gt=0)]
CardName = Annotated[str, Field(min_length=1, pattern=r"\S")]


@validated(config=ConfigDict(extra="forbid"))
class BoardPlan:
    """按完整牌名记录相对注册牌表的目标换备。"""

    condition: str = ""
    sideboard_in: dict[CardName, Quantity] = field(default_factory=dict)
    sideboard_out: dict[CardName, Quantity] = field(default_factory=dict)


@validated(config=ConfigDict(extra="forbid"))
class Adjustment(BoardPlan):
    """条件成立时相对基础方案的增量调整。"""

    trigger: CardName = field(kw_only=True)


@validated(config=ConfigDict(extra="forbid"))
class Matchup:
    """区分先后手的对局策略及样本量。"""

    matchup: CardName
    format: str = ""
    best_of: Literal[3] = 3
    on_play: BoardPlan | None = None
    on_draw: BoardPlan | None = None
    adjustments: list[Adjustment] = field(default_factory=list)
    games_played: Annotated[int, Field(ge=0, strict=True)] = 0
    games_won: Annotated[int, Field(ge=0, strict=True)] = 0
    notes: str = ""

    def __post_init__(self) -> None:
        """拒绝超过样本量的胜场。"""
        if self.games_won > self.games_played:
            raise ValueError("胜场不能超过小局总数")


MATCHUPS = TypeAdapter(list[Matchup])


@dataclass(frozen=True)
class DeckPlaybook:
    """持久化保存的单套牌战术指南（按非地主牌指纹相似度自动复用）。"""

    id: str
    name: str
    core_card_names: tuple[str, ...]
    strategy_notes: str
    mulligan_guide: str = ""
    key_combos: str = ""
    updated_at: str = ""
    spell_counts: dict[str, int] = field(default_factory=dict)
    land_counts: dict[str, int] = field(default_factory=dict)
    format_key: str = ""
    commanders: tuple[str, ...] = ()
    revision: int = 0
    matchups: list[Matchup] = field(default_factory=list)


def analyze_deck_auto_insights(match: MatchState, card_db: CardDatabase) -> list[str]:
    """有选择生物类别的牌时，按当前主牌实际数量统计印刷类别覆盖。"""
    counts: Counter[str] = Counter()
    choices = []
    for gid, quantity in match.initial_deck.items():
        card = card_db.get_card(gid)
        if not card or quantity <= 0:
            continue
        if "choose a creature type" in card.oracle_text_en.casefold():
            choices.append(card.display_name)
        if "Creature" in card.types:
            for subtype in card.subtypes:
                counts[subtype] += quantity
    if not choices or not counts:
        return []
    coverage = "、".join(f"{kind} ×{total}" for kind, total in counts.most_common(5))
    return [
        f"{'、'.join(choices)} 可选择生物类别。主牌生物的牌面类别覆盖（最多列五种）为 {coverage}。结合手牌和异能用途选择。"
    ]


def _deck_counts(deck: Counter[int], db: CardDatabase) -> tuple[Counter[str], Counter[str]]:
    """合并同名不同印次，分别统计非地和地牌。"""
    spells, lands = Counter(), Counter()
    for gid, qty in deck.items():
        card = db.get_card(gid)
        if card and card.name_en and qty > 0:
            (lands if card.is_land else spells)[card.name_en] += qty
    return spells, lands


def _format_key(event: str) -> str:
    """仅归类可识别的赛制，未知活动不强行推断。"""
    name = event.casefold()
    if "draft" in name or "sealed" in name:
        return "limited:" + name
    for fmt in ("brawl", "timeless", "historic", "alchemy", "pioneer", "explorer", "standard"):
        if fmt in name:
            return fmt
    return ""


def _commanders(ids: list[int] | None, db: CardDatabase) -> tuple[str, ...]:
    """按指挥官名称匹配，无法识别时仅匹配相同编号。"""
    return tuple(
        sorted(
            c.name_en if (c := db.get_card(gid)) and c.name_en else str(gid) for gid in ids or []
        )
    )


def _similarity(a: Counter[str], b: Counter[str]) -> float:
    """按实际张数计算多重集 Jaccard 相似度。"""
    return sum((a & b).values()) / max(1, sum((a | b).values()))


class PlaybookStore:
    """持久化套牌 Playbook 存储（基于非地主牌 Jaccard 相似度自动复用，微调单卡无需重写）。"""

    def __init__(self, path: Path = DEFAULT_PLAYBOOK_PATH) -> None:
        self.path = path
        self._playbooks: list[DeckPlaybook] = []
        self._load()

    def _load(self, *, for_write: bool = False) -> None:
        """读取旧版与当前笔记。读取异常时禁用匹配，写入前则拒绝覆盖原文件。"""
        self._playbooks.clear()
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8-sig"))
            if not isinstance(raw, list) or any(
                not isinstance(item, dict)
                or not isinstance(item.get("core_card_names"), list)
                or not item.get("name")
                or not isinstance(item.get("revision", 0), int)
                or not isinstance(item.get("commanders", []), list)
                or any(
                    not isinstance(item.get(k, {}), dict)
                    or any(type(n) is not int or n <= 0 for n in item[k].values())
                    for k in ("spell_counts", "land_counts")
                    if k in item
                )
                for item in raw
            ):
                raise ValueError("笔记结构错误")
            for item in raw:
                item["matchups"] = MATCHUPS.validate_python(item.get("matchups", []))
        except FileNotFoundError:
            return
        except (OSError, ValueError, RecursionError) as exc:
            if for_write:
                raise ValueError("现有 Playbook 无法读取，已保留原文件。") from exc
            return
        for item in raw:
            self._playbooks.append(
                DeckPlaybook(
                    id=str(item.get("id", "")),
                    name=str(item.get("name", "")),
                    core_card_names=tuple(str(x) for x in item.get("core_card_names", [])),
                    strategy_notes=str(item.get("strategy_notes", "")),
                    mulligan_guide=str(item.get("mulligan_guide", "")),
                    key_combos=str(item.get("key_combos", "")),
                    updated_at=str(item.get("updated_at", "")),
                    spell_counts=item.get("spell_counts", {}),
                    land_counts=item.get("land_counts", {}),
                    format_key=str(item.get("format_key", "")),
                    commanders=tuple(item.get("commanders", [])),
                    matchups=item["matchups"],
                    revision=item.get("revision", 0),
                )
            )

    def _save(self) -> None:
        payload = [asdict(pb) for pb in self._playbooks]
        write_json_atomic(self.path, payload)

    def list_playbooks(self) -> list[DeckPlaybook]:
        """返回所有已保存的套牌 Playbook。"""
        self._load()
        return list(self._playbooks)

    def find_matching(
        self,
        deck: Counter[int],
        card_db: CardDatabase,
        min_similarity: float = 0.60,
        *,
        event_id: str = "",
        commanders: list[int] | None = None,
    ) -> tuple[DeckPlaybook, float] | None:
        """按非地主牌 Jaccard 相似度自动匹配最贴合的已保存 Playbook。"""
        self._load()
        if not deck or not self._playbooks:
            return None
        spells, lands = _deck_counts(deck, card_db)
        if not spells:
            return None
        fmt = _format_key(event_id)
        leaders = _commanders(commanders, card_db)
        best: tuple[DeckPlaybook, float] | None = None
        for pb in self._playbooks:
            if pb.commanders != leaders or (fmt and pb.format_key and fmt != pb.format_key):
                continue
            if pb.spell_counts:
                sim = _similarity(spells, Counter(pb.spell_counts))
                if sim < min_similarity:
                    continue
                if lands or pb.land_counts:
                    sim = 0.85 * sim + 0.15 * _similarity(lands, Counter(pb.land_counts))
            else:
                # 旧笔记没有数量信息，保留原集合算法，不伪造每张牌的数量。
                names = set(pb.core_card_names)
                sim = len(names & spells.keys()) / len(names | spells.keys())
            if sim >= min_similarity and (best is None or sim > best[1]):
                best = (pb, sim)
        return best

    def save_playbook(
        self,
        name: str,
        deck: Counter[int],
        card_db: CardDatabase,
        strategy_notes: str,
        mulligan_guide: str = "",
        key_combos: str = "",
        *,
        matchups: list[Matchup] | None = None,
        overwrite: bool = False,
        event_id: str = "",
        commanders: list[int] | None = None,
    ) -> DeckPlaybook:
        """保存当前套牌的战术笔记，仅同名或相同标识更新原笔记。"""
        spells, lands = _deck_counts(deck, card_db)
        core_names = tuple(sorted(spells))
        if not core_names:
            raise ValueError("没有可用于匹配的非地牌，未保存笔记。")
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        pb_id = name.strip().lower().replace(" ", "-")

        observed = next(
            (pb for pb in self._playbooks if pb.id == pb_id or pb.name == name.strip()), None
        )
        with storage_lock(self.path):
            self._load(for_write=True)
            index = next(
                (
                    i
                    for i, pb in enumerate(self._playbooks)
                    if pb.id == pb_id or pb.name == name.strip()
                ),
                None,
            )
            current = self._playbooks[index] if index is not None else None
            if current and not overwrite:
                raise ValueError("已有同名笔记，未覆盖。更新时请明确指定 overwrite=True。")
            if overwrite and current != observed:
                raise ValueError("笔记已由其他客户端更新，未覆盖。请重新查看笔记。")
            new_pb = DeckPlaybook(
                id=pb_id,
                name=name.strip(),
                core_card_names=core_names,
                strategy_notes=strategy_notes.strip(),
                mulligan_guide=mulligan_guide.strip(),
                key_combos=key_combos.strip(),
                updated_at=now_str,
                spell_counts=dict(spells),
                land_counts=dict(lands),
                format_key=_format_key(event_id),
                commanders=_commanders(commanders, card_db),
                matchups=matchups
                if matchups is not None
                else (current.matchups if current else []),
                revision=current.revision + 1 if current else 1,
            )
            if index is None:
                self._playbooks.append(new_pb)
            else:
                self._playbooks[index] = new_pb
            self._save()
            return new_pb
