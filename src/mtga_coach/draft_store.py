"""MTGA 轮抓（人抓 + 快抓）实时状态机、轮回失踪牌追踪、跨会话持久化与 40 张组牌视图模块。"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from mtga_coach.card_db import CardDatabase, CardInfo
from mtga_coach.seventeen_lands import (
    CACHE_DIR,
    CUBE_GUIDE,
    POWER_CUBE,
    CardRating,
    SetLimitedData,
    SeventeenLandsClient,
    estimate_mana_value,
    extract_expansion_from_event,
    infer_format_from_event,
)
from mtga_coach.storage import storage_lock, write_json_atomic

LAST_DRAFT_FILE = CACHE_DIR.parent / "last_draft.json"


def _maybe_unwrap_json(val: Any) -> Any:
    """兼容 MTGA 日志中将内层 JSON 再次序列化为字符串的嵌套字段。"""
    if isinstance(val, str):
        s = val.strip()
        if (s.startswith("{") and s.endswith("}")) or (s.startswith("[") and s.endswith("]")):
            try:
                return json.loads(s)
            except json.JSONDecodeError:
                return val
    return val


def _parse_int_id_list(val: Any) -> list[int]:
    """兼容解析逗号分隔字符串（如 '106578,106579'）或整数/字符串数组。"""
    if not val:
        return []
    if isinstance(val, str):
        res: list[int] = []
        for tok in val.split(","):
            tok = tok.strip()
            if tok.isdigit():
                res.append(int(tok))
        return res
    if isinstance(val, list):
        res = []
        for x in val:
            try:
                res.append(int(x))
            except (TypeError, ValueError):
                continue
        return res
    return []


@dataclass
class DraftState:
    """单次 MTGA 轮抓的完整实时内存状态。"""

    active: bool = False
    completed: bool = False
    draft_session_id: int = 1  # 每次新开独立轮抓递增，彻底杜绝两场轮抓同为 P1-N1-S1 令牌冲突
    draft_id: str = ""
    event_name: str = ""
    expansion: str = ""
    event_format: str = "PremierDraft"
    draft_mode: str = ""  # "Human" | "Bot"

    pack_number: int = 0  # 1-indexed (1~3)
    pick_number: int = 0  # 1-indexed (1~15)
    pack_cards: list[int] = field(default_factory=list)
    picked_cards: list[int] = field(default_factory=list)
    # 每次出现新待抓包时自增，用于驱动 wait_for_my_decision 实时唤醒
    pick_seq: int = 0
    # 每次整场轮抓全部抓完时自增，用于 0ms 自动唤醒进入 40 张组牌流程
    completion_seq: int = 0
    # 标记是否是从磁盘恢复的历史轮抓牌池（区别于本会话刚刚完结待组牌的新轮抓）
    restored_from_disk: bool = False
    # 历史见过的每包完整卡牌 (pack, pick) -> list[grpId]（用于 8 人桌轮回失踪牌追踪）
    seen_packs: dict[tuple[int, int], list[int]] = field(default_factory=dict)
    # 我方在每一抓实际抓走的卡牌 (pack, pick) -> list[grpId]（去重防重复记账）
    my_picks_by_slot: dict[tuple[int, int], list[int]] = field(default_factory=dict)

    def has_pending_pick(self) -> bool:
        """统一权威判定：当前是否存在一个尚未被玩家提交选牌的活跃待选卡包。"""
        return (
            self.active
            and bool(self.pack_cards)
            and self.pick_seq > 0
            and (self.pack_number, self.pick_number) not in self.my_picks_by_slot
        )


class DraftStateStore:
    """监听 MTGA 各类轮抓日志事件，支持统一身份校验、8 人桌轮回追踪与跨会话磁盘持久化。"""

    def __init__(
        self,
        card_db: CardDatabase,
        persist_path: Path | None = LAST_DRAFT_FILE,
        session_allocator: Callable[[], int] | None = None,
    ) -> None:
        self.card_db = card_db
        self.persist_path = persist_path
        self._next_event_name = ""
        self._power_cube_hint = ""
        self._revision = 0
        self.persist_warning = ""
        self._session_allocator = session_allocator
        self._session_counter: int = 0
        self.state = DraftState(draft_session_id=self._alloc_session_id())
        self.total_draft_events: int = 0
        self._last_pack_signature: tuple[Any, ...] | None = None
        self._early_receipts: dict[tuple[str, int, int], list[int]] = {}
        # 记录当前日志生命周期内已离开/退役的真实 draftId，防止迟到旧包/旧回执/旧结束包反向污染新场！
        self.retired_draft_ids: set[str] = set()

    def _alloc_session_id(self) -> int:
        """分配严格单调递增的轮抓会话号（支持由 CoachRuntime 跨实时/回放全局统一分配）。"""
        if self._session_allocator is not None:
            sid = int(self._session_allocator())
            self._session_counter = sid
            return sid
        self._session_counter += 1
        return self._session_counter

    def start_new_draft(self) -> None:
        """明确开启一场全新轮抓：将旧场真实 draft_id 退役，递增本地会话号并创建全新空白状态（不重置累计事件计数）。"""
        if self.state.draft_id:
            self.retired_draft_ids.add(self.state.draft_id)
        self._early_receipts.clear()
        self.state = DraftState(draft_session_id=self._alloc_session_id())
        self._last_pack_signature = None

    def resume_existing_draft(self) -> None:
        """同场中途恢复（磁盘加载或日志截断后接续同一轮抓）：保留已抓牌池与抓位去重记录，绝不退役自身 ID。"""
        self.state.draft_session_id = self._alloc_session_id()
        self.state.restored_from_disk = False
        self._last_pack_signature = None

    def reset_for_log_rebuild(self) -> None:
        """全量日志重建/回放专用重置：清空退役集合与内存状态，重新从日志完整还原。"""
        self.retired_draft_ids.clear()
        self._power_cube_hint = ""
        self._next_event_name = ""
        self.state = DraftState(draft_session_id=self._alloc_session_id())
        self.total_draft_events = 0
        self._early_receipts.clear()
        self._last_pack_signature = None

    def suspend_for_log_truncation(self) -> None:
        """实时日志被游戏重启截断/轮转时调用：新日志生命周期清空退役表；若当前有未完结轮抓则挂起保留牌池待同场续传！"""
        self.retired_draft_ids.clear()
        self._early_receipts.clear()
        if (self.state.active or self.state.picked_cards) and not self.state.completed:
            self.save_persisted_state()
            self.state.draft_session_id = self._alloc_session_id()
            self.state.active = False
            self.state.restored_from_disk = True
            self.state.pack_cards = []
            self._last_pack_signature = None
        else:
            self.reset_for_log_rebuild()

    def retire_current_draft(self) -> None:
        """显式退役当前轮抓并回到空闲态（使所有旧 DraftToken 立即作废）。"""
        self.start_new_draft()

    def reset(self, increment_session: bool = True, clear_retired: bool = False) -> None:
        """兼容旧调用方的重置入口：内部委托给语义明确的 reset_for_log_rebuild / retire_current_draft。"""
        if clear_retired:
            self.retired_draft_ids.clear()
        elif self.state.draft_id:
            self.retired_draft_ids.add(self.state.draft_id)
        sid = self._alloc_session_id() if increment_session else self.state.draft_session_id
        self._power_cube_hint = ""
        self._next_event_name = ""
        self.state = DraftState(draft_session_id=sid)
        self.total_draft_events = 0
        self._early_receipts.clear()
        self._last_pack_signature = None

    def bootstrap_from_log_events(self, payloads: list[dict[str, Any]]) -> None:
        """启动或切回实时模式专用的两阶段安全恢复（防止多场历史日志反客为主覆盖当前存档！）：

        1. 先用无盘临时状态机探针完整解析当前日志，确定日志中最新轮抓身份与全部已过期的历史场次；
        2. 只读载入旧磁盘存档，对比最新场身份决定：保留历史存档 / 预置退役历史场后同场无损合并 / 切换全新场；
        3. 合并期间全程禁止写盘，待最终一致状态确立后再落盘一次。
        """
        # 阶段 1：无盘探针解析当前日志（使用独立日志级事件标记与有效状态校验，不依赖场内计数器）
        probe = DraftStateStore(self.card_db, persist_path=None)
        has_draft_events = False
        for p in payloads:
            if probe.ingest_event(p):
                has_draft_events = True

        # 阶段 2：只读载入旧磁盘存档（绝不覆盖）
        disk_probe = DraftStateStore(self.card_db, persist_path=self.persist_path)
        has_disk = disk_probe.load_persisted_if_empty()
        self._revision = disk_probe._revision

        probe_st = probe.state
        probe_has_effective_state = bool(
            probe_st.active
            or probe_st.completed
            or probe_st.draft_id
            or probe_st.picked_cards
            or probe_st.pack_cards
            or probe_st.seen_packs
            or probe.retired_draft_ids
        )

        # 阶段 3a：当前日志无有效轮抓事件/状态 -> 直接保留磁盘存档（若存在）
        if not has_draft_events or not probe_has_effective_state:
            self.reset_for_log_rebuild()
            if has_disk:
                self.load_persisted_if_empty()
            return

        # 阶段 3b：判断日志最新场与旧磁盘存档是否为同一场轮抓，或无 ID 碎片需保守保留旧存档
        disk_st = disk_probe.state
        same_draft_as_disk = False
        preserve_disk_only = False
        if has_disk:
            mode_ok = not (
                disk_st.draft_mode
                and probe_st.draft_mode
                and disk_st.draft_mode != probe_st.draft_mode
            )
            ev_ok = not (
                disk_st.event_name
                and probe_st.event_name
                and disk_st.event_name != probe_st.event_name
            )
            exp_ok = not (
                disk_st.expansion and probe_st.expansion and disk_st.expansion != probe_st.expansion
            )
            if disk_st.draft_id and disk_st.draft_id in probe.retired_draft_ids:
                same_draft_as_disk = False
            elif disk_st.draft_id and probe_st.draft_id:
                same_draft_as_disk = disk_st.draft_id == probe_st.draft_id
            elif not disk_st.draft_id and not probe_st.draft_id:
                # 若磁盘是已完成无 ID 轮抓，而日志出现了活跃新轮抓，则视为开启新场而非同场
                same_draft_as_disk = (
                    mode_ok and ev_ok and exp_ok and not (disk_st.completed and probe_st.active)
                )
            elif disk_st.draft_id and not probe_st.draft_id and not probe.retired_draft_ids:
                # 磁盘有真实 ID、截断日志仅含无 ID 事件（孤立回执或缺少 draftId 的卡包）：
                # 绝不能仅凭无 ID 碎片就退役真实 ID，且严禁将冲突卡包混入原存档！
                overlap_slots = set(disk_st.seen_packs.keys()) & set(probe_st.seen_packs.keys())
                overlap_conflict = any(
                    Counter(disk_st.seen_packs[sl]) != Counter(probe_st.seen_packs[sl])
                    for sl in overlap_slots
                )
                if not disk_st.completed:
                    if not probe_st.seen_packs:
                        same_draft_as_disk = mode_ok and ev_ok and exp_ok
                    elif overlap_conflict:
                        # 任意重叠抓位（如冲突 P1P2，甚至冲突 P1P2 + 后续 P1P3）卡包内容不一致 -> 严格隔离，保留原存档！
                        preserve_disk_only = True
                    else:
                        disk_slot = (disk_st.pack_number, disk_st.pick_number)
                        probe_slot = (probe_st.pack_number, probe_st.pick_number)
                        same_slot_pack_match = (
                            probe_slot == disk_slot
                            and probe_slot in disk_st.seen_packs
                            and bool(probe_st.pack_cards)
                            and Counter(disk_st.seen_packs[probe_slot])
                            == Counter(probe_st.pack_cards)
                        )
                        strict_slot_advance = probe_slot > disk_slot and probe_slot > (0, 0)
                        if (
                            mode_ok
                            and ev_ok
                            and exp_ok
                            and (same_slot_pack_match or strict_slot_advance)
                        ):
                            same_draft_as_disk = True
                        else:
                            # 抓位相同但原存档无该抓位基线，或模式/事件冲突、或抓位倒退 -> 保守保留旧存档！
                            preserve_disk_only = True
                else:
                    # 磁盘真 ID 场已完成：检查日志是否开启了有效的新无 ID 轮抓（支持已推进到 P1P2 及以后！）
                    first_pack = probe_st.seen_packs.get((1, 1))
                    disk_first_pack = disk_st.seen_packs.get((1, 1))
                    has_distinct_p1p1 = bool(
                        first_pack
                        and (
                            not mode_ok
                            or not ev_ok
                            or not exp_ok
                            or disk_first_pack is None
                            or Counter(disk_first_pack) != Counter(first_pack)
                        )
                    )
                    distinct_active_mode_or_event = bool(
                        probe_st.active and (not mode_ok or not ev_ok or not exp_ok)
                    )
                    is_fresh_idless_draft = bool(
                        probe_st.active and (has_distinct_p1p1 or distinct_active_mode_or_event)
                    )
                    if not is_fresh_idless_draft:
                        preserve_disk_only = True

        if preserve_disk_only:
            self.reset_for_log_rebuild()
            self.load_persisted_if_empty()
            return

        # 合并重放期间临时禁用持久化，避免中间态污染磁盘！
        saved_persist_path = self.persist_path
        self.persist_path = None
        try:
            self.reset_for_log_rebuild()
            if same_draft_as_disk:
                # 恢复旧存档挂起态，并预先将日志中所有早于最新场的历史旧场（如 A）加入退役表！
                self.state = DraftState(
                    active=False,
                    completed=disk_st.completed,
                    draft_session_id=self.state.draft_session_id,
                    draft_id=disk_st.draft_id,
                    event_name=disk_st.event_name,
                    expansion=disk_st.expansion,
                    event_format=disk_st.event_format,
                    draft_mode=disk_st.draft_mode,
                    pack_number=disk_st.pack_number,
                    pick_number=disk_st.pick_number,
                    pack_cards=[],
                    picked_cards=list(disk_st.picked_cards),
                    pick_seq=0,
                    completion_seq=0,
                    restored_from_disk=True,
                    seen_packs={k: list(v) for k, v in disk_st.seen_packs.items()},
                    my_picks_by_slot={k: list(v) for k, v in disk_st.my_picks_by_slot.items()},
                )
                self.retired_draft_ids.update(probe.retired_draft_ids)
                for p in payloads:
                    self.ingest_event(p)
            else:
                for p in payloads:
                    self.ingest_event(p)
                # 仅当新场拥有明确不同的真实 draft_id 时才退役旧真实 draft_id，避免无 ID 碎片误退役真实场次！
                if (
                    has_disk
                    and disk_st.draft_id
                    and self.state.draft_id
                    and disk_st.draft_id != self.state.draft_id
                ):
                    self.retired_draft_ids.add(disk_st.draft_id)
        finally:
            self.persist_path = saved_persist_path

        # 最终状态确立后再安全落盘一次
        self.save_persisted_state()

    def save_persisted_state(self) -> None:
        """将当前轮抓牌池、抓位去重记录与已见卡包持久化到磁盘，供重启/换会话完整续传。"""
        if not self.persist_path or (
            not self.state.picked_cards and not self.state.expansion and not self.state.draft_id
        ):
            return
        try:
            payload = {
                "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "draft_id": self.state.draft_id,
                "event_name": self.state.event_name,
                "expansion": self.state.expansion,
                "event_format": self.state.event_format,
                "draft_mode": self.state.draft_mode,
                "pack_number": self.state.pack_number,
                "pick_number": self.state.pick_number,
                "completed": self.state.completed,
                "picked_cards": self.state.picked_cards,
                "my_picks_by_slot": {
                    f"{p},{n}": ids for (p, n), ids in self.state.my_picks_by_slot.items()
                },
                "seen_packs": {f"{p},{n}": ids for (p, n), ids in self.state.seen_packs.items()},
            }
            with storage_lock(self.persist_path):
                try:
                    disk = json.loads(self.persist_path.read_text(encoding="utf-8"))
                except FileNotFoundError:
                    disk = {}
                if not isinstance(disk, dict):
                    raise ValueError("轮抓存档结构错误")
                revision = int(disk.get("revision", 0))
                if disk and all(disk.get(k) == v for k, v in payload.items() if k != "updated_at"):
                    self._revision = revision
                    self.persist_warning = ""
                    return
                if disk and revision != self._revision and not self._advances_disk(disk):
                    self.persist_warning = (
                        "其他客户端已更新轮抓存档，本次未覆盖。请核对日志后重新同步。"
                    )
                    return
                payload["revision"] = revision + 1
                write_json_atomic(self.persist_path, payload)
                self._revision = revision + 1
                self.persist_warning = ""
        except (OSError, ValueError, TypeError):
            self.persist_warning = "轮抓存档写入失败，已保留原文件。"
            logging.getLogger(__name__).warning("轮抓存档写入失败，保留上次存档", exc_info=True)

    def _advances_disk(self, disk: dict[str, Any]) -> bool:
        """版本冲突时仅允许可核实的同场严格前进，保留磁盘中全部已确认的抓位。"""
        st = self.state
        if disk.get("completed") or not st.draft_id or disk.get("draft_id") != st.draft_id:
            return False
        old_slot = (int(disk.get("pack_number", 0)), int(disk.get("pick_number", 0)))
        slot = (st.pack_number, st.pick_number)
        old = Counter(disk.get("picked_cards", []))
        new = Counter(st.picked_cards)
        if slot < old_slot or not old <= new or not (slot > old_slot or old < new or st.completed):
            return False
        return all(
            Counter(mapping.get(key, [])) == Counter(ids)
            for field_name, mapping in (
                ("seen_packs", st.seen_packs),
                ("my_picks_by_slot", st.my_picks_by_slot),
            )
            for key, ids in self._parse_slot_map(disk.get(field_name)).items()
        )

    @staticmethod
    def _parse_slot_map(raw: Any) -> dict[tuple[int, int], list[int]]:
        """反序列化持久化的 'pack,pick' -> [grpId...] 字典。"""
        res: dict[tuple[int, int], list[int]] = {}
        if not isinstance(raw, dict):
            return res
        for k, v in raw.items():
            if not isinstance(k, str) or "," not in k:
                continue
            parts = k.split(",", 1)
            if parts[0].strip().isdigit() and parts[1].strip().isdigit():
                res[(int(parts[0].strip()), int(parts[1].strip()))] = _parse_int_id_list(v)
        return res

    def load_persisted_if_empty(self) -> bool:
        """若当前日志中尚未出现轮抓记录（例如重启了游戏或换了新会话），尝试从磁盘恢复最近一场轮抓牌池与去重记录。"""
        if (
            self.state.picked_cards
            or self.state.active
            or not self.persist_path
            or not self.persist_path.is_file()
        ):
            return False
        try:
            data = json.loads(self.persist_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or not (data.get("picked_cards") or data.get("draft_id")):
                return False
            self._revision = int(data.get("revision", 0))
            self.state.draft_id = str(data.get("draft_id") or "")
            self.state.event_name = str(data.get("event_name") or "")
            self.state.expansion = str(data.get("expansion") or "")
            self.state.event_format = str(data.get("event_format") or "PremierDraft")
            self.state.draft_mode = str(data.get("draft_mode") or "")
            self.state.pack_number = int(data.get("pack_number") or 0)
            self.state.pick_number = int(data.get("pick_number") or 0)
            self.state.completed = bool(data.get("completed", True))
            self.state.active = False
            self.state.restored_from_disk = True
            self.state.completion_seq = 0
            self.state.picked_cards = [int(x) for x in data.get("picked_cards", [])]
            self.state.my_picks_by_slot = self._parse_slot_map(data.get("my_picks_by_slot"))
            self.state.seen_packs = self._parse_slot_map(data.get("seen_packs"))
            return True
        except Exception:
            return False

    @staticmethod
    def _ambiguous_event(name: str) -> bool:
        """无系列信息或只有通用 Cube 名称时，允许玩家指定具体环境。"""
        if "planar" in name.casefold():
            return False
        return extract_expansion_from_event(name) in ("", "CUBE")

    def prepare_power_cube(self, fmt: str) -> None:
        """给无活动信息的当前或下一场真人轮抽提供一次性提示，明确的活动名优先。"""
        st = self.state
        if st.active and st.draft_mode == "Human" and self._ambiguous_event(st.event_name):
            st.expansion = POWER_CUBE
            st.event_format = fmt
            self.save_persisted_state()
        elif not st.active:
            self._power_cube_hint = fmt

    def _infer_expansion_from_cards(self, grp_ids: list[int]) -> str:
        """当日志事件未显式带 EventName 时，通过卡包卡牌在本地 SQLite 的主系列反推系列代码。"""
        counts: Counter[str] = Counter()
        for gid in grp_ids:
            card = self.card_db.get_card(gid)
            if card and card.expansion:
                counts[card.expansion.upper()] += 1
        if not counts:
            return ""
        code, count = counts.most_common(1)[0]
        # 混合系列卡包或残缺日志不应靠一张牌绑定整场系列。
        return code if count >= 2 and count * 2 > len(grp_ids) else ""

    def _mark_completed(self) -> None:
        if not self.state.completed:
            self.state.active = False
            self.state.completed = True
            self.state.pack_cards = []
            self.state.completion_seq += 1
            self.save_persisted_state()

    def _classify_draft_identity(
        self,
        incoming_draft_id: str,
        *,
        incoming_mode: str = "",
        incoming_event_name: str = "",
        is_pack1_pick1: bool = False,
        is_completion_or_receipt: bool = False,
    ) -> str:
        """统一轮抓事件身份门禁：返回 'IGNORE' | 'NEW_DRAFT' | 'RESUME_DRAFT' | 'SAME_DRAFT'。

        不变量：
        1. 已退役的旧场真实 draft_id 一律 IGNORE；
        2. 已完成的轮抓牌池绝不允许被孤立回执或完成事件修改（一律 IGNORE）；
        3. 同场磁盘恢复 / 日志截断挂起后收到相同身份事件返回 RESUME_DRAFT（保留牌池、绝不退役自身 ID！）；
        4. 无 ID 快抓完成事件若与当前轮抓模式（如 Human）或真实 draft_id / event_name 冲突，一律 IGNORE；
        5. 无 ID 快抓完成后迎来带真实 ID 的新人抓卡包（或无 ID 新 P1P1 卡包），一律 NEW_DRAFT。
        """
        st = self.state
        mode_conflict = bool(incoming_mode and st.draft_mode and incoming_mode != st.draft_mode)
        event_conflict = bool(
            incoming_event_name and st.event_name and incoming_event_name != st.event_name
        )

        # 0. 已退役旧场一刀切拦截
        if incoming_draft_id and incoming_draft_id in self.retired_draft_ids:
            return "IGNORE"

        # 1. 孤立选牌回执 / 快抓完成事件（绝不能触发 NEW_DRAFT，也绝不能修改已完成牌池！）
        if is_completion_or_receipt:
            if st.completed:
                return "IGNORE"
            if incoming_draft_id:
                if st.draft_id and incoming_draft_id != st.draft_id:
                    return "IGNORE"
                if mode_conflict and (st.active or st.restored_from_disk):
                    return "IGNORE"
                if st.restored_from_disk:
                    if st.draft_id and incoming_draft_id == st.draft_id:
                        return "RESUME_DRAFT"
                    return "IGNORE"
                return "SAME_DRAFT"

            # 无官方真实 draft_id 的回执或快抓完成事件
            if mode_conflict and (st.active or st.restored_from_disk):
                return "IGNORE"
            if incoming_mode == "Bot":
                # 无 ID 快抓完成事件绝不能关闭带真实 ID 的活跃轮抓或事件名不同的轮抓！
                if st.draft_id or event_conflict:
                    return "IGNORE"
                if st.restored_from_disk:
                    return "RESUME_DRAFT" if st.draft_mode == "Bot" else "IGNORE"
                return "SAME_DRAFT"
            # 无 ID 的人抓选牌回执：
            # 若处于未完结的挂起态（磁盘恢复/日志截断），允许返回 RESUME_DRAFT 交由下游 seen_packs 严格校验归属！
            if st.restored_from_disk:
                return "RESUME_DRAFT"
            return "SAME_DRAFT"

        # 2. 卡包通知事件（Draft.Notify / BotDraft Pack）
        if incoming_draft_id:
            if st.draft_id:
                if incoming_draft_id == st.draft_id:
                    if st.completed:
                        return "IGNORE"
                    if st.restored_from_disk:
                        return "RESUME_DRAFT"
                    return "SAME_DRAFT"
                # 收到全新且未退役的官方真实 draft_id -> 明确开启新场！
                return "NEW_DRAFT"

            # 当前没有真实 draft_id（初始空闲，或上一场是无 ID 快抓/磁盘恢复）
            if st.completed or st.restored_from_disk or (st.active and mode_conflict):
                return "NEW_DRAFT"
            return "SAME_DRAFT"

        # 3. 无官方真实 draft_id 的卡包通知（典型为无 ID 快抓，或偶发缺 draftId 的重复人抓通知）
        if st.completed:
            return "NEW_DRAFT" if is_pack1_pick1 else "IGNORE"
        if st.restored_from_disk:
            # 恢复的未完成带真实 ID 轮抓：绝不凭无 ID 同模式重复首包就退役真实 ID！
            if st.draft_id:
                if mode_conflict:
                    return "IGNORE"
                return "RESUME_DRAFT"
            if mode_conflict or event_conflict:
                return "NEW_DRAFT" if is_pack1_pick1 else "IGNORE"
            return "RESUME_DRAFT"
        if st.active:
            # 活跃且拥有真实 draft_id 的轮抓：绝不能仅凭无 ID 首包就退役当前场次！
            if st.draft_id:
                if mode_conflict:
                    return "IGNORE"
                return "SAME_DRAFT"
            if mode_conflict:
                return "NEW_DRAFT" if is_pack1_pick1 else "IGNORE"
        return "SAME_DRAFT"

    def _extend_bot_pool(self, picked_cards: list[int] | None) -> bool:
        """仅接受完整包含现有牌池的快抓累计回执，返回是否补充了新牌。"""
        previous = self.state.picked_cards
        if not picked_cards or len(picked_cards) <= len(previous):
            return False
        if not Counter(previous) <= Counter(picked_cards):
            return False
        self.state.picked_cards = list(picked_cards)
        return True

    def _update_pack(
        self,
        pack_num: int,
        pick_num: int,
        pack_cards: list[int],
        draft_mode: str,
        draft_id: str = "",
        event_name: str = "",
        picked_cards_override: list[int] | None = None,
    ) -> None:
        st = self.state
        identity = self._classify_draft_identity(
            draft_id,
            incoming_mode=draft_mode,
            incoming_event_name=event_name,
            is_pack1_pick1=bool(pack_cards and (pack_num, pick_num) == (1, 1)),
            is_completion_or_receipt=False,
        )
        if identity == "IGNORE":
            return
        if identity == "NEW_DRAFT":
            if st.completed:
                event_name = event_name or self._next_event_name
                self._next_event_name = ""
            self.start_new_draft()
            st = self.state
        elif identity == "RESUME_DRAFT":
            slot = (pack_num, pick_num)
            # 若恢复的抓位早已提交或倒退，先忽略旧包，保留挂起态等待真正后续新包！
            if pack_cards and slot in st.my_picks_by_slot:
                return
            if (st.pack_number, st.pick_number) > (0, 0) and slot < (
                st.pack_number,
                st.pick_number,
            ):
                return
            self.resume_existing_draft()
            st = self.state
        else:
            # 同场轮抓单调不变量保护（严格在修改任何状态前执行）：
            if st.completed:
                return
            slot = (pack_num, pick_num)
            if pack_cards and slot in st.my_picks_by_slot:
                return
            if (
                st.active
                and (st.pack_number, st.pick_number) > (0, 0)
                and slot < (st.pack_number, st.pick_number)
            ):
                return
            sig_check = (draft_id or st.draft_id, pack_num, pick_num, tuple(pack_cards))
            if pack_cards and sig_check == self._last_pack_signature and st.active:
                if event_name and extract_expansion_from_event(event_name) == POWER_CUBE:
                    st.event_name = event_name
                    st.expansion = POWER_CUBE
                    st.event_format = infer_format_from_event(event_name)
                    self.save_persisted_state()
                # 同一包的后续通知可能才带累计牌池，只补存档，不重复推送。
                if self._extend_bot_pool(picked_cards_override):
                    self.save_persisted_state()
                return

        if draft_id:
            st.draft_id = draft_id
        if event_name and not (st.expansion == POWER_CUBE and self._ambiguous_event(event_name)):
            st.event_name = event_name
            exp = extract_expansion_from_event(event_name)
            if exp:
                st.expansion = exp
            st.event_format = infer_format_from_event(event_name)
        elif draft_mode == "Bot" and not st.event_name:
            st.event_format = "QuickDraft"
        if self._power_cube_hint and pack_cards:
            if draft_mode == "Human" and self._ambiguous_event(st.event_name):
                st.expansion = POWER_CUBE
                st.event_format = self._power_cube_hint
            self._power_cube_hint = ""
        if not st.expansion and pack_cards:
            st.expansion = self._infer_expansion_from_cards(pack_cards)

        st.draft_mode = draft_mode
        st.restored_from_disk = False
        st.pack_number = pack_num
        st.pick_number = pick_num
        st.pack_cards = list(pack_cards)
        self._extend_bot_pool(picked_cards_override)

        if pack_cards:
            st.active = True
            st.completed = False
            st.seen_packs[(pack_num, pick_num)] = list(pack_cards)
            early = self._early_receipts.pop((st.draft_id, pack_num, pick_num), None)
            if draft_mode == "Human" and early and Counter(early) <= Counter(pack_cards):
                st.my_picks_by_slot[(pack_num, pick_num)] = early
                st.picked_cards.extend(early)
                if pack_num >= 3 and len(early) == len(pack_cards):
                    self._mark_completed()
                    return
            sig = (st.draft_id, pack_num, pick_num, tuple(pack_cards))
            if sig != self._last_pack_signature:
                self._last_pack_signature = sig
                st.pick_seq += 1
                self.save_persisted_state()
        elif pack_num >= 3 and pick_num >= 14:
            self._mark_completed()

    def ingest_event(self, payload: dict[str, Any]) -> bool:
        """消费一条可能包含轮抓数据的日志 JSON，若命中轮抓事件则返回 True。"""
        candidates: list[dict[str, Any]] = [payload]
        for wrap_key in (
            "Payload",
            "payload",
            "request",
            "Request",
            "BotDraft_DraftStatus",
            "BotDraft_DraftPick",
        ):
            if wrap_key in payload:
                inner = _maybe_unwrap_json(payload[wrap_key])
                if isinstance(inner, dict):
                    candidates.append(inner)

        matched = False
        for obj in candidates:
            # 1. 人抓（PremierDraft / TradDraft / PickTwoDraft）：Draft.Notify
            if "PackCards" in obj and ("SelfPack" in obj or "SelfPick" in obj):
                self.total_draft_events += 1
                matched = True
                pack_cards = _parse_int_id_list(obj.get("PackCards"))
                try:
                    pack_num = int(obj.get("SelfPack", 1) or 1)
                    pick_num = int(obj.get("SelfPick", 1) or 1)
                except (ValueError, TypeError, OverflowError):
                    continue
                draft_id = str(obj.get("draftId") or obj.get("DraftId") or "")
                event_name = str(
                    obj.get("EventName")
                    or obj.get("InternalEventName")
                    or obj.get("eventName")
                    or payload.get("InternalEventName")
                    or payload.get("EventName")
                    or ""
                )
                self._update_pack(
                    pack_num=pack_num,
                    pick_num=pick_num,
                    pack_cards=pack_cards,
                    draft_mode="Human",
                    draft_id=draft_id,
                    event_name=event_name,
                )
                continue

            # 2. 人抓抓牌回执：EventPlayerDraftMakePick / V2（统一身份门禁 + 卡包归属校验，杜绝跨场与未来抓位污染！）
            if (
                ("GrpId" in obj or "GrpIds" in obj)
                and "Pack" in obj
                and "Pick" in obj
                and "PackCards" not in obj
            ):
                self.total_draft_events += 1
                matched = True
                receipt_draft_id = str(obj.get("draftId") or obj.get("DraftId") or "")
                id_verdict = self._classify_draft_identity(
                    receipt_draft_id,
                    incoming_mode="Human",
                    is_completion_or_receipt=True,
                )
                if id_verdict == "IGNORE":
                    continue

                try:
                    pack_num = int(obj.get("Pack", 0) or 0)
                    pick_num = int(obj.get("Pick", 0) or 0)
                except (ValueError, TypeError, OverflowError):
                    continue
                picked = _parse_int_id_list(obj.get("GrpIds"))
                if not picked and obj.get("GrpId"):
                    picked = _parse_int_id_list([obj["GrpId"]])
                slot = (pack_num, pick_num)
                if not picked or slot in self.state.my_picks_by_slot:
                    continue

                # 卡包归属校验（Counter 支持同名重复牌）：
                # 若对应抓位卡包尚未出现且回执无官方 draftId（活跃或挂起轮抓中收到无身份未知抓位回执）-> 直接拒绝！
                current_slot = (self.state.pack_number, self.state.pick_number)
                expected_pack = (
                    self.state.pack_cards
                    if (slot == current_slot and self.state.pack_cards)
                    else self.state.seen_packs.get(slot)
                )
                if expected_pack:
                    pack_counter = Counter(expected_pack)
                    pick_counter = Counter(picked)
                    if any(cnt > pack_counter[gid] for gid, cnt in pick_counter.items()):
                        continue
                else:
                    # 带场次标识的提前回执先暂存。收到真实卡包后再核对重复张数。
                    if receipt_draft_id and pack_num > 0 and pick_num > 0:
                        self._early_receipts[(receipt_draft_id, pack_num, pick_num)] = picked
                    continue

                if id_verdict == "RESUME_DRAFT":
                    self.resume_existing_draft()
                    self.state.active = True

                if receipt_draft_id and not self.state.draft_id:
                    self.state.draft_id = receipt_draft_id
                if not self.state.draft_mode:
                    self.state.draft_mode = "Human"

                self.state.my_picks_by_slot[slot] = list(picked)
                self.state.picked_cards.extend(picked)
                self.save_persisted_state()

                # 人抓终结检测：统一使用已校验的 expected_pack（支持磁盘恢复/日志截断后直接收到最后一抓回执正确完结！）
                if (
                    (self.state.active or id_verdict == "RESUME_DRAFT")
                    and slot == current_slot
                    and pack_num >= 3
                    and expected_pack
                    and len(expected_pack) <= len(picked)
                ):
                    self._mark_completed()
                continue

            # 3. 快抓（QuickDraft / BotDraft）：DraftPack + PickedCards + DraftStatus
            if "DraftPack" in obj or ("PickedCards" in obj and "DraftStatus" in obj):
                self.total_draft_events += 1
                matched = True
                status = str(obj.get("DraftStatus") or "")
                event_name = str(
                    obj.get("EventName")
                    or obj.get("InternalEventName")
                    or obj.get("eventName")
                    or payload.get("InternalEventName")
                    or payload.get("EventName")
                    or ""
                )
                # 严格仅使用官方真实 DraftId，绝不拿 EventName 或 "bot-draft" 冒充唯一场次 ID！
                raw_draft_id = str(obj.get("DraftId") or obj.get("draftId") or "")
                pack_cards = _parse_int_id_list(obj.get("DraftPack"))
                picked_cards = _parse_int_id_list(obj.get("PickedCards"))
                try:
                    raw_pack = int(obj.get("PackNumber", 0) or 0)
                    raw_pick = int(obj.get("PickNumber", 0) or 0)
                except (ValueError, TypeError, OverflowError):
                    continue
                pack_num = raw_pack + 1 if raw_pack < 3 else raw_pack
                pick_num = raw_pick + 1

                if status.lower() in ("complete", "completed", "draftcomplete"):
                    id_verdict = self._classify_draft_identity(
                        raw_draft_id,
                        incoming_mode="Bot",
                        incoming_event_name=event_name,
                        is_completion_or_receipt=True,
                    )
                    if id_verdict == "IGNORE":
                        continue
                    if not raw_draft_id and id_verdict == "RESUME_DRAFT":
                        # 缺场次号时，只接受与最后一包及累计牌池完全一致的终局回执。
                        st = self.state
                        last_pack = st.seen_packs.get((st.pack_number, st.pick_number), [])
                        if (
                            st.pack_number < 3
                            or len(last_pack) != 1
                            or not st.picked_cards
                            or Counter(picked_cards)
                            != Counter(st.picked_cards) + Counter(last_pack)
                        ):
                            continue
                    # 完成回执也可能迟到或缺牌，校验重复牌数量后才允许终结。
                    if picked_cards and not Counter(self.state.picked_cards) <= Counter(
                        picked_cards
                    ):
                        continue
                    if id_verdict == "RESUME_DRAFT":
                        self.resume_existing_draft()
                    self._extend_bot_pool(picked_cards)
                    self._mark_completed()
                else:
                    self._update_pack(
                        pack_num=pack_num,
                        pick_num=pick_num,
                        pack_cards=pack_cards,
                        draft_mode="Bot",
                        draft_id=raw_draft_id,
                        event_name=event_name,
                        picked_cards_override=picked_cards,
                    )
                continue

            # 4. 捕获进场事件名（如 EventJoin / Course 中的 PremierDraft_TRK_...；不覆盖正在进行中的另一场轮抓事件名）
            ev_name = obj.get("InternalEventName") or obj.get("EventName") or obj.get("eventName")
            if isinstance(ev_name, str) and extract_expansion_from_event(ev_name):
                if self.state.completed:
                    # 下一场活动通知不能改写上一场组牌视图。
                    self._next_event_name = ev_name
                    continue
                if (
                    self.state.active
                    and self.state.expansion == POWER_CUBE
                    and self._ambiguous_event(ev_name)
                ):
                    continue
                if not self.state.active or not self.state.event_name:
                    self.state.event_name = ev_name
                    self.state.expansion = extract_expansion_from_event(ev_name)
                    self.state.event_format = infer_format_from_event(ev_name)

        return matched


class DraftFormatter:
    """将实时轮抓卡包、轮回失踪牌与已抓牌池格式化为极致省 Token 的选牌与组牌视图。"""

    def __init__(self, card_db: CardDatabase, seventeen_lands: SeventeenLandsClient) -> None:
        self.card_db = card_db
        self.seventeen_lands = seventeen_lands
        self._bg_fetch_inflight: set[tuple[str, str]] = set()
        self._next_fetch: dict[tuple[str, str], float] = {}

    def _trigger_bg_17lands_fetch(self, exp: str, fmt: str) -> None:
        """冷缓存时在后台静默拉取 17Lands 数据，绝不在选牌倒计时中同步阻塞！"""
        key = (exp.upper(), fmt)
        if key in self._bg_fetch_inflight or time.monotonic() < self._next_fetch.get(key, 0):
            return
        self._bg_fetch_inflight.add(key)

        def _job() -> None:
            try:
                self.seventeen_lands.get_set_data(exp, fmt)
            except Exception:
                pass
            finally:
                self._next_fetch[key] = time.monotonic() + 300
                self._bg_fetch_inflight.discard(key)

        threading.Thread(target=_job, daemon=True).start()

    def _card_color_code(self, card: CardInfo | None, rating: CardRating | None) -> str:
        """获取单卡紧凑颜色代码（W/U/B/R/G/多色如UG/C/L）。"""
        if card and card.is_land:
            return "L"
        if rating and rating.color:
            return rating.color
        if not card:
            return "C"
        cmap = {"White": "W", "Blue": "U", "Black": "B", "Red": "R", "Green": "G"}
        letters = "".join(cmap[c] for c in card.colors if c in cmap)
        return letters or "C"

    def _summarize_pool(
        self, picked_cards: list[int], set_data: SetLimitedData | None
    ) -> tuple[list[str], set[str]]:
        """汇总已抓牌池的颜色分布、生物/非生物结构、法术力曲线，并返回当前主色集合。"""
        if not picked_cards:
            return ["- **已抓牌池**: 空（第 1 抓，保持开放！）"], set()

        color_counts: Counter[str] = Counter()
        curve: Counter[int] = Counter()
        creatures = 0
        noncreatures = 0
        lands = 0
        by_color_names: dict[str, list[str]] = {}

        for gid in picked_cards:
            card = self.card_db.get_card(gid)
            if not card:
                continue
            rating = set_data.ratings_by_id.get(gid) if set_data else None
            col_key = self._card_color_code(card, rating)
            if col_key == "L":
                lands += 1
            else:
                if "Creature" in card.types:
                    creatures += 1
                else:
                    noncreatures += 1
                cmc = min(6, estimate_mana_value(card.mana_cost))
                curve[cmc] += 1
                for ch in col_key:
                    if ch in "WUBRG":
                        color_counts[ch] += 1
            by_color_names.setdefault(col_key, []).append(
                f"{card.display_name}({card.mana_cost or '0'})"
            )

        top_colors = {c for c, cnt in color_counts.items() if cnt >= 2}
        color_summary = ", ".join(f"{c}:{n}" for c, n in color_counts.most_common()) or "无色"
        curve_summary = " ".join(
            f"{k}{'+' if k == 6 else ''}费:{curve.get(k, 0)}"
            for k in range(0 if curve[0] else 1, 7)
        )

        lines = [
            f"### 已抓牌池汇总 (共 {len(picked_cards)} 张 | 生物 {creatures} / 咒语 {noncreatures} / 地 {lands})",
            f"- **颜色分布**: {color_summary} | **已抓颜色（至少两张，不代表锁色）**: {''.join(sorted(top_colors)) or '未定(保持开放)'}",
            f"- **法术力曲线**: {curve_summary}",
        ]
        for col_key in sorted(by_color_names.keys()):
            names_cnt = Counter(by_color_names[col_key])
            compact_list = ", ".join(f"{n}×{c}" if c > 1 else n for n, c in names_cnt.most_common())
            lines.append(f"  - [{col_key}] {compact_list}")
        return lines, top_colors

    def _compute_wheel_report(
        self, state: DraftState, set_data: SetLimitedData | None
    ) -> list[str]:
        """仅在真人单选的卡包差分符合八人轮回时估计消失的牌。"""
        if (
            state.draft_mode != "Human"
            or state.event_format not in ("PremierDraft", "TradDraft")
            or state.pick_number < 9
        ):
            return []
        orig_slot = (state.pack_number, state.pick_number - 8)
        orig_pack = state.seen_packs.get(orig_slot)
        if not orig_pack:
            return []

        orig_counter = Counter(orig_pack)
        my_prev_picks = state.my_picks_by_slot.get(orig_slot, [])
        cur_counter = Counter(state.pack_cards)

        # 缺少自己的选牌回执，或卡包差分不符合八人单选时，不能判断其他玩家拿走了什么。
        remaining = Counter(my_prev_picks) + cur_counter
        if (
            len(my_prev_picks) != 1
            or not remaining <= orig_counter
            or len(orig_pack) - len(state.pack_cards) != 8
        ):
            return []
        taken_counter = orig_counter - remaining
        taken_ids = list(taken_counter.elements())
        if not taken_ids:
            return []

        taken_color_cnt: Counter[str] = Counter()
        taken_notable: list[tuple[float, str]] = []
        for gid in taken_ids:
            card = self.card_db.get_card(gid)
            rating = set_data.ratings_by_id.get(gid) if set_data else None
            col = self._card_color_code(card, rating)
            for ch in col:
                if ch in "WUBRG":
                    taken_color_cnt[ch] += 1
            gih = rating.gih_wr if (rating and rating.gih_wr is not None) else 0.0
            cname = card.display_name if card else (rating.name if rating else f"#{gid}")
            wr_s = f"{gih:.1%}" if gih > 0 else ""
            taken_notable.append(
                (
                    set_data.ranking_score(rating) if set_data else 0,
                    f"[{col}]{cname}" + (f"({wr_s})" if wr_s else ""),
                )
            )

        taken_notable.sort(key=lambda x: -x[0])
        color_heat = ", ".join(f"{c}被抢×{n}" for c, n in taken_color_cnt.most_common())
        top_taken_str = "、".join(x[1] for x in taken_notable[:5])
        return [
            f"- 🕵️ **8人桌轮回追踪 (推测，对比 P{orig_slot[0]}P{orig_slot[1]})**: 桌友抢走 {len(taken_ids)} 张（{color_heat or '无色'}）| 被抓核心: {top_taken_str}"
        ]

    def _format_color_pair_hint(
        self, set_data: SetLimitedData | None, main_colors: set[str]
    ) -> str:
        """生成 1 行极简 17Lands 色组胜率参考（自适应双色环境与三色环境）。"""
        if not set_data or (not set_data.color_pairs and not set_data.color_trios):
            return ""

        # 若为三色主导环境（纯三色+混色合计占比高），同时拼接相关三色胜率！
        tri_share = sum(
            set_data.deck_color_buckets.get(k, (0.0, 0.0, 0))[0]
            for k in ("Three-color", "Three-color + Splash", "Four-color", "Five-color")
        )
        is_tri_format = bool(set_data.color_trios) and (
            tri_share >= 0.12 or not set_data.color_pairs or len(main_colors) >= 3
        )

        parts: list[str] = []
        if is_tri_format:
            trios = [
                f"**{p}** {wr:.1%}"
                for p, wr, g in set_data.color_trios
                if g >= 500 and (not main_colors or set(p) & main_colors)
            ][:5]
            if trios:
                parts.append("三色: " + " | ".join(trios))
        pairs = [
            f"**{p}** {wr:.1%}"
            for p, wr, _ in set_data.color_pairs
            if not main_colors or set(p) & main_colors
        ][:5]
        if pairs:
            parts.append(("双色: " if is_tri_format else "") + " | ".join(pairs))

        if not parts:
            return ""
        prefix = "17Lands 主色相关色组" if main_colors else "17Lands Top 色组"
        return f"- 📊 **{prefix}**: " + "  ||  ".join(parts)

    def format_draft_pick(
        self,
        state: DraftState,
        primer_loaded: bool = False,
        loaded_oracle_grps: set[int] | None = None,
    ) -> str:
        """生成当前轮抓抓牌决策快照（按 grpId 精确去重，仅跳过真正发过完整规则的单卡）。"""
        if not state.has_pending_pick():
            if state.completed:
                return self.format_deck_build_view(state)
            if state.active and (state.pack_number, state.pick_number) in state.my_picks_by_slot:
                return (
                    f"## 🃏 轮抓状态 | {state.expansion or '?'} | **Pack {state.pack_number} Pick {state.pick_number}** 已提交选牌\n"
                    f"- 正在等待下一包传入（当前已抓 {len(state.picked_cards)} 张）。"
                )
            return "当前未检测到进行中的轮抓选牌。"

        set_data: SetLimitedData | None = None
        if state.expansion:
            # 100% 零阻塞：仅读本地缓存；冷缓存时立即后台异步拉取供下一抓使用，本抓直接用本地 SQLite 秒出！
            set_data = self.seventeen_lands.get_cached_set_data(
                state.expansion, state.event_format, allow_stale=True
            )
            if set_data is None or set_data.stale or set_data.event_format != state.event_format:
                self._trigger_bg_17lands_fetch(state.expansion, state.event_format)

        is_fast_late_pick = (
            (state.pick_number >= 8 or len(state.pack_cards) <= 7)
            and state.draft_mode != "Bot"
            and state.event_format != "QuickDraft"
        )
        pool_lines, main_colors = self._summarize_pool(state.picked_cards, set_data)

        enriched: list[tuple[float, int, CardInfo | None, CardRating | None]] = []
        for gid in state.pack_cards:
            card = self.card_db.get_card(gid)
            rating = set_data.ratings_by_id.get(gid) if set_data else None
            gih = set_data.ranking_score(rating, missing=-1.0) if set_data else -1.0
            enriched.append((gih, gid, card, rating))
        enriched.sort(key=lambda x: -x[0])

        is_bot = state.draft_mode == "Bot" or state.event_format == "QuickDraft"
        is_double = state.event_format == "PickTwoDraft"
        if is_bot:
            speed_banner = "机器人轮抓，结合曲线和协同选牌，不推断真人邻座偏好。"
        elif is_fast_late_pick:
            speed_banner = "⚡ **极速后期抓位模式**：时间紧时只报选择。"
        else:
            speed_banner = "结合本包质量、协同、曲线和可用色源简述选择。"
        if is_double:
            speed_banner += "双选模式，按本次可选张数推荐组合。"
        speed_banner += (
            "用完整中文牌名，缺译名时用完整英文名。不输出内部编号，预计不进主牌的标【放备牌】。"
        )

        lines: list[str] = [
            f"## 🃏 MTGA 轮抓选牌 | {state.expansion or '?'} ({state.event_format}) | **Pack {state.pack_number} Pick {state.pick_number}** (DraftToken: R{state.draft_session_id}-P{state.pack_number}-N{state.pick_number}-S{state.pick_seq}, 剩 {len(state.pack_cards)} 张)",
            f"- {speed_banner}",
        ]

        lines.append(
            "- 数据来源："
            + (set_data.describe_source(state.event_format) if set_data else "本地卡库，暂无统计")
        )
        if set_data and set_data.event_format != state.event_format:
            lines.append(
                f"- 统计来自 {set_data.event_format}，与本场 {state.event_format} 不同，仅作参考。"
            )
        pair_hint = self._format_color_pair_hint(set_data, main_colors)
        if pair_hint:
            lines.append(pair_hint)

        # 8 人桌轮回失踪牌追踪（Pick 9~15 自动触发！）
        lines.extend(self._compute_wheel_report(state, set_data))

        if state.expansion == POWER_CUBE:
            lines.append("- " + CUBE_GUIDE)
        elif not primer_loaded and state.expansion and not is_fast_late_pick:
            lines.append(
                f"> 💡 尚未加载 `{state.expansion}` 完整分片，优先处理本包。空闲时核对已读分片并按需调用 `prepare_draft_set('{state.expansion}', event_format='{state.event_format}')`。"
            )

        # 传牌开放信号检测（Pick >= 4）
        open_signals: list[str] = []
        if (
            not is_bot
            and not is_double
            and set_data
            and not set_data.stale
            and set_data.event_format == state.event_format
            and state.pick_number >= 4
        ):
            for _gih, _gid, card, rating in enriched:
                if (
                    rating
                    and rating.alsa is not None
                    and rating.gih_wr is not None
                    and rating.games >= 300
                    and (state.pick_number - rating.alsa) >= 1.8
                ):
                    cname = card.display_name if card else rating.name
                    open_signals.append(
                        f"**[{rating.color or 'C'}] {cname}** (GIH {rating.gih_wr:.1%}, ALSA {rating.alsa:.1f} 传至 P{state.pick_number}!)"
                    )
        if open_signals:
            lines.append(
                "- 🔥 **晚于平均抓位（结合连续传牌判断）**: " + " ; ".join(open_signals[:3])
            )

        lines.append("")
        order = (
            "按样本修正排序，显示原始 GIH，非推荐顺序"
            if any(row[0] >= 0 for row in enriched)
            else "缺少 GIH，按原顺序"
        )
        lines.append(f"### 当前包内待选卡牌 ({order}，共 {len(enriched)} 张)")
        for idx, (_gih, gid, card, rating) in enumerate(enriched, start=1):
            name = card.display_name if card else (rating.name if rating else f"Card#{gid}")
            cost = card.mana_cost if card else ""
            pt = (
                f" [{card.power}/{card.toughness}]"
                if (card and (card.power or card.toughness))
                else ""
            )
            rar = rating.rarity[:1].upper() if rating and rating.rarity else "?"
            col = self._card_color_code(card, rating)

            fit_tag = ""
            if main_colors and col not in ("C", "L"):
                col_set = set(col)
                if col_set.issubset(main_colors):
                    fit_tag = " 已有同色"
                elif col_set & main_colors:
                    fit_tag = " 部分同色"
                else:
                    fit_tag = " 需评估色源"

            stat_bits: list[str] = []
            if rating:
                if rating.gih_wr is not None:
                    stat_bits.append(f"GIH:{rating.gih_wr:.1%}({rating.games}局)")
                if rating.iwd is not None:
                    sign = "+" if rating.iwd >= 0 else ""
                    stat_bits.append(f"IWD:{sign}{rating.iwd * 100:.1f}pp")
                if rating.alsa is not None:
                    stat_bits.append(f"ALSA:{rating.alsa:.1f}")
            stat_s = f" | {' '.join(stat_bits)}" if stat_bits else ""
            lines.append(f"  - **[D{idx}]** [{rar}|{col}{fit_tag}] **{name}** {cost}{pt}{stat_s}")

            # 精确单卡规则去重：若传入了 loaded_oracle_grps，仅跳过该集合里真正发过的单卡！
            card_already_known = (
                (gid in loaded_oracle_grps) if loaded_oracle_grps is not None else primer_loaded
            )
            if (
                not card_already_known
                and card
                and card.oracle_text_en
                and (state.expansion == POWER_CUBE or not is_fast_late_pick or idx <= 4)
            ):
                short_txt = " | ".join(a.replace("\n", " ") for a in card.abilities_en if a)
                lines.append(f"      规则: {short_txt}")

        lines.append("")
        lines.extend(pool_lines)
        return "\n".join(lines)

    def format_deck_build_view(self, state: DraftState) -> str:
        """轮抓完结后自动生成 40 张限制赛组牌决策视图（全牌池按颜色/曲线/GIH 排序）。"""
        if not state.picked_cards:
            return "当前没有可组牌的轮抓牌池记录。"

        set_data: SetLimitedData | None = None
        if state.expansion:
            # 完赛视图也走实时等待通道，不能在这里阻塞等待网络。
            set_data = self.seventeen_lands.get_cached_set_data(state.expansion, state.event_format)

        grouped: dict[str, list[tuple[int, float, CardInfo | None, CardRating | None, int]]] = (
            defaultdict(list)
        )
        color_counts: Counter[str] = Counter()
        for gid in state.picked_cards:
            card = self.card_db.get_card(gid)
            rating = set_data.ratings_by_id.get(gid) if set_data else None
            col = self._card_color_code(card, rating)
            cmc = estimate_mana_value(card.mana_cost) if card else 0
            grouped[col].append(
                (cmc, -set_data.ranking_score(rating) if set_data else 0, card, rating, gid)
            )
            if col != "L":
                for ch in col:
                    if ch in "WUBRG":
                        color_counts[ch] += 1

        top_colors = {c for c, count in color_counts.items() if count >= 2}
        lines: list[str] = [
            f"# 🏁 轮抓牌池 | 系列: {state.expansion or '?'} | 赛制: {state.event_format} | 已记录: {len(state.picked_cards)} 张",
            "轮抓选牌全部完成，进入构筑阶段。"
            if state.completed
            else "尚未确认轮抓完结，只评估现有牌池和缺口。",
            "- 以活动规则为准，常规限制赛目标 40 张。按赢法、曲线、调色与各色需求决定地牌数量，不固定生物或咒语比例。",
            "- 完赛后列出主牌、各色基本地、非基本地和备牌取舍，核对牌池与张数。缺少信息时说明限制。",
            "- 若已开启悬浮窗，用 badge='DRAFT' 推送构筑摘要，不使用过期选牌令牌。",
        ]
        lines.append(
            "- 数据来源："
            + (set_data.describe_source(state.event_format) if set_data else "本地卡库，暂无统计")
        )
        if set_data and set_data.event_format != state.event_format:
            lines.append(
                f"- 统计来自 {set_data.event_format}，与本场 {state.event_format} 不同，仅作参考。"
            )
        if state.expansion == POWER_CUBE:
            lines.append("- " + CUBE_GUIDE)
            lines.append(
                "- 按实际可用色源核对 40 张牌。区分持续加速和一次性爆发，后者不能直接替代地牌；列出组合所需组件和缺失时的备选赢法。"
            )
        pair_hint = self._format_color_pair_hint(set_data, top_colors)
        if pair_hint:
            lines.append(pair_hint)
        lines.append("")

        for col in sorted(grouped.keys()):
            items = grouped[col]
            # 按同名/同 grpId 合并多张重复牌，省空间且更适合组牌视角
            merged: dict[int, tuple[int, float, CardInfo | None, CardRating | None, int]] = {}
            counts_by_gid: Counter[int] = Counter()
            for cmc, neg_gih, card, rating, gid in items:
                counts_by_gid[gid] += 1
                if gid not in merged:
                    merged[gid] = (cmc, neg_gih, card, rating, gid)
            sorted_unique = sorted(merged.values(), key=lambda x: (x[0], x[1]))
            lines.append(f"### [{col}] ({len(items)} 张 / {len(sorted_unique)} 种)")
            for cmc, neg_gih, card, rating, gid in sorted_unique:
                cnt = counts_by_gid[gid]
                cnt_prefix = f"{cnt}× " if cnt > 1 else ""
                name = card.display_name if card else (rating.name if rating else f"Card#{gid}")
                cost = card.mana_cost if card else ""
                is_cre = (
                    "生物"
                    if (card and "Creature" in card.types)
                    else ("地" if (card and card.is_land) else "咒语")
                )
                pt = (
                    f" {card.power}/{card.toughness}"
                    if (card and (card.power or card.toughness))
                    else ""
                )
                gih_s = (
                    f" | GIH:{rating.gih_wr:.1%}({rating.games}局)"
                    if rating and rating.gih_wr is not None
                    else ""
                )
                oracle_s = ""
                if card and card.abilities_en:
                    raw_o = " | ".join(
                        a.replace("\n", " ").strip() for a in card.abilities_en if a and a.strip()
                    )
                    if raw_o:
                        oracle_s = f" — {raw_o}"
                lines.append(
                    f"  - `{cmc}费` [{is_cre}] **{cnt_prefix}{name}** {cost}{pt}{gih_s}{oracle_s}"
                )

        return "\n".join(lines)
