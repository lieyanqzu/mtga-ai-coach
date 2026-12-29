"""万智牌白龙助手 MCP 服务：教练工作流、牌文、规则词典、去噪与预思考。"""

from __future__ import annotations

import re
import sqlite3
import threading
import time
from pathlib import Path

from mcp.server.mcpserver import MCPServer

from mtga_coach import APP_NAME, __version__, bo3
from mtga_coach.card_db import CardDatabase
from mtga_coach.config import MtgaPaths, discover_mtga_paths
from mtga_coach.decision_filter import DecisionClassifier, PrethinkDetector
from mtga_coach.draft_store import LAST_DRAFT_FILE, DraftFormatter, DraftStateStore
from mtga_coach.engine.combat import parse_combat_constraints
from mtga_coach.formatter import SnapshotDeltaTracker, StateFormatter
from mtga_coach.instructions import COACH_INSTRUCTIONS, DRAFT_GUIDANCE, MATCH_GUIDANCE
from mtga_coach.live_combat import analyze_declare_attackers, analyze_declare_blockers
from mtga_coach.log_parser import IncrementalLogTailer, iter_log_events
from mtga_coach.overlay import OverlayClient, resolve_badge_style
from mtga_coach.playbook import BoardPlan, Matchup, PlaybookStore, Quantity
from mtga_coach.seventeen_lands import (
    CUBE_GUIDE,
    POWER_CUBE,
    SeventeenLandsClient,
    build_set_primer,
    format_combat_tricks_table,
    get_primer_included_grp_ids,
    normalize_expansion,
)
from mtga_coach.state_store import MatchStateStore

# 区分赛制、主牌、指挥官和备牌，防止沿用另一副套牌的简报。
DeckFingerprint = tuple[
    str, tuple[tuple[int, int], ...], tuple[int, ...], tuple[tuple[int, int], ...]
]


class CoachRuntime:
    """封装日志监听、状态机、决策去噪、预思考检测与知识去重的运行时控制器。"""

    def __init__(
        self,
        paths: MtgaPaths | None = None,
        draft_persist_path: Path | None = LAST_DRAFT_FILE,
    ) -> None:
        self._lock = threading.RLock()
        self.paths: MtgaPaths = paths if paths is not None else discover_mtga_paths()
        self.card_db = CardDatabase(
            official_db_path=self.paths.official_card_db,
            extras_db_path=self.paths.extras_card_db,
            client_loc_db_path=self.paths.client_loc_db,
        )
        self.store = MatchStateStore(self.card_db)
        self.playbook_store = PlaybookStore()
        self.seventeen_lands = SeventeenLandsClient(self.card_db)
        # 全局单调轮抓会话号分配器：确保实时新场、离线回放、切回实时与状态重建永不复用旧 DraftToken 会话号！
        self._draft_session_seq: int = 0
        # 实时监听使用独立持久化实例；离线回放时切换到无盘实例，彻底隔离不污染实时存档！
        self._live_draft_store = DraftStateStore(
            self.card_db,
            persist_path=draft_persist_path,
            session_allocator=self._next_draft_session_id,
        )
        self.draft_store = self._live_draft_store
        self.draft_formatter = DraftFormatter(self.card_db, self.seventeen_lands)
        self.formatter = StateFormatter(
            self.card_db,
            playbook_store=self.playbook_store,
            seventeen_lands=self.seventeen_lands,
        )
        self.classifier = DecisionClassifier(self.card_db)
        self.prethink = PrethinkDetector()
        self.delta_tracker = SnapshotDeltaTracker(max_consecutive_deltas=3)
        self.overlay = OverlayClient()
        self.tailer: IncrementalLogTailer | None = (
            IncrementalLogTailer(self.paths.active_log_path) if self.paths.active_log_path else None
        )
        self.replay_mode: bool = False
        self.replay_log_path: Path | None = None
        self.filtered_noise_count: int = 0
        # 跨局记忆：避免重复下发相同套牌简报，并确保每局终局 0ms 必播报一次且仅一次
        self.last_sent_deck_fingerprint: DeckFingerprint | None = None
        self._deck_oracles: tuple[list[int], list[str]] = ([], [])
        self.last_reported_completed_match_id: str = ""
        self.session_completed_matches: int = 0
        self.loaded_primer_expansions: set[tuple[str, str]] = set()
        self.primer_sections: dict[tuple[str, str], set[str]] = {}
        # 按单卡 grpId 精确追踪已向 AI 展示过完整规则的轮抓单卡（避免只调 overview 误标全系列已加载！）
        self.loaded_draft_oracle_grps: set[int] = set()
        # 使用 (draft_id, seq) 组合键，彻底修复同一会话连续打第二场轮抓时 pick_seq 重置为 1 无法唤醒的 Bug！
        self.last_delivered_draft_pick: tuple[str, int] = ("", 0)
        self.last_reported_draft_completion: tuple[str, int] = ("", 0)
        # 记录真正已交付给 AI 看过的 (match_key, decision_seq)，彻底杜绝两次 wait 间隙到达的 Mulligan/决策被吞！
        self.last_delivered_decision: tuple[str, int] = ("", 0)
        self._overlay_thinking_active: bool = False

        # 启动与切回实时共用同一套两阶段安全恢复流程：先无盘探测日志最新场与历史退役场，再与磁盘存档安全合并！
        self._bootstrap_live_state()

    def _next_draft_session_id(self) -> int:
        """全局单调分配轮抓会话编号（跨实时/回放/重建永不复用，杜绝旧 DraftToken 跨模式通过校验）。"""
        with self._lock:
            self._draft_session_seq += 1
            return self._draft_session_seq

    def _bootstrap_live_state(self) -> int:
        """统一执行实时日志初始同步与轮抓存档安全合并（供 __init__ 与 switch_to_live 共用）。"""
        count = 0
        if self.tailer is not None:
            _was_reset, events = self.tailer.poll()
            count = len(events)
            for ev in events:
                self.store.ingest_event(ev.payload)
            self.draft_store.bootstrap_from_log_events([ev.payload for ev in events])
            # 启动前已经打完的历史终局与历史抓包标记为已播报，避免误报旧事件
            if self.store.current_match.room_state == "Completed":
                mk = self._match_key()
                self.last_reported_completed_match_id = mk
                self.last_delivered_decision = (mk, self.store.current_match.decision_seq)
            ds = self.draft_store.state
            if not ds.active and ds.pick_seq > 0:
                self.last_delivered_draft_pick = (self._draft_key(), ds.pick_seq)
            if ds.completed and ds.completion_seq > 0:
                self.last_reported_draft_completion = (self._draft_key(), ds.completion_seq)
        else:
            self.draft_store.load_persisted_if_empty()
        return count

    def _draft_key(self) -> str:
        """返回当前轮抓的稳定唯一键（包含本地会话号 R#，完美支持连续多场无 DraftId 快抓）。"""
        ds = self.draft_store.state
        return f"R{ds.draft_session_id}:{ds.draft_id or ds.event_name or ds.expansion}"

    def _is_new_draft_pick(self) -> bool:
        """统一基于 DraftState.has_pending_pick() 判断是否出现了尚未交付的新卡包。"""
        ds = self.draft_store.state
        if not ds.has_pending_pick():
            return False
        cur_key = self._draft_key()
        last_key, last_seq = self.last_delivered_draft_pick
        if cur_key != last_key:
            return True
        return ds.pick_seq > last_seq

    def _is_new_draft_completion(self) -> bool:
        """判断当前轮抓是否刚刚完结且尚未触发 40 张组牌视图（显式排除磁盘恢复的历史牌池）。"""
        ds = self.draft_store.state
        if not (
            ds.completed and ds.picked_cards and ds.completion_seq > 0 and not ds.restored_from_disk
        ):
            return False
        cur_key = self._draft_key()
        last_key, last_seq = self.last_reported_draft_completion
        if cur_key != last_key:
            return True
        return ds.completion_seq > last_seq

    def _match_key(self) -> str:
        """返回当前对局的稳定唯一键。"""
        return self.store.current_match.session_key

    def _current_deck_fingerprint(self) -> DeckFingerprint | None:
        """生成当前初始套牌的确定性指纹（用于跨局相同套牌去重）。"""
        deck = self.store.current_match.initial_deck
        if not deck:
            return None
        match = self.store.current_match
        return (
            match.event_id,
            tuple(sorted(deck.items())),
            tuple(sorted(match.commanders)),
            tuple(sorted(match.sideboard.items())),
        )

    def sync_live(self) -> int:
        """在实时模式下增量拉取最新日志并推进状态机，返回本次消费事件数。"""
        with self._lock:
            if self.replay_mode or self.tailer is None:
                return 0
            was_reset, events = self.tailer.poll()
            if was_reset:
                self.store.reset()
                # 日志截断/轮转时切入挂起态而非退役当前轮抓，使同场轮抓后续 P1P2 能无缝保留已抓牌池继续！
                self.draft_store.suspend_for_log_truncation()
                self.classifier.reset()
                self.prethink.reset()
                self.delta_tracker.reset()
                self.filtered_noise_count = 0
                self.last_delivered_decision = ("", 0)
                self.last_reported_completed_match_id = ""
                self.last_delivered_draft_pick = ("", 0)
                self.last_reported_draft_completion = ("", 0)
            previous = self.store.current_match
            count = len(previous.swaps)
            for ev in events:
                self.store.ingest_event(ev.payload)
                self.draft_store.ingest_event(ev.payload)
            m = self.store.current_match
            if (
                m is previous
                and len(m.swaps) > count
                and m.room_state == "Playing"
                and self.overlay.is_running()
            ):
                swap = m.swaps[max(m.swaps)]
                self.overlay.push_message(
                    action=bo3.swap_text(swap, self.card_db),
                    reason=f"主牌 {m.initial_deck.total()} · 备牌 {m.sideboard.total()}"
                    if swap.verified
                    else "请核对实际提交",
                    badge="SIDEBOARD",
                    meta=m.series_label,
                )
                self._overlay_thinking_active = False
            return len(events)

    def build_deck_brief(self) -> str:
        """生成己方完整套牌 Oracle 简报，并登记全部己方单卡、关键字与套牌指纹。"""
        m = self.store.current_match
        self.prethink.sync_match_context(m)
        brief, included_grps, explained_kws = self.formatter.format_deck_brief(
            m, seen_keywords=self.prethink.seen_keywords
        )
        if included_grps:
            self.prethink.mark_oracles_shown(included_grps)
            self.prethink.mark_keywords_shown(explained_kws)
            self.prethink.deck_brief_shown = True
            self.last_sent_deck_fingerprint = self._current_deck_fingerprint()
            self._deck_oracles = (included_grps, explained_kws)
        return brief

    def build_snapshot_with_oracles(
        self,
        verbosity: str = "compact",
        include_new_oracles: bool = True,
        auto_attach_deck_brief: bool = True,
        allow_delta: bool = False,
    ) -> str:
        """生成盘面快照；首局或换新套牌时附全套牌简报，连续同回合推进支持安全增量 Delta 省 Token。"""
        m = self.store.current_match
        self.prethink.sync_match_context(m)

        if m.sideboard_request is not None or m.game_number < max(m.swaps, default=1):
            return bo3.brief(m, self.card_db, self.playbook_store)
        prefix = ""
        if m.best_of_three:
            prefix = m.series_label + "\n"
            if m.game_number > 1 and not self.prethink.deck_brief_shown:
                prefix += bo3.intel(m, self.card_db) + "\n"
                if m.game_number in m.swaps:
                    prefix += bo3.swap_text(m.swaps[m.game_number], self.card_db) + "\n"
        deck_prefix = ""
        if (
            auto_attach_deck_brief
            and include_new_oracles
            and not self.prethink.deck_brief_shown
            and bool(m.initial_deck)
        ):
            cur_fp = self._current_deck_fingerprint()
            if cur_fp is not None and cur_fp == self.last_sent_deck_fingerprint:
                # 仅复用规则展示记录，战术笔记可能在两局之间被更新。
                included_grps, explained_kws = self._deck_oracles
                self.prethink.mark_oracles_shown(included_grps)
                self.prethink.mark_keywords_shown(explained_kws)
                self.prethink.deck_brief_shown = True
                strategy = self.formatter.format_playbook(m, compact=True)
                deck_prefix = (
                    "\n".join(
                        [
                            f"_（沿用上一局相同 {sum(m.initial_deck.values())} 张套牌，省略重复牌文；完整简报可调 get_my_deck_brief）_",
                            *strategy,
                        ]
                    )
                    + "\n\n"
                )
            else:
                deck_prefix = self.build_deck_brief() + "\n\n---\n\n"

        unseen = self.prethink.get_unseen_nonland_grps(m) if include_new_oracles else []
        explained_kws: list[str] = []

        # 同回合连续推进且无 deck_prefix、非 full 模式时，尝试输出极简安全 Delta 快照
        if allow_delta and verbosity == "compact" and not deck_prefix:
            delta_txt = self.delta_tracker.try_build_delta(
                m,
                self.formatter,
                inline_oracle_grp_ids=unseen,
                seen_keywords=self.prethink.seen_keywords,
                out_explained_keywords=explained_kws,
            )
            if delta_txt is not None:
                if unseen:
                    self.prethink.mark_oracles_shown(unseen)
                if explained_kws:
                    self.prethink.mark_keywords_shown(explained_kws)
                return prefix + delta_txt

        text = self.formatter.format_snapshot(
            m,
            verbosity=verbosity,
            inline_oracle_grp_ids=unseen,
            seen_keywords=self.prethink.seen_keywords,
            hint_fetch_deck_brief=False,
            out_explained_keywords=explained_kws,
        )
        self.delta_tracker.record_full_snapshot(m, self.formatter)
        if unseen:
            self.prethink.mark_oracles_shown(unseen)
        if explained_kws:
            self.prethink.mark_keywords_shown(explained_kws)
        return prefix + deck_prefix + text

    def build_prethink_brief(self, reason: str = "主动预思考下回合路线") -> str:
        """生成对手回合预思考简报，并自动附带未展示过的新威胁规则与新关键字注解。"""
        m = self.store.current_match
        self.prethink.sync_match_context(m)
        unseen = self.prethink.get_unseen_nonland_grps(m)
        explained_kws: list[str] = []
        text = self.formatter.format_prethink_brief(
            m,
            reason=reason,
            inline_oracle_grp_ids=unseen,
            seen_keywords=self.prethink.seen_keywords,
            out_explained_keywords=explained_kws,
        )
        if unseen:
            self.prethink.mark_oracles_shown(unseen)
        if explained_kws:
            self.prethink.mark_keywords_shown(explained_kws)
        return text

    def format_overlay_meta(self) -> str:
        """生成悬浮窗顶部状态条用的极简实时元信息（优先展示活跃轮抓进度，否则展示对局状态）。"""
        ds = self.draft_store.state
        if ds.active and ds.pack_cards:
            return (
                f"轮抓 {ds.expansion or '?'} | P{ds.pack_number}P{ds.pick_number} "
                f"| 包内 {len(ds.pack_cards)} 张 | 已抓 {len(ds.picked_cards)} 张"
            )
        m = self.store.current_match
        if not m.gre_message_count and not m.match_id:
            return "等待对局或轮抓中"
        if m.sideboard_request is not None:
            return m.series_label + " · 局间换备"
        my_seat = m.local_seat_id or 1
        opp_seat = m.opponent_seat_id() or (2 if my_seat == 1 else 1)
        my_hp = m.players.get(my_seat, {}).get("lifeTotal", "?")
        opp_hp = m.players.get(opp_seat, {}).get("lifeTotal", "?")
        turn = m.turn_info.get("turnNumber", 0)
        phase = str(m.turn_info.get("phase", "")).replace("Phase_", "")
        _, lib_cnt = m.get_remaining_deck()
        return (
            m.series_label + " | " if m.best_of_three else ""
        ) + f"T{turn} {phase or '开局'} | 血量 {my_hp}:{opp_hp} | 牌库 {lib_cnt} | {m.room_state}"

    def notify_overlay_thinking(self, hint: str) -> None:
        """当悬浮窗在线时，在 AI 开始推理前异步刷新顶部蓝色思考状态条。"""
        if self.overlay.is_running():
            meta = self.format_overlay_meta()
            self.overlay.set_status(f"{meta} | {hint}", thinking=True)
            self._overlay_thinking_active = True

    def clear_overlay_thinking_if_stale(self) -> None:
        """兜底保护：若 AI 未推卡片直接重新进入等待，自动熄灭蓝色思考灯，防止悬浮窗卡死在“思考中”。"""
        if self._overlay_thinking_active and self.overlay.is_running():
            meta = self.format_overlay_meta()
            self.overlay.set_status(f"{meta} | ⏸ 等待下一拍...", thinking=False)
            self._overlay_thinking_active = False

    def _reset_delivery_state(self) -> None:
        """切换日志来源时清空消息去重与增量快照状态。"""
        self.classifier.reset()
        self.prethink.reset()
        self.delta_tracker.reset()
        self.filtered_noise_count = 0
        self.last_sent_deck_fingerprint = None
        self._deck_oracles = ([], [])
        self.last_reported_completed_match_id = ""
        self.session_completed_matches = 0
        self.last_delivered_draft_pick = ("", 0)
        self.last_reported_draft_completion = ("", 0)
        self.last_delivered_decision = ("", 0)

    def switch_to_live(self, log_path: str | None = None) -> str:
        """切回实时日志监听模式（恢复实时轮抓状态机并先预加载未受污染的磁盘存档再同步实时日志）。"""
        with self._lock:
            if log_path and not Path(log_path).is_file():
                return f"日志文件不存在: {log_path}"
            paths = discover_mtga_paths(log_path_override=log_path)
            if not paths.active_log_path:
                return "未找到可用的 MTGA 实时日志文件（Player.log 或 UTC_Log）。"
            sources = (paths.official_card_db, paths.extras_card_db, paths.client_loc_db)
            old = self.card_db
            if sources != (old.official_db_path, old.extras_db_path, old.client_loc_db_path):
                # 先打开新卡库，失败时保留当前回放、日志和各组件的旧连接。
                try:
                    db = CardDatabase(*sources)
                except (OSError, sqlite3.Error) as exc:
                    return f"重新加载卡库失败，已保留原状态：{exc}"
                for component in (
                    self,
                    self.store,
                    self._live_draft_store,
                    self.formatter,
                    self.draft_formatter,
                    self.classifier,
                    self.seventeen_lands,
                ):
                    component.card_db = db
                self.loaded_primer_expansions.clear()
                self.primer_sections.clear()
                self.loaded_draft_oracle_grps.clear()
                old.close()
            self.paths = paths
            self.replay_mode = False
            self.replay_log_path = None
            self.store.reset()
            # 切回实时持久化的 DraftStateStore，复用统一两阶段安全恢复流程，绝不误退当前场次！
            self.draft_store = getattr(self, "_live_draft_store", self.draft_store)
            self._reset_delivery_state()
            self.tailer = IncrementalLogTailer(self.paths.active_log_path)
            count = self._bootstrap_live_state()
            return f"已切换至实时监听模式: {self.paths.active_log_path}（已同步 {count} 条事件）。"

    def load_replay(
        self,
        log_path: str | None = None,
        target_match_index: int | None = None,
        stop_at_decision: int | None = None,
    ) -> str:
        """加载指定（或默认最新）日志文件做离线回放（使用独立无盘 DraftStateStore 且共享单调会话号，绝不污染存档或复用令牌！）。"""
        with self._lock:
            path = (
                Path(log_path) if log_path else self.replay_log_path or self.paths.active_log_path
            )
            if not path or not path.is_file():
                return f"日志文件不存在: {path}"

            # 完整校验定位结果后再切换状态，找不到目标时保留当前监听或回放。
            store = self.store.new_replay_store()
            draft = DraftStateStore(
                self.card_db, persist_path=None, session_allocator=self._next_draft_session_id
            )
            found = False
            for ev in iter_log_events(path):
                store.ingest_event(
                    ev.payload,
                    stop_at_decision=stop_at_decision,
                    target_match_index=target_match_index,
                )
                m = store.current_match
                if target_match_index is not None and m.match_index > target_match_index:
                    # 日志可能缺少终局消息，此时保留上一局最后一帧。
                    if (
                        store.completed_matches
                        and store.completed_matches[-1].match_index == target_match_index
                    ):
                        store.current_match = store.completed_matches.pop()
                    break
                draft.ingest_event(ev.payload)
                if target_match_index is not None and m.match_index != target_match_index:
                    continue
                if stop_at_decision is not None:
                    if m.pending_decision and m.pending_decision.seq == stop_at_decision:
                        found = True
                        break
                if target_match_index is not None and m.room_state == "Completed":
                    break

            if (
                target_match_index is not None
                and store.current_match.match_index != target_match_index
            ):
                return f"未找到对局 #{target_match_index}，已保留原状态。"
            if stop_at_decision is not None and not found:
                return f"未找到决策点 #{stop_at_decision}，已保留原状态。"

            self.replay_mode = True
            self.replay_log_path = path.resolve()
            self.store = store
            self.draft_store = draft
            self._reset_delivery_state()

            matches = self.store.list_matches()
            lines = [
                f"已完成离线回放: {self.replay_log_path}",
                f"- 累计解析事件: {self.store.total_events_processed}",
                f"- 检测到对局数: {len(matches)}",
            ]
            for ms in matches:
                lines.append(
                    f"  - 对局 #{ms.match_index} ({ms.event_id or 'Unknown'}) | "
                    f"玩家: {ms.players} | 状态: {ms.status} | 决策点: {ms.decision_count} | 回合: {ms.final_turn}"
                )
            return "\n".join(lines)


mcp = MCPServer(
    "mtga-ai-coach",
    title=APP_NAME,
    description="读取 MTGA 本地日志，提供实时陪练、轮抽和复盘工具。",
    version=__version__,
    instructions=COACH_INSTRUCTIONS,
)

_runtime: CoachRuntime | None = None
_runtime_lock = threading.Lock()


def get_runtime() -> CoachRuntime:
    """延迟初始化全局 CoachRuntime 单例。"""
    global _runtime
    if _runtime is None:
        with _runtime_lock:
            if _runtime is None:
                _runtime = CoachRuntime()
    return _runtime


@mcp.prompt()
def start_live_coach(style: str = "fast") -> str:
    """启动 MTGA 实时对局 AI 教练的标准工作引导提示词。

    参数:
        style: "fast"（默认，极速 3 行战地指令防烧绳）或 "detailed"（较详细的教学讲解）。
    """
    detail = (
        "先报操作，附一句理由和必要预警。"
        if style == "fast"
        else "先报操作，再解释关键取舍与备选路线。"
    )
    return (
        "启动实时陪练。先调用 get_coach_status() 核对模式，玩家需要时用 toggle_overlay(enabled=True)。\n"
        "用 wait_for_my_decision(timeout_sec=25) 等待。悬浮窗已开启时用 push_and_wait(..., decision_token=快照原令牌, timeout_sec=25) 推送并继续监听。"
        "局间换备单独用 validate_sideboard_plan(..., decision_token=换备令牌, publish=True)，然后直接 wait_for_my_decision。"
        "优先处理旁聊和立刻决策。结束一局后简短总结，自动等待下一局直到玩家叫停。\n"
        f"用完整牌名，不输出内部编号。{detail}\n{MATCH_GUIDANCE}"
    )


@mcp.prompt()
def start_draft_coach(expansion: str = "", event_format: str = "PremierDraft") -> str:
    """启动轮抓与限制赛陪练。传入系列代码和赛制，未指定系列时先核实当前活动。"""
    exp = normalize_expansion(expansion)
    fmt = event_format.strip() or "PremierDraft"
    if exp and not re.fullmatch(r"[A-Z0-9]{2,10}", exp):
        return "请核实系列代码，使用 2 至 10 位字母或数字。"
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", fmt):
        return "请核实轮抓赛制名称。"
    if not exp:
        setup = "先从当前活动或玩家确认系列代码，将下方 expansion 替换为确认的系列。"
    else:
        setup = f"已指定系列 {exp}。"
    calls = "\n".join(
        f"prepare_draft_set(expansion={repr(exp) if exp else 'expansion'}, event_format={fmt!r}, section={section!r})"
        for section in (("overview",) if exp == POWER_CUBE else ("overview", "WUB", "RGMCL"))
    )
    return (
        f"启动轮抓陪练。{setup}核实赛制，开抓前按下方调用预热。已在倒计时则先处理当前卡包。\n{calls}\n"
        "玩家需要时用 toggle_overlay(enabled=True)。用 wait_for_my_decision(timeout_sec=25) 等待，"
        "悬浮窗已开启时用 push_and_wait(..., badge='DRAFT', decision_token=完整DraftToken, timeout_sec=25) 推送并继续等待。\n"
        + (CUBE_GUIDE + "\n" if exp == POWER_CUBE else "")
        + f"{DRAFT_GUIDANCE}\n抓完先组牌，再按实时对局流程陪练。"
    )


@mcp.prompt()
def review_match_replay(match_index: int = 0) -> str:
    """启动 MTGA 历史对局深度复盘的标准教练提示词。

    参数:
        match_index: 要复盘的对局序号（0 表示默认最新一局）。
    """
    target = f"第 {match_index} 局" if match_index > 0 else "最新一局"
    return (
        f"请作为万智牌职业教练，对我本机最新日志中的{target}进行逐关键回合复盘：\n"
        "1. 先调用 `load_replay_log()` 列出日志中的所有对局，再用 `load_replay_log(match_index=目标局号)` 定位，调用 `get_my_deck_brief()` 核实当局牌表和赢法。\n"
        "若为 BO3，先调用 `get_match_review()` 查看整场和实际换备，再按 game_number 分局复盘。\n"
        "2. 调用 `get_match_history(last_n_turns=20)` 浏览战报；若返回更早记录的游标，沿用同一 start_turn/end_turn，传入 before_event 分页，按实际局长补查。依据当时可见信息复盘调度、去除目标、攻防和节奏转折。\n"
        "3. 对每个关键决策点，调用 `load_replay_log(match_index=..., stop_at_decision=...)` + `get_game_state()` 还原当时精确盘面，指出当时更好的打法与背后原理。\n"
        "4. 复盘完成后调用 `switch_to_live_mode()` 切回实时模式。"
    )


@mcp.tool()
def get_coach_status() -> str:
    """查看万智牌白龙助手的运行状态、日志路径、卡牌与关键字数据库状态和去噪统计。"""
    rt = get_runtime()
    rt.sync_live()
    m = rt.store.current_match
    matches = rt.store.list_matches()
    ov_health = rt.overlay.health()
    ov_str = (
        f"在线 (端口:{ov_health.get('port')}, 置顶:{ov_health.get('always_on_top')}, 透明度:{float(ov_health.get('opacity', 0.94)) * 100:g}%, 大小:{float(ov_health.get('pet_scale', 1.0)) * 100:g}%)"
        if ov_health and ov_health.get("ok")
        else "未开启（可调用 toggle_overlay(enabled=True) 一键开启）"
    )
    ds = rt.draft_store.state
    draft_str = (
        f"进行中 ({ds.expansion or '?'} {ds.event_format} | P{ds.pack_number}P{ds.pick_number} | 包内 {len(ds.pack_cards)} 张 | 已抓 {len(ds.picked_cards)} 张)"
        if ds.active
        else (
            f"已完成 ({ds.expansion or '?'} | 共抓 {len(ds.picked_cards)} 张)"
            if ds.completed
            else "无进行中轮抓"
        )
    )
    lines = [
        f"## {APP_NAME} 运行状态",
        f"- 运行模式: {'离线回放' if rt.replay_mode else '实时监听'}",
        f"- 置顶悬浮窗: {ov_str}",
        *(
            [f"- OBS 透明浏览器源（720×360）: {ov_health['obs_url']}"]
            if ov_health and ov_health.get("obs_url")
            else []
        ),
        f"- 轮抓状态: {draft_str} | 已预热系列/赛制: {', '.join(f'{exp}/{fmt}' for exp, fmt in sorted(rt.loaded_primer_expansions)) or '无'}",
        f"- 轮抓存档: {rt.draft_store.persist_warning or '无写入告警'}",
        f"- 本地单卡注释: {rt.formatter.rulings.status}",
        f"- 安装目录: {rt.paths.install_dir}",
        f"- 官方卡牌库: {rt.paths.official_card_db}",
        f"- 官方关键字词典: {rt.paths.client_loc_db} (已加载 {rt.card_db.glossary.size} 条官方规则词条)",
        f"- 中文扩展库: {rt.paths.extras_card_db} (表: {rt.card_db._zh_loc_table})",
        f"- 当前日志: {rt.replay_log_path if rt.replay_mode else rt.paths.active_log_path}",
        f"- 已处理事件总数: {rt.store.total_events_processed} | 已过滤噪音决策: {rt.filtered_noise_count}",
        *(
            [m.series_label + (" · 换备" if m.sideboard_request is not None else "")]
            if m.best_of_three
            else []
        ),
        f"- 当前对局: #{m.match_index} ({m.event_id or '无'}) | 状态: {m.room_state} | GS#{m.game_state_id} | 我方Seat: {m.local_seat_id}",
        f"- 己方全套牌 Oracle 是否已加载: {'是' if rt.prethink.deck_brief_shown else '否'} (套牌张数: {sum(m.initial_deck.values())})",
        f"- 是否有待决策请求: {'是 (' + m.pending_decision.msg_type + ', #' + str(m.pending_decision.seq) + ')' if m.pending_decision else '否'}",
        f"- 累计对局数: {len(matches)}",
    ]
    return "\n".join(lines)


@mcp.tool()
def toggle_overlay(
    enabled: bool = True,
    always_on_top: bool | None = None,
    opacity: float | None = None,
    pet_scale: float | None = None,
) -> str:
    """开启、关闭或调整 MTGA 置顶悬浮窗（用于直接在游戏画面上方显示 AI 教练消息，无需切屏）。

    参数:
        enabled: True 开启（或刷新已打开的悬浮窗配置），False 关闭悬浮窗。
        always_on_top: True 开启置顶，False 取消置顶；省略时保留玩家的设置。
        opacity: 窗口透明度（0.2 ~ 1.0）；省略时保留玩家的设置。
        pet_scale: 白龙大小（0.5 ~ 2.0）；省略时保留玩家的设置。
    """
    rt = get_runtime()
    if not enabled:
        if not rt.overlay.stop():
            return "关闭桌宠失败，请检查本地连接。"
        return f"已关闭{APP_NAME}悬浮窗。"

    ok = rt.overlay.start(always_on_top=always_on_top, opacity=opacity, pet_scale=pet_scale)
    if not ok:
        return "启动桌宠失败：请运行 uv sync --extra overlay --locked 安装界面依赖，并确认桌面可用、端口未被占用。"
    rt.overlay.set_status(rt.format_overlay_meta(), thinking=False)
    # 本地接口确认的是入队，等待 Qt 消费配置后再报告实际数值。
    expected = {"always_on_top": always_on_top}
    if pet_scale is not None:
        expected["pet_scale"] = round(max(0.5, min(2.0, pet_scale)), 3)
    if opacity is not None:
        expected["opacity"] = round(max(0.2, min(1.0, opacity)), 3)
    deadline = time.monotonic() + 0.8
    while True:
        settings = rt.overlay.health()
        if settings and all(v is None or settings.get(k) == v for k, v in expected.items()):
            break
        if time.monotonic() >= deadline:
            return "已发送桌宠配置，尚未确认生效，请用 get_coach_status 查看。"
        time.sleep(0.04)
    pin_txt = "已开启置顶" if settings.get("always_on_top", True) else "未置顶"
    actual_opacity = float(settings.get("opacity", 0.94))
    actual_scale = float(settings.get("pet_scale", 1.0))
    obs_hint = (
        f"\nOBS 浏览器源（720×360）：{settings['obs_url']}" if settings.get("obs_url") else ""
    )
    return (
        f"{APP_NAME}桌宠已启动（{pin_txt}，透明度 {actual_opacity * 100:g}%，大小 {actual_scale * 100:g}%，"
        f"本地端口 127.0.0.1:{rt.overlay.port}）。后续建议请优先调用 push_and_wait 一体化推送并监听下一拍。{obs_hint}"
    )


@mcp.tool()
def push_coach_message(
    action: str,
    warning: str = "",
    reason: str = "",
    badge: str = "SUGGEST",
) -> str:
    """将一条结构化的 AI 教练操作建议或避坑提醒推送到置顶悬浮窗显示。

    参数:
        action: 写明操作顺序、目标和完整牌名，不使用内部编号。
        warning: 可选，说明当前可见的风险与应对。
        reason: 可选，简述本次决策的关键取舍。
        badge: 卡片色标类型："SUGGEST"(绿/出招) | "PRETHINK"(琥珀/预思考) | "WARNING"(红/避坑) | "WIN"(金/终局) | "INFO"(灰/状态)。
    """
    rt = get_runtime()
    rt.sync_live()
    if rt.replay_mode:
        return "[REPLAY_MODE] 离线回放不推送实时建议。"
    meta = rt.format_overlay_meta()
    ok = rt.overlay.push_message(
        action=action,
        warning=warning,
        reason=reason,
        badge=badge,
        meta=meta,
    )
    rt._overlay_thinking_active = False
    if not ok:
        return "悬浮窗当前未开启（如需显示请先调用 toggle_overlay(enabled=True)）。"
    shorthand_warn = _check_overlay_shorthand_warning(action, warning, reason)
    return f"已推送到悬浮窗 [{badge.upper()}]: {action[:60]}{shorthand_warn}"


@mcp.tool()
def prepare_draft_set(
    expansion: str,
    event_format: str = "PremierDraft",
    mode: str = "full",
    section: str = "overview",
    force_refresh: bool = False,
) -> str:
    """按指定系列和赛制获取可用的 17Lands 统计与单卡摘要（Set Primer）。

    Power Cube 用 expansion="POWERCUBE"，只需 overview。给活动名缺失的当前或下一场真人轮抽指定此牌池。
    普通系列为避免客户端截断超长输出，推荐依次分三片调用：
    - section="overview": 可用色组胜率、多色非普通牌、系列新机制官方词典、铁牌标杆、对手战斗诡计速查表；
    - section="WUB": 白 / 蓝 / 黑全部单卡完整清单（按曲线排列，含 GIH/ALSA 与精简规则）；
    - section="RGMCL": 红 / 绿 / 多色 / 无色 / 地牌全部单卡完整清单；
    - section="all": 一次性返回全部章节。

    参数:
        expansion: 当前活动的系列代码。
        event_format: 赛制（默认 "PremierDraft"，可选 "QuickDraft"、"TradDraft"、"PickTwoDraft"、"Sealed"）。
        mode: "full"（默认，含全部卡池）或 "compact"（仅精华榜单与诡计表）。
        section: 分片名（"overview" | "WUB" | "RGMCL" | "all"，默认 "overview" 防截断）。
        force_refresh: 是否忽略 12 小时本地磁盘缓存强制重新拉取 17Lands。
    """
    rt = get_runtime()
    exp = normalize_expansion(expansion)
    if not exp:
        return "请提供当前活动的系列代码。"
    if section.strip().upper() not in {"OVERVIEW", "WUB", "RGMCL", "ALL"} or mode not in {
        "full",
        "compact",
    }:
        return "请使用 overview、WUB、RGMCL 或 all 分片，以及 full 或 compact 模式。"
    if mode == "compact" and section.strip().upper() in {"WUB", "RGMCL"}:
        return "单卡分片需要 mode='full'，精简概览请使用 section='overview'。"
    event_format = event_format.strip() or "PremierDraft"
    if exp == POWER_CUBE:
        if event_format not in ("PremierDraft", "TradDraft", "ArenaDirect_Draft"):
            return "Power Cube 支持 PremierDraft、TradDraft 或 ArenaDirect_Draft。"
        # 每次开抓预热都重新确认最近一期，不能沿用上一场的轮换牌池。
        if section.strip().upper() in ("OVERVIEW", "ALL"):
            force_refresh = True
        if not rt.replay_mode:
            rt.sync_live()
            rt.draft_store.prepare_power_cube(event_format)
    try:
        set_data = rt.seventeen_lands.get_set_data(
            exp, event_format=event_format, force_refresh=force_refresh
        )
    except ValueError as exc:
        return f"无法加载系列数据，{exc}"
    if not set_data.card_grp_ids:
        if exp == POWER_CUBE:
            return CUBE_GUIDE + "\n未取得专用统计，仍可按实际卡包和本地卡牌库继续选牌。"
        return (
            f"未能在 17Lands 或本地 MTGA 卡牌库中找到系列 `{exp}` 的卡牌，请检查系列代码是否正确。"
        )
    primer = build_set_primer(set_data, rt.card_db, mode=mode, section=section)
    # 按单卡 grpId 精确登记实际输出了完整文本的牌，避免只调 overview 误标全系列已加载！
    included_grps = get_primer_included_grp_ids(set_data, rt.card_db, mode=mode, section=section)
    rt.loaded_draft_oracle_grps.update(included_grps)
    requested_fmt = event_format.strip() or "PremierDraft"
    if set_data.event_format != requested_fmt:
        primer = (
            f"⚠️ 本次请求 {requested_fmt}，统计回退至 {set_data.event_format}，请勿直接套用抓位和胜率。\n"
            + primer
        )
    key = (exp, requested_fmt)
    sections = rt.primer_sections.setdefault(key, set())
    sec = section.strip().upper()
    if mode == "compact":
        sections.add("OVERVIEW")
    else:
        sections.add(sec)
    if (
        (exp == POWER_CUBE and "OVERVIEW" in sections)
        or "ALL" in sections
        or {"OVERVIEW", "WUB", "RGMCL"} <= sections
    ):
        rt.loaded_primer_expansions.add(key)
    if rt.overlay.is_running():
        rt.overlay.set_status(
            f"📘 {exp} 战术全书 [{section}] 已返回（{requested_fmt}）",
            thinking=False,
        )
    return primer


@mcp.tool()
def get_draft_state() -> str:
    """获取当前轮抓（人抓/快抓）的实时待选卡包（统一使用 has_pending_pick 校验，绝不回传已提交旧包）。"""
    rt = get_runtime()
    rt.sync_live()
    ds = rt.draft_store.state
    if ds.has_pending_pick():
        rt.last_delivered_draft_pick = (rt._draft_key(), ds.pick_seq)
    return rt.draft_formatter.format_draft_pick(
        ds,
        primer_loaded=((ds.expansion, ds.event_format) in rt.loaded_primer_expansions),
        loaded_oracle_grps=rt.loaded_draft_oracle_grps,
    )


@mcp.tool()
def analyze_combat(mode: str = "auto") -> str:
    """按需调用确定性 Minimax 战斗精算器（战阶自动使用 GRE 权威合法约束，主阶段可提前预演）。

    参数:
        mode: "auto"（默认，自动按当前阶段/主动玩家判断测宣攻或宣阻）| "attack"（宣攻）| "block"（宣阻）。
    """
    rt = get_runtime()
    rt.sync_live()
    m = rt.store.current_match
    if not m.gre_message_count and not m.match_id:
        return "当前无进行中的对局。"
    m_low = (mode or "auto").strip().lower()
    my_seat = m.local_seat_id or 1
    active = m.turn_info.get("activePlayer")
    pd = m.pending_decision

    if m_low == "block" or (m_low == "auto" and active is not None and int(active) != my_seat):
        constraints = (
            parse_combat_constraints(pd.raw_message)
            if (pd is not None and pd.msg_type == "GREMessageType_DeclareBlockersReq")
            else None
        )
        res = analyze_declare_blockers(m, rt.card_db, constraints=constraints)
        return res or "当前对手尚无已宣告进攻生物，或我方无可用未横置阻挡生物。"

    constraints = (
        parse_combat_constraints(pd.raw_message)
        if (pd is not None and pd.msg_type == "GREMessageType_DeclareAttackersReq")
        else None
    )
    res = analyze_declare_attackers(m, rt.card_db, constraints=constraints)
    return res or "当前我方无可用进攻生物（均已横置、召唤失调或受规则限制无法进攻）。"


@mcp.tool()
def get_draft_deck_build_view() -> str:
    """获取最近一次轮抓（支持跨会话/换工具从磁盘恢复）的已抓牌池和构筑辅助视图。"""
    rt = get_runtime()
    rt.sync_live()
    rt.draft_store.load_persisted_if_empty()
    return rt.draft_formatter.format_deck_build_view(rt.draft_store.state)


@mcp.tool()
def get_set_combat_tricks(
    expansion: str = "",
    colors: str = "",
    max_cmc: int = 5,
    event_format: str = "",
) -> str:
    """查询指定系列（或当前轮抓/限制赛系列）对手留费下可能捏着的全部瞬间战斗诡计、瞬间去除与闪现生物。

    参数:
        expansion: 系列代码（留空则自动从当前轮抓或限制赛对局推断）。
        colors: 可选对手颜色筛选（如 "WR"、"UB"、"G"，留空则列出全部颜色）。
        max_cmc: 最大法术力值上限（默认 5）。
        event_format: 可选赛制。留空时优先采用对应活动的赛制。
    """
    rt = get_runtime()
    rt.sync_live()
    exp = normalize_expansion(expansion)
    match = rt.store.current_match
    draft = rt.draft_store.state
    # 对局期间绝不让历史轮抓存档覆盖当前系列。跨系列显式查询也不沿用旧赛制。
    if match.room_state == "Playing" or (rt.replay_mode and match.event_id):
        detected, fmt = rt.formatter.infer_limited_expansion(match)
    elif draft.active:
        detected, fmt = draft.expansion, draft.event_format
    else:
        detected, fmt = "", ""
    exp = exp or detected
    if not exp:
        return "未能确定当前限制赛系列，请显式传入 expansion 和赛制。"
    fmt = event_format.strip() or (fmt if exp == detected else "PremierDraft")
    try:
        set_data = rt.seventeen_lands.get_set_data(exp, event_format=fmt)
    except ValueError as exc:
        return f"无法加载系列数据，{exc}"
    if not set_data.card_grp_ids:
        return f"未找到系列 `{exp}` 的卡池数据。"
    return (
        f"请求赛制 {fmt}，数据赛制 {set_data.event_format}（{set_data.describe_source(fmt)}）。\n"
        + format_combat_tricks_table(
            set_data, rt.card_db, colors_filter=colors, max_cmc=max(1, min(max_cmc, 10))
        )
    )


@mcp.tool()
def poll_overlay_messages() -> str:
    """立即检查并取出玩家在置顶悬浮窗底部发送的旁聊消息或“⚡ 立刻决策”请求。"""
    rt = get_runtime()
    msgs = rt.overlay.pop_user_messages(backoff_sec=0.0)
    if not msgs:
        return "悬浮窗收件箱为空，玩家暂无新旁聊消息或立刻决策请求。"
    has_decide_now = any(str(item.get("kind", "chat")) == "decide_now" for item in msgs)
    lines = [
        "# ⚡ 玩家手动点击「立刻决策」并附带悬浮窗消息"
        if has_decide_now
        else "# 💬 玩家悬浮窗旁聊消息 (User Side-Chat)"
    ]
    for item in msgs:
        tag = "⚡ 立刻决策" if str(item.get("kind", "chat")) == "decide_now" else "💬 玩家说"
        lines.append(f"- [{item.get('timestamp', '')}] {tag}: 「{item.get('text', '')}」")
    lines.append("")
    if has_decide_now:
        lines.append(
            "> 请立刻调用 `get_game_state`（或 `get_draft_state`）并基于最新盘面推送一条明确操作建议上悬浮窗。"
        )
    else:
        lines.append(
            "> 请简短回复或确认采纳，并通过 `push_and_wait(..., badge='CHAT')` 或 `push_coach_message(..., badge='CHAT')` 推回悬浮窗。"
        )
    return "\n".join(lines)


@mcp.tool()
def save_deck_playbook(
    name: str,
    strategy_notes: str,
    mulligan_guide: str = "",
    key_combos: str = "",
    overwrite: bool = False,
    matchups: list[Matchup] | None = None,
) -> str:
    """将当前对局套牌的战术总结保存为持久化 Playbook（按主牌张数、地牌结构、已识别赛制及指挥官匹配）。

    参数:
        name: 当前套牌名称。
        strategy_notes: 核心战术与常见对阵要点。
        mulligan_guide: 可选，起手调度原则。
        key_combos: 可选，套牌核心 Combo 与结算顺序。
        matchups: BO3 对阵列表。先后手进出以注册牌表为基准，条件调整为增量。省略保留，传列表整体替换。
        overwrite: 仅在玩家明确要求更新同名笔记时传 True，须提供完整新内容。
    """
    rt = get_runtime()
    rt.sync_live()
    m = rt.store.current_match
    deck = m.registered_deck or m.initial_deck
    if not deck:
        return "当前未检测到套牌数据（请先进入对局或使用 load_replay_log 加载含该套牌的日志）。"
    if not name.strip() or not strategy_notes.strip():
        return "请提供非空的套牌名称和战术说明。"
    if any(not rt.card_db.get_card(gid) for gid in deck):
        return "主牌中有未识别的牌，未保存战术笔记。"
    try:
        pb = rt.playbook_store.save_playbook(
            name=name,
            deck=deck,
            matchups=matchups,
            card_db=rt.card_db,
            strategy_notes=strategy_notes,
            mulligan_guide=mulligan_guide,
            key_combos=key_combos,
            overwrite=overwrite,
            event_id=m.event_id,
            commanders=m.commanders,
        )
    except ValueError as exc:
        return str(exc)
    except OSError:
        return "写入 Playbook 失败，请检查目录权限和可用空间。"
    return (
        f"已保存 Playbook「{pb.name}」（绑定 {len(pb.core_card_names)} 种核心非地牌指纹，"
        f"文件: {rt.playbook_store.path}）。之后开局将自动匹配注入，微调几张牌也能直接复用。"
    )


@mcp.tool()
def list_deck_playbooks() -> str:
    """列出本地已保存的全部套牌战术指南（Playbooks）。"""
    rt = get_runtime()
    pbs = rt.playbook_store.list_playbooks()
    if not pbs:
        return f"暂无已保存的自定义 Playbook（文件路径: {rt.playbook_store.path}）。"
    lines = [f"## 已保存套牌 Playbooks ({len(pbs)} 份)"]
    for pb in pbs:
        lines.append(
            f"- **{pb.name}** (核心非地牌 {len(pb.core_card_names)} 种 | 更新于 {pb.updated_at})"
        )
        lines.extend(bo3.matchup_text(entry) for entry in pb.matchups)
        if pb.mulligan_guide:
            lines.append(f"  - 调度: {pb.mulligan_guide}")
        if pb.key_combos:
            lines.append(f"  - Combo: {pb.key_combos}")
        if pb.strategy_notes:
            lines.append(f"  - 策略: {pb.strategy_notes}")
    return "\n".join(lines)


@mcp.tool()
def get_sideboard_brief() -> str:
    """读取 BO3 比分、换备令牌、对手情报、主备牌库存及适用的先后手策略。"""
    rt = get_runtime()
    rt.sync_live()
    m = rt.store.current_match
    if not m.best_of_three:
        return "当前未检测到 BO3 比赛。"
    return bo3.brief(m, rt.card_db, rt.playbook_store)


@mcp.tool()
def validate_sideboard_plan(
    sideboard_in: dict[str, Quantity],
    sideboard_out: dict[str, Quantity],
    decision_token: str = "",
    publish: bool = False,
    reason: str = "",
) -> str:
    """核验本轮换入和换出，键为完整牌名或编号字符串，值为正整数。默认仅试算。

    publish=True 需提供当前换备令牌，将方案登记用于提交后核对，并尝试推送悬浮窗。
    reason 可填写先后手与战术提醒。不会代替玩家提交。
    """
    rt = get_runtime()
    with rt._lock:
        rt.sync_live()
        m = rt.store.current_match
        if not m.best_of_three:
            return "当前未检测到 BO3 比赛。"
        if publish and rt.replay_mode:
            return "[REPLAY_MODE] 离线回放仅支持试算。"
        cur = m.pending_decision
        if (publish or decision_token) and (
            not cur
            or m.sideboard_request is None
            or cur.msg_type != "GREMessageType_SubmitDeckReq"
            or _parse_decision_token(decision_token) != (m.token_index, cur.seq)
        ):
            return "[STALE_DECISION] 换备令牌缺失或已过期，未发布。"
        try:
            main, action, detail = bo3.validate(
                m, BoardPlan(sideboard_in=sideboard_in, sideboard_out=sideboard_out), rt.card_db
            )
        except ValueError as exc:
            return f"换备不通过，{exc}"
        status = "库存和张数核验通过"
        if publish:
            if "未识别牌" in action or _check_overlay_shorthand_warning(action, "", reason):
                return "请使用已识别的完整牌名，去除内部编号后再发布。"
            m.suggested = main
            sent = rt.overlay.push_message(
                action=action,
                reason=detail + (" · " + reason if reason else ""),
                badge="SIDEBOARD",
                meta=m.series_label,
            )
            rt._overlay_thinking_active = False
            rt.last_delivered_decision = (m.session_key, cur.seq)
            status += "，已登记" + ("并推送" if sent else "，悬浮窗未开启")
        return f"{status} · {m.series_label}\n{action}\n{detail}"


@mcp.tool()
def set_matchup_hypothesis(matchup: str, predictions: list[str], decision_token: str) -> str:
    """按当前令牌更新本场推测体系与未证实威胁，不修改已公开事实。空值清除推测。"""
    rt = get_runtime()
    with rt._lock:
        rt.sync_live()
        m = rt.store.current_match
        if (
            not m.best_of_three
            or not m.pending_decision
            or _parse_decision_token(decision_token) != (m.token_index, m.pending_decision.seq)
        ):
            return "当前没有匹配的 BO3 决策，未修改。"
        m.matchup = matchup.strip()
        m.predictions = list(dict.fromkeys(p.strip() for p in predictions if p.strip()))
        return bo3.brief(m, rt.card_db, rt.playbook_store)


@mcp.tool()
def get_match_review(match_index: int | None = None) -> str:
    """按本地场次编号复盘整场比分、分局战报、调度、对手情报和实际换备。默认当前场。"""
    rt = get_runtime()
    rt.sync_live()
    m = rt.store.current_match
    if match_index is not None and match_index != m.match_index:
        m = next(
            (old for old in rt.store.completed_matches if old.match_index == match_index), None
        )
    if not m or not m.best_of_three:
        return "未找到对应的 BO3 比赛。"
    return bo3.report(m, rt.card_db)


@mcp.tool()
def get_my_deck_brief() -> str:
    """获取当前日志已识别的己方主牌英文规则、地牌法术力结构与涉及机制关键字的官方规则注解。

    仅在简报缺失或需要复查时调用，便于全局把握赢法、剩余牌库搏抽与避免局中重复查己方卡牌。
    """
    rt = get_runtime()
    rt.sync_live()
    return rt.build_deck_brief()


@mcp.tool()
def get_keyword_rules(keywords: list[str]) -> str:
    """从 MTGA 官方本地化数据库离线查询任意万智牌关键字/异能词/指示物的精确规则定义（防模型规则幻觉）。

    参数:
        keywords: 需要查询的关键字列表（如 ["Impending", "Evoke", "Stun counter", "Menace", "Ward"]）。
    """
    rt = get_runtime()
    if not keywords:
        return "请提供至少一个要查询的关键字名称。"

    lines: list[str] = ["## 万智牌官方关键字规则速查 (MTGA AbilityHanger)"]
    for kw in keywords[:20]:
        hits = rt.card_db.glossary.lookup(kw)
        if not hits:
            lines.append(
                f"- **{kw}**: 未在官方 AbilityHanger 词典中直接命中（请尝试英文原名或词干）"
            )
            continue
        for name, rule in hits:
            lines.append(f"- **{name}**: {rule}")
    return "\n".join(lines)


@mcp.tool()
def get_game_state(
    verbosity: str = "compact",
    include_new_oracles: bool = True,
) -> str:
    """获取当前对局的紧凑盘面快照、双方资源、合法操作清单以及新出现卡牌的规则与关键字附录。

    参数:
        verbosity: "compact"（默认，Token 极简）或 "full"（附带全场/手牌规则与完整坟场放逐区）。
        include_new_oracles: 默认 True，自动内联尚未展示过的新卡英文 Oracle Text 与官方关键字规则，免去二次查卡往返。
    """
    rt = get_runtime()
    rt.sync_live()
    return rt.build_snapshot_with_oracles(
        verbosity=verbosity, include_new_oracles=include_new_oracles
    )


@mcp.tool()
def get_prethink_brief() -> str:
    """主动拉取当前盘面的“下回合预思考简报”（含下回合可用法术力预测、抓地概率与敌方新威胁规则及关键字注解）。"""
    rt = get_runtime()
    rt.sync_live()
    return rt.build_prethink_brief()


def _wait_for_next_event(
    rt: CoachRuntime,
    timeout_sec: int = 25,
    after_decision_seq: int | None = None,
    verbosity: str = "compact",
    skip_noise: bool = True,
    include_prethink: bool = True,
    filter_level: str = "aggressive",
    baseline_match: str | None = None,
) -> str:
    """内部共享等待引擎：200ms 实时监听旁聊/连续多场轮抓新包/组牌完结/0ms 终局/关键决策/对手回合预思考。"""
    if rt.replay_mode:
        return "当前处于离线回放模式，无法实时等待。请先调用 switch_to_live_mode，或直接使用 load_replay_log 指定决策点。"

    # 兜底熄灭可能残留的蓝色“AI 思考中”指示灯
    source_key = baseline_match or rt.last_delivered_decision[0] or rt._match_key()
    rt.clear_overlay_thinking_if_stale()
    rt.sync_live()
    start_match_key = rt._match_key()
    if after_decision_seq is not None and source_key == start_match_key:
        last_checked_seq = min(after_decision_seq, rt.store.current_match.decision_seq)
    elif rt.last_delivered_decision[0] == start_match_key:
        # 使用真正已交付给 AI 看过的决策序号，防止两次 wait 间隙刚到达的新局 Mulligan/决策被吞！
        last_checked_seq = rt.last_delivered_decision[1]
    else:
        last_checked_seq = 0

    deadline = time.monotonic() + max(1, min(timeout_sec, 120))
    while True:
        if rt.replay_mode:
            return "已切换至离线回放，停止实时等待。"
        # 最高优先级 1：检测玩家在悬浮窗点击「⚡ 决策」或发送旁聊消息，200ms 内即时唤醒！
        user_msgs = rt.overlay.pop_user_messages()
        if user_msgs:
            rt.sync_live()
            decide_msgs = [m for m in user_msgs if str(m.get("kind", "chat")) == "decide_now"]
            chat_msgs = [m for m in user_msgs if str(m.get("kind", "chat")) != "decide_now"]

            if decide_msgs:
                ds_now = rt.draft_store.state
                m_now = rt.store.current_match
                cur_mk_now = rt._match_key()
                extra_chat_lines = [
                    f"- [{item.get('timestamp', '')}] 玩家附言: 「{item.get('text', '')}」"
                    for item in chat_msgs
                ]

                # 状态路由 1：存在待选轮抓卡包 -> 直接返回当前卡包 + DraftToken
                if ds_now.has_pending_pick():
                    rt.last_delivered_draft_pick = (rt._draft_key(), ds_now.pick_seq)
                    rt.notify_overlay_thinking(
                        f"⚡ 响应「立刻决策」: P{ds_now.pack_number}P{ds_now.pick_number} 选牌..."
                    )
                    lines = ["# ⚡ 玩家手动点击「立刻决策」(Force Decision — 轮抓选牌)"]
                    lines.extend(extra_chat_lines)
                    lines.append(
                        "> 已绕过所有过滤，返回当前最新待选卡包。请立刻用**完整牌名（优先中文）**给出选牌建议（严禁向玩家输出 `[D编号]`），并携带下方 `DraftToken` 调用 `push_and_wait(..., badge='DRAFT', decision_token=...)` 推送至悬浮窗！"
                    )
                    lines.append("")
                    lines.append(
                        rt.draft_formatter.format_draft_pick(
                            ds_now,
                            primer_loaded=(
                                (ds_now.expansion, ds_now.event_format)
                                in rt.loaded_primer_expansions
                            ),
                            loaded_oracle_grps=rt.loaded_draft_oracle_grps,
                        )
                    )
                    return "\n".join(lines)

                # 状态路由 2：轮抓进行中但当前包已提交（等待下一包间隙）-> 绝不落回上一局残留对局！
                if ds_now.active and not ds_now.completed:
                    rt.clear_overlay_thinking_if_stale()
                    lines = ["# ⚡ 玩家手动点击「立刻决策」(轮抓等待下一包间隙)"]
                    lines.extend(extra_chat_lines)
                    lines.append(
                        f"- 当前处于轮抓 **{ds_now.expansion or '?'} ({ds_now.event_format})**："
                        f"**Pack {ds_now.pack_number} Pick {ds_now.pick_number}** 已提交选牌，正在等待下一包传入（当前已抓 {len(ds_now.picked_cards)} 张）。"
                    )
                    lines.append(
                        "> 当前暂无待选卡包，**不要传 `decision_token`**，请调用 `push_and_wait(action='当前抓位已提交，正等待下一包传入...', badge='INFO')` 同步状态并继续监听下一包！"
                    )
                    return "\n".join(lines)

                # 状态路由 3：对局进行中 -> 完整无 Delta 盘面（按是否有 pending_decision 决定是否携带 M#-D# Token）
                if m_now.room_state == "Playing":
                    rt.notify_overlay_thinking("⚡ 响应「立刻决策」，正在全量分析当前最新盘面...")
                    lines = ["# ⚡ 玩家手动点击「立刻决策」(Force Decision — 已绕过降噪与增量压缩)"]
                    lines.extend(extra_chat_lines)
                    if m_now.pending_decision is not None:
                        rt.last_delivered_decision = (cur_mk_now, m_now.pending_decision.seq)
                        lines.append(
                            f"> 当前存在待决 GRE 决策（`Token: M{m_now.token_index}-D{m_now.pending_decision.seq}`），"
                            "请立刻基于下方完整最新盘面用**完整牌名（优先中文）**给出这一拍最优操作（严禁输出 `#XXX` 或 `[AXX]` 编号），"
                            "并携带该 `decision_token` 调用 `push_and_wait(..., badge='SUGGEST', decision_token=...)` 推送上悬浮窗！"
                        )
                    else:
                        lines.append(
                            "> 当前暂无挂起的我方 GRE 决策点（例如正处于对手回合或结算间隙）。"
                            "请立刻基于下方完整最新盘面给出当前局势评估与下一拍行动预案（用**完整牌名（优先中文）**），"
                            "**不要传 `decision_token`**，直接调用 `push_and_wait(..., badge='PRETHINK')` 推送上悬浮窗！"
                        )
                    lines.append("")
                    lines.append(
                        rt.build_snapshot_with_oracles(
                            verbosity=verbosity,
                            include_new_oracles=True,
                            auto_attach_deck_brief=False,
                            allow_delta=False,
                        )
                    )
                    return "\n".join(lines)

                # 状态路由 4：仅当本会话刚刚完结且尚未交付过 40 张组牌视图（绝不含磁盘恢复历史牌池，也不重复触发）
                if rt._is_new_draft_completion():
                    rt.last_reported_draft_completion = (rt._draft_key(), ds_now.completion_seq)
                    rt.notify_overlay_thinking("⚡ 响应「立刻决策」，正在加载轮抓构筑视图...")
                    lines = ["# ⚡ 玩家手动点击「立刻决策」(轮抓已完结 — 常规 40 张组牌阶段)"]
                    lines.extend(extra_chat_lines)
                    lines.append(
                        "> 当前无进行中的对局，检测到刚刚完结的轮抓牌池。**不要传 `decision_token`**，请基于下方牌池按赛事规则给出构筑建议并用 `push_and_wait(..., badge='DRAFT')` 推送上悬浮窗！"
                    )
                    lines.append("")
                    lines.append(rt.draft_formatter.format_deck_build_view(ds_now))
                    return "\n".join(lines)

                # 状态路由 5：对局已结束或大厅空闲 -> 绝不回传旧局残留 pending_decision / Token！
                rt.clear_overlay_thinking_if_stale()
                status_desc = (
                    f"上一局（对局 #{m_now.match_index}，结果：{m_now.match_result_text or '已结束'}）已结束"
                    if m_now.room_state == "Completed"
                    else f"当前大厅空闲（状态：{m_now.room_state}）"
                )
                lines = ["# ⚡ 玩家手动点击「立刻决策」(当前无进行中的对局或待选卡包)"]
                lines.extend(extra_chat_lines)
                lines.append(f"- 状态说明：{status_desc}，目前没有可分析的实时对局或轮抓卡包。")
                lines.append(
                    "> **不要传 `decision_token`**，请用 `push_and_wait(action='当前暂无进行中的对局或轮抓卡包，开局/开抓后会自动为您分析。', badge='INFO')` 告知玩家并继续等待！"
                )
                return "\n".join(lines)

            rt.notify_overlay_thinking("💬 正在回复玩家旁聊消息...")
            lines = ["# 💬 玩家悬浮窗旁聊消息 (User Side-Chat)"]
            for item in chat_msgs:
                lines.append(f"- [{item.get('timestamp', '')}] 玩家说: 「{item.get('text', '')}」")
            lines.append("")
            lines.append(
                "> 请立刻结合当前盘面用**完整牌名（优先中文）**回答玩家问题或采纳玩家的战术指示，调用 `push_and_wait(..., badge='CHAT')` 将简洁回答推回置顶悬浮窗，并继续无缝监听对局！"
            )
            lines.append("")
            lines.append(
                rt.build_snapshot_with_oracles(
                    verbosity=verbosity,
                    include_new_oracles=True,
                    auto_attach_deck_brief=False,
                    allow_delta=False,
                )
            )
            return "\n".join(lines)

        # 最高优先级 2：检测轮抓新待选卡包（(draft_id, pick_seq) 组合键，完美支持连续多场轮抓！）
        ds = rt.draft_store.state
        if rt._is_new_draft_pick():
            rt.last_delivered_draft_pick = (rt._draft_key(), ds.pick_seq)
            rt.notify_overlay_thinking(
                f"🃏 P{ds.pack_number}P{ds.pick_number} 正在选牌 ({len(ds.pack_cards)} 选 1)..."
            )
            return rt.draft_formatter.format_draft_pick(
                ds,
                primer_loaded=((ds.expansion, ds.event_format) in rt.loaded_primer_expansions),
                loaded_oracle_grps=rt.loaded_draft_oracle_grps,
            )

        # 最高优先级 2b：检测整场轮抓全部抓完 -> 0ms 自动唤醒进入 40 张组牌流程！
        if rt._is_new_draft_completion():
            rt.last_reported_draft_completion = (rt._draft_key(), ds.completion_seq)
            rt.notify_overlay_thinking("🏁 轮抓完成，正在生成轮抓构筑方案...")
            return rt.draft_formatter.format_deck_build_view(ds)

        m = rt.store.current_match
        cur_match_key = rt._match_key()

        # 无论是在 sync_live 之前还是等待期间结束的对局，只要尚未播报过就 0ms 立即唤醒！
        if (
            m.room_state == "Completed"
            and cur_match_key
            and cur_match_key != rt.last_reported_completed_match_id
            and (m.match_id or m.gre_message_count > 0)
        ):
            rt.last_reported_completed_match_id = cur_match_key
            rt.session_completed_matches += 1
            outcome = m.match_result_text or "对局已结束"
            if m.best_of_three:
                outcome += f" · {m.score}"
            if rt.overlay.is_running():
                rt.overlay.push_message(
                    action=f"🏁 对局结束：{outcome}",
                    reason=f"对局 #{m.match_index} · 第 {m.turn_info.get('turnNumber', 0)} 回合结束",
                    badge="WIN",
                    meta=rt.format_overlay_meta(),
                )
            tail_hist = "\n".join(f"- [T{h.turn} {h.phase}] {h.summary}" for h in m.history[-8:])
            session_tip = (
                f"\n> 💡 已连续陪练完 **{rt.session_completed_matches} 局**，如需保持 3 秒级极速响应，可随时新开一段对话清空长上下文。\n"
                if rt.session_completed_matches >= 3
                else ""
            )
            return (
                f"# 🏁 对局已结束！结果：**{outcome}** (对局 #{m.match_index}, 第 {m.turn_info.get('turnNumber', 0)} 回合)\n"
                + ("\n" + bo3.report(m, rt.card_db) + "\n" if m.best_of_three else "")
                + session_tip
                + (f"\n### 终局最后操作记录\n{tail_hist}\n\n" if tail_hist else "\n")
                + rt.build_snapshot_with_oracles(
                    verbosity=verbosity,
                    include_new_oracles=False,
                    auto_attach_deck_brief=False,
                )
            )

        # 检测到切换到新对局，重置本地序列基线
        if cur_match_key != start_match_key:
            start_match_key = cur_match_key
            last_checked_seq = 0

        cur = m.pending_decision
        if cur is not None and cur.seq > last_checked_seq:
            last_checked_seq = cur.seq
            rt.last_delivered_decision = (cur_match_key, cur.seq)
            if skip_noise:
                verdict = rt.classifier.classify(m, cur, filter_level=filter_level)
                if not verdict.keep:
                    rt.filtered_noise_count += 1
                else:
                    rt.notify_overlay_thinking(f"正在思考: {verdict.reason}")
                    return (
                        f"_[决策信号: {verdict.priority} | {verdict.reason}]_\n\n"
                        + rt.build_snapshot_with_oracles(
                            verbosity=verbosity,
                            include_new_oracles=True,
                            allow_delta=True,
                        )
                    )
            else:
                rt.notify_overlay_thinking("正在分析新决策...")
                return rt.build_snapshot_with_oracles(
                    verbosity=verbosity,
                    include_new_oracles=True,
                    allow_delta=True,
                )

        if (
            include_prethink
            and m.sideboard_request is None
            and m.game_info.get("stage") != "GameStage_GameOver"
        ):
            pre = rt.prethink.check(m)
            if pre is not None:
                rt.notify_overlay_thinking("⚡ 正在预思考下回合路线...")
                return rt.build_prethink_brief(reason=pre.reason)

        if time.monotonic() >= deadline:
            break
        time.sleep(0.2)
        rt.sync_live()

    return (
        f"等待 {timeout_sec} 秒内未收到新的关键决策或预思考事件"
        f"（当前 Decision#{rt.store.current_match.decision_seq}，已静默过滤噪音 {rt.filtered_noise_count} 次，"
        f"对局状态: {rt.store.current_match.room_state}）。"
    )


@mcp.tool()
def wait_for_my_decision(
    timeout_sec: int = 25,
    after_decision_seq: int | None = None,
    verbosity: str = "compact",
    skip_noise: bool = True,
    include_prethink: bool = True,
    filter_level: str = "aggressive",
) -> str:
    """实时等待旁聊、轮抓选牌与组牌、终局、关键决策或对手回合预思考。

    参数:
        timeout_sec: 最大等待秒数（默认 25 秒，安全低于客户端 30 秒超时线且减少空转省额度）。
        after_decision_seq: 可选，仅等待编号大于该值的决策点。
        verbosity: 返回快照详细程度（"compact" 或 "full"）。
        skip_noise: 默认 True，自动过滤噪音决策。
        include_prethink: 默认 True，在对手回合拍出新威胁或进入 Main2/Ending 时提前返回预思考简报。
        filter_level: "aggressive"（默认，合并重复确认）或 "balanced"（保留下地与跨阶段窗口）。
    """
    return _wait_for_next_event(
        get_runtime(),
        timeout_sec=timeout_sec,
        after_decision_seq=after_decision_seq,
        verbosity=verbosity,
        skip_noise=skip_noise,
        include_prethink=include_prethink,
        filter_level=filter_level,
    )


_OVERLAY_SHORTHAND_RE = re.compile(
    r"(?<![A-Za-z0-9_])#\d{2,}(?![A-Za-z0-9_])|\[[AD]\d+\]",
    re.IGNORECASE,
)


def _check_overlay_shorthand_warning(action: str, warning: str, reason: str) -> str:
    """检测推送到悬浮窗的文案是否违规夹带了 #XXX 或 [AXX]/[DXX] 内部编号，返回零延迟纠正提示。"""
    combined = f"{action}\n{warning}\n{reason}"
    hits = _OVERLAY_SHORTHAND_RE.findall(combined)
    if not hits:
        return ""
    sample = ", ".join(dict.fromkeys(hits[:4]))
    return (
        f"\n_⚠️ 牌名规范自检提醒：刚才推送到悬浮窗的文本包含内部编号（{sample}），"
        "玩家在游戏中看不到这些代号！下一拍请务必只写完整牌名和必要的攻防信息，严禁输出 #XXX 或 [AXX]/[DXX]！_"
    )


def _parse_decision_token(token: str | None) -> tuple[int | None, int | None]:
    """严格整串解析对局短决策令牌（仅接受 'M#-D#'，拒绝 'M1-D1bad' 等畸形后缀）。"""
    if not token:
        return None, None
    m = re.fullmatch(r"M(\d+)-D([1-9]\d*)", token.strip(), re.IGNORECASE)
    if not m:
        return None, None
    return int(m.group(1)), int(m.group(2))


def _parse_draft_token(
    token: str | None,
) -> tuple[bool, int | None, int | None, int | None, int | None]:
    """解析轮抓短令牌：仅 'R#-P#-N#-S#' 为合法完整令牌；旧格式 'P#-N#-S#' 显式标记为 legacy 以便拒绝跨轮抓绕过。"""
    if not token:
        return False, None, None, None, None
    s = token.strip()
    m_full = re.match(r"^R(\d+)-P(\d+)-N(\d+)-S(\d+)$", s, re.IGNORECASE)
    if m_full:
        return (
            False,
            int(m_full.group(1)),
            int(m_full.group(2)),
            int(m_full.group(3)),
            int(m_full.group(4)),
        )
    m_old = re.match(r"^P(\d+)-N(\d+)-S(\d+)$", s, re.IGNORECASE)
    if m_old:
        return True, None, int(m_old.group(1)), int(m_old.group(2)), int(m_old.group(3))
    return False, None, None, None, None


@mcp.tool()
def push_and_wait(
    action: str,
    warning: str = "",
    reason: str = "",
    badge: str = "SUGGEST",
    after_decision_seq: int | None = None,
    expected_decision_seq: int | None = None,
    decision_token: str = "",
    timeout_sec: int = 25,
    verbosity: str = "compact",
    skip_noise: bool = True,
    include_prethink: bool = True,
    filter_level: str = "aggressive",
) -> str:
    """原子合并工具（推荐）：自动校验建议未跨局/未过期（支持对局 Token 与轮抓 DraftToken）后推送置顶悬浮窗并立刻监听下一拍！

    参数:
        action: 写明操作顺序、目标和完整牌名，不使用内部编号。
        warning: 可选，说明当前可见的风险与应对。
        reason: 可选，简述本次决策的关键取舍。
        badge: 色标类型：SUGGEST / DRAFT / PRETHINK / WARNING / MULLIGAN / CHAT / WIN / INFO（也兼容中文标签）。
        after_decision_seq: 可选，仅等待编号大于该值的下一个决策点（若传了 decision_token 则自动提取）。
        expected_decision_seq: 可选，防过期校验基线。
        decision_token: 推荐传入！直接复制快照标题中的 `M#-D#`（对局）或 `R#-P#-N#-S#`（轮抓），实现同局/跨局/已结束/轮抓四重防过期拦截。
        timeout_sec: 等待下一拍的最大秒数（默认 25 秒）。
        verbosity: 下一拍盘面详细程度（"compact" 或 "full"）。
        skip_noise: 默认 True，自动过滤微操作噪音。
        include_prethink: 默认 True，支持对手回合预思考。
        filter_level: "aggressive"（默认）或 "balanced"。
    """
    rt = get_runtime()
    rt.sync_live()

    # -1. 显式传入了非空但无法解析的非法 decision_token -> 直接拒绝，绝不放行推送！
    tok_raw = (decision_token or "").strip()
    is_legacy_draft_tok, d_sess, d_pack, d_pick, d_seq = _parse_draft_token(tok_raw)
    tok_match_idx, tok_dec_seq = _parse_decision_token(tok_raw)
    if rt.replay_mode:
        code = "REPLAY_MODE"
        if tok_match_idx is not None and tok_match_idx != rt.store.current_match.token_index:
            code = "STALE_DECISION"
        elif d_seq is not None and d_sess != rt.draft_store.state.draft_session_id:
            code = "STALE_DRAFT_PICK"
        return f"[{code}] 离线回放不推送或等待实时建议，请先切回实时模式。"
    if tok_raw and d_seq is None and tok_dec_seq is None:
        return (
            f"⚠️ **[INVALID_TOKEN] 无法解析的 decision_token: `{tok_raw}`**。\n"
            "已拒绝推送（未覆盖悬浮窗）。请直接复制快照标题中的 `M#-D#`（对局）或 `R#-P#-N#-S#`（轮抓），或留空调用 `get_game_state` / `get_draft_state` 获取最新令牌。"
        )

    # -0.5. Token 类型与 Badge 类型统一归一化交叉校验（复用 resolve_badge_style，彻底防止中文标签如“轮抓/选牌/调度”绕过校验！）
    _, _, badge_key = resolve_badge_style(badge)
    if tok_dec_seq is not None and badge_key == "DRAFT":
        return (
            f"⚠️ **[INVALID_TOKEN] 令牌与标签冲突：对局令牌 `{tok_raw}` 不能搭配轮抓标签 `{badge}` 使用**。\n"
            "已拒绝推送（未覆盖悬浮窗）。轮抓选牌请传 `R#-P#-N#-S#`，对局操作请使用 `SUGGEST`/`MULLIGAN`。"
        )
    if d_seq is not None and badge_key in ("SUGGEST", "MULLIGAN"):
        return (
            f"⚠️ **[INVALID_TOKEN] 令牌与标签冲突：轮抓令牌 `{tok_raw}` 不能搭配对局标签 `{badge}` 使用**。\n"
            "已拒绝推送（未覆盖悬浮窗）。轮抓选牌请使用 `badge='DRAFT'`。"
        )

    # 0. 轮抓 DraftToken 严格按“当前抓位状态优先”的全生命周期状态机校验：
    #    - 轮抓已完成 -> 丢弃并返回 40 张组牌视图
    #    - 无活跃轮抓（例如已 reset()）-> 丢弃并拒绝推送
    #    - 当前卡包尚未提交 + 令牌精确匹配 -> 放行正常推送
    #    - 当前卡包尚未提交 + 令牌不匹配（如 P1P1 过时但 P1P2 已到 / 跨场 / 旧格式 / 未来序号）-> 立刻返回当前最新卡包！
    #    - 当前卡包已经提交 -> 丢弃旧建议，标记当前已交付并静默等下一包！
    if d_seq is not None:
        ds = rt.draft_store.state
        if ds.completed and ds.picked_cards:
            rt.last_reported_draft_completion = (rt._draft_key(), ds.completion_seq)
            return (
                "⚠️ **[STALE_DRAFT_PICK] 轮抓已全部抓完**，已丢弃过期选牌推送，请按赛事规则输出构筑方案：\n\n"
                + rt.draft_formatter.format_deck_build_view(ds)
            )
        if not ds.active:
            rt.clear_overlay_thinking_if_stale()
            return (
                f"⚠️ **[STALE_DRAFT_PICK] 当前没有进行中的轮抓（令牌 `{tok_raw}` 已随状态重置/结束失效）**，"
                "已丢弃旧建议（未覆盖悬浮窗）。"
            )

        current_pending = ds.has_pending_pick()
        exact_match = (
            not is_legacy_draft_tok
            and d_sess == ds.draft_session_id
            and d_pack == ds.pack_number
            and d_pick == ds.pick_number
            and d_seq == ds.pick_seq
        )
        if not current_pending:
            # 当前最新卡包已被玩家自行提交，正等待下一包 -> 丢弃旧建议且标记当前已交付，静默等下一包
            rt.last_delivered_draft_pick = (rt._draft_key(), ds.pick_seq)
            rt.clear_overlay_thinking_if_stale()
            next_ev = _wait_for_next_event(
                rt,
                timeout_sec=timeout_sec,
                after_decision_seq=None,
                verbosity=verbosity,
                skip_noise=skip_noise,
                include_prethink=include_prethink,
                filter_level=filter_level,
            )
            return (
                f"_（P{ds.pack_number}P{ds.pick_number} 玩家已自行提交选牌，已自动丢弃过期建议并等待下一包）_\n\n"
                + next_ev
            )
        if not exact_match:
            # 重要：玩家已选完旧包且新包（如 P1P2）已经到达，或令牌跨场/格式无效 -> 绝不吞新包，立刻返回最新卡包！
            rt.last_delivered_draft_pick = (rt._draft_key(), ds.pick_seq)
            reason_detail = (
                "旧格式令牌缺少轮抓会话号 R#，请使用完整 DraftToken"
                if is_legacy_draft_tok
                else f"令牌 {tok_raw} 与当前 R{ds.draft_session_id}-P{ds.pack_number}-N{ds.pick_number}-S{ds.pick_seq} 不匹配"
            )
            rt.notify_overlay_thinking(
                f"🃏 已同步至 R{ds.draft_session_id}-P{ds.pack_number}P{ds.pick_number}..."
            )
            return (
                f"⚠️ **[STALE_DRAFT_PICK] 轮抓建议已拦截（{reason_detail}）**。\n"
                "已丢弃过期/无效推送（未覆盖悬浮窗），请直接看下方最新卡包：\n\n"
                + rt.draft_formatter.format_draft_pick(
                    ds,
                    primer_loaded=((ds.expansion, ds.event_format) in rt.loaded_primer_expansions),
                    loaded_oracle_grps=rt.loaded_draft_oracle_grps,
                )
            )

    # 解析对局短令牌 (M#-D#)
    check_seq = (
        tok_dec_seq
        if tok_dec_seq is not None
        else (expected_decision_seq if expected_decision_seq is not None else after_decision_seq)
    )
    m = rt.store.current_match
    cur_mk = rt._match_key()
    is_game_advice = tok_dec_seq is not None or badge_key not in (
        "INFO",
        "WIN",
        "CHAT",
        "DRAFT",
        "PRETHINK",
    )

    if tok_dec_seq is not None and m.room_state not in ("Playing", "Completed"):
        return "⚠️ **[STALE_DECISION] 当前没有进行中的对局，已丢弃旧建议。**"

    # 1. 对局已结束 -> 丢弃过期出招建议，直接交付终局事件
    if is_game_advice and check_seq is not None and m.room_state == "Completed":
        return (
            "⚠️ **[STALE_DECISION] 对局已结束**，已丢弃过期操作建议并直接汇报终局：\n\n"
            + _wait_for_next_event(
                rt,
                timeout_sec=timeout_sec,
                after_decision_seq=None,
                verbosity=verbosity,
                skip_noise=skip_noise,
                include_prethink=include_prethink,
                filter_level=filter_level,
            )
        )

    # 2. 跨局过期检测优先于同局未来序号检测（防止旧局 D35 在新局 D1 被误报成未来序号！）
    cross_match_stale = False
    stale_reason = ""
    if is_game_advice and m.room_state == "Playing":
        if tok_match_idx is not None and m.token_index != tok_match_idx:
            cross_match_stale = True
            stale_reason = f"对局 #{tok_match_idx} 的令牌已失效，当前令牌为 M{m.token_index}"
        elif (
            tok_match_idx is None
            and check_seq is not None
            and rt.last_delivered_decision[0]
            and rt.last_delivered_decision[0] != cur_mk
        ):
            cross_match_stale = True
            stale_reason = (
                f"AI 思考期间已切换至全新对局 #{m.match_index}（旧局序号 #{check_seq} 已失效）"
            )

    if cross_match_stale:
        if m.pending_decision is not None:
            rt.last_delivered_decision = (cur_mk, m.pending_decision.seq)
            rt.notify_overlay_thinking("⚡ 已切换新对局，正在分析新局首拍...")
            return (
                f"⚠️ **[STALE_DECISION] 跨局过期建议已拦截（{stale_reason}）**。\n"
                "已自动丢弃旧建议（未覆盖悬浮窗），请直接针对下方新对局盘面决策：\n\n"
                + rt.build_snapshot_with_oracles(
                    verbosity=verbosity,
                    include_new_oracles=True,
                    allow_delta=False,
                )
            )
        return (
            f"⚠️ **[STALE_DECISION] 跨局过期建议已拦截（{stale_reason}）**。\n"
            "已自动丢弃旧建议，正在监听新对局首拍：\n\n"
            + _wait_for_next_event(
                rt,
                timeout_sec=timeout_sec,
                after_decision_seq=None,
                verbosity=verbosity,
                skip_noise=skip_noise,
                include_prethink=include_prethink,
                filter_level=filter_level,
            )
        )

    # 2.5. 同局未来序号防护：确认处于同一对局后，若传入序号大于当前最大 decision_seq -> 直接拒绝，绝不污染等待基线！
    if (
        is_game_advice
        and check_seq is not None
        and m.room_state == "Playing"
        and check_seq > m.decision_seq
    ):
        return (
            f"⚠️ **[INVALID_TOKEN] 未来决策序号 `{check_seq}` 超出当前对局进度（当前仅到 Decision#{m.decision_seq}）**。\n"
            "已拒绝推送（未覆盖悬浮窗且未污染等待基线），请先核对当前盘面：\n\n"
            + rt.build_snapshot_with_oracles(
                verbosity=verbosity,
                include_new_oracles=False,
                auto_attach_deck_brief=False,
            )
        )

    # 3. 同局已推进至更新决策 -> 彻底解耦 Stale Guard 与 Decision Filter：
    #    只要原决策已失效，无条件丢弃旧建议绝不推送！再独立判定新决策是否值得立刻唤醒 AI 还是静默继续等待！
    if (
        is_game_advice
        and check_seq is not None
        and m.room_state == "Playing"
        and m.pending_decision is not None
        and m.pending_decision.seq > check_seq
    ):
        new_dec = m.pending_decision
        rt.last_delivered_decision = (cur_mk, new_dec.seq)
        if not skip_noise or rt.classifier.classify(m, new_dec, filter_level=filter_level).keep:
            rt.notify_overlay_thinking("⚡ 盘面已推进，正在重新分析最新一拍...")
            return (
                f"⚠️ **[STALE_DECISION] 建议已过期（你的建议针对 Decision#{check_seq}，但玩家已操作推进至 Decision#{new_dec.seq}）**。\n"
                "已自动丢弃过期推送（未覆盖悬浮窗），请直接针对下方最新盘面重新决策：\n\n"
                + rt.build_snapshot_with_oracles(
                    verbosity=verbosity,
                    include_new_oracles=True,
                    allow_delta=True,
                )
            )
        # 新决策本身属于噪音（如仅剩 Pass），旧建议同样已失效故绝不推送，静默继续等下一个重要决策！
        rt.filtered_noise_count += 1
        rt.clear_overlay_thinking_if_stale()
        next_ev = _wait_for_next_event(
            rt,
            timeout_sec=timeout_sec,
            after_decision_seq=new_dec.seq,
            baseline_match=cur_mk,
            verbosity=verbosity,
            skip_noise=skip_noise,
            include_prethink=include_prethink,
            filter_level=filter_level,
        )
        return (
            f"_（Decision#{check_seq} 已过期且当前 Decision#{new_dec.seq} 为噪音，已丢弃旧建议并继续监听）_\n\n"
            + next_ev
        )

    # 4. 同局玩家已自行操作完毕、当前 pending_decision=None（正在等待对手/结算）-> 丢弃旧建议，静默继续监听下一拍！
    if (
        is_game_advice
        and check_seq is not None
        and m.room_state == "Playing"
        and m.pending_decision is None
        and m.decision_seq >= check_seq
    ):
        rt.clear_overlay_thinking_if_stale()
        next_ev = _wait_for_next_event(
            rt,
            timeout_sec=timeout_sec,
            after_decision_seq=max(check_seq, m.decision_seq),
            baseline_match=cur_mk,
            verbosity=verbosity,
            skip_noise=skip_noise,
            include_prethink=include_prethink,
            filter_level=filter_level,
        )
        return (
            f"_（Decision#{check_seq} 玩家已自行操作完毕，已自动丢弃过期建议并继续监听）_\n\n"
            + next_ev
        )

    pushed = rt.overlay.push_message(
        action=action,
        warning=warning,
        reason=reason,
        badge=badge,
        meta=rt.format_overlay_meta(),
    )
    rt._overlay_thinking_active = False
    shorthand_warn = _check_overlay_shorthand_warning(action, warning, reason)
    push_note = (
        f"_✓ 已同步至置顶悬浮窗 [{badge}]_{shorthand_warn}\n\n"
        if pushed
        else f"_（悬浮窗未开启，仅文字输出）_{shorthand_warn}\n\n"
    )
    # 等待下一拍的基线严格以服务端已确认的决策进度为准（受 m.decision_seq 上限钳位，绝不信任模型传入的越界序号！）
    raw_after = after_decision_seq if tok_dec_seq is None else tok_dec_seq
    safe_after = (
        min(raw_after, m.decision_seq)
        if (raw_after is not None and m.room_state == "Playing")
        else raw_after
    )
    next_event = _wait_for_next_event(
        rt,
        timeout_sec=timeout_sec,
        after_decision_seq=safe_after,
        baseline_match=cur_mk,
        verbosity=verbosity,
        skip_noise=skip_noise,
        include_prethink=include_prethink,
        filter_level=filter_level,
    )
    return push_note + next_event


@mcp.tool()
def get_card_oracle(grp_ids: list[int]) -> str:
    """按 grpId 列表批量查询卡牌的完整中英文名称、费用、类别、攻防、英文 Oracle Text 与涉及关键字官方规则。"""
    rt = get_runtime()
    lines: list[str] = []
    seen: set[int] = set()
    all_abilities: list[str] = []
    for gid in grp_ids[:25]:
        gid_int = int(gid)
        if gid_int in seen:
            continue
        seen.add(gid_int)
        card = rt.card_db.get_card(gid_int)
        if not card:
            lines.append(f"- **grpId:{gid_int}**: 未在本地卡牌库中找到")
            continue
        pt = f" | {card.power}/{card.toughness}" if (card.power or card.toughness) else ""
        lines.append(f"### {card.display_name} {card.mana_cost} (grpId:{card.grp_id})")
        lines.append(f"- 类别: {card.type_line}{pt} | 系列: {card.expansion}")
        if card.oracle_text_en:
            lines.append("- Oracle Text (EN):")
            for ab in card.abilities_en:
                lines.append(f"  - {ab}")
                all_abilities.append(ab)
        else:
            lines.append("- Oracle Text (EN): (无规则文本)")
        if note := rt.formatter.rulings.lookup(card.name_en).note:
            lines.append(f"- 本地注释（供核对） {note}")
        if card.linked_face_grp_ids:
            lines.append(f"- 关联面 grpIds: {list(card.linked_face_grp_ids)}")

    kw_entries = rt.card_db.glossary.extract_from_abilities(all_abilities)
    if kw_entries:
        lines.append("")
        lines.append("### 涉及机制关键字官方规则注解")
        for k_name, k_rule in kw_entries:
            lines.append(f"- **{k_name}**: {k_rule}")

    return "\n".join(lines) if lines else "请提供至少一个有效的 grpId。"


@mcp.tool()
def get_deck_odds(query: str = "", draws: int = 1) -> str:
    """查询己方剩余牌库分布、地/咒语比例、抽到特定卡牌的超几何概率，以及对手已曝光牌表。"""
    rt = get_runtime()
    rt.sync_live()
    m = rt.store.current_match
    if m.sideboard_request is not None or m.game_number < max(m.swaps, default=1):
        return "局间换备中，下一局开始后再计算抽牌概率。"
    return rt.formatter.format_deck_odds(
        rt.store.current_match,
        query=query.strip() or None,
        draws=max(1, min(draws, 15)),
    )


@mcp.tool()
def get_match_history(
    last_n_turns: int = 3,
    start_turn: int | None = None,
    end_turn: int | None = None,
    before_event: int | None = None,
    limit: int = 80,
    game_number: int | None = None,
) -> str:
    """获取当前对局的关键战报，返回实际覆盖范围和更早记录的分页游标。

    参数：last_n_turns 为默认回合跨度；start_turn、end_turn 可指定包含端点的范围。
    before_event 返回该事件序号之前的记录；分页时沿用相同回合范围，游标仅适用于当前对局。
    game_number 指定本场 BO3 的小局，默认当前局。
    limit 为每页条数，限制在 1～200。非法回合范围或游标返回中文说明，不改变运行状态。
    """
    rt = get_runtime()
    rt.sync_live()
    m = rt.store.current_match
    number = m.game_number if game_number is None else game_number
    game = m.games.get(number) or (m.record() if number == m.game_number else None)
    if not game:
        return "未找到指定小局。"
    if not game.history:
        return "当前对局尚无战报历史。"
    cur_turn = game.turn
    min_turn = start_turn if start_turn is not None else max(0, cur_turn - max(1, last_n_turns) + 1)
    max_turn = end_turn if end_turn is not None else cur_turn
    if min_turn < 0 or max_turn < min_turn:
        return "战报回合范围无效：起始回合须非负，结束回合不得早于起始回合。"
    if before_event is not None and before_event <= 0:
        return "战报分页游标须大于 0。"
    limit = max(1, min(limit, 200))
    indexed = [(h.seq or index, h) for index, h in enumerate(game.history, 1)]
    filtered = [
        (seq, h)
        for seq, h in indexed
        if min_turn <= h.turn <= max_turn and (before_event is None or seq < before_event)
    ]
    page = filtered[-limit:]
    lines = [f"## 对局 #{m.match_index} 战报 | 请求回合 T{min_turn}～T{max_turn}"]
    if m.best_of_three:
        lines[0] += f" · G{number}"
    if indexed[0][0] > 1:
        lines.append("- 本场战报仅保留最近 500 条，更早内容可通过离线回放定位。")
    if not page:
        lines.append("该范围内没有更早的已保留记录。")
        return "\n".join(lines)
    lines.append(f"- 实际显示 T{page[0][1].turn}～T{page[-1][1].turn}，本页 {len(page)} 条。")
    remaining = len(filtered) - len(page)
    if remaining:
        lines.append(
            f"- 更早还有 {remaining} 条：沿用 start_turn={min_turn}、end_turn={max_turn}，"
            f"传入 before_event={page[0][0]}、limit={limit} 继续读取。"
        )
    else:
        lines.append("- 已显示该范围内最早的已保留记录。")
    lines.append("")
    for _, h in page:
        lines.append(f"- [T{h.turn} {h.phase}] {h.summary}")
    return "\n".join(lines)


@mcp.tool()
def load_replay_log(
    log_path: str = "",
    match_index: int = 0,
    stop_at_decision: int = 0,
) -> str:
    """加载指定历史日志，省略路径时沿用当前回放或实时日志。

    match_index 为日志内局号，单独指定时停在该局末尾。stop_at_decision 指定决策点，
    未给局号时定位第一个匹配的决策。两者均为 0 时列出整份日志的对局摘要。
    """
    rt = get_runtime()
    return rt.load_replay(
        log_path=log_path.strip() or None,
        target_match_index=match_index if match_index > 0 else None,
        stop_at_decision=stop_at_decision if stop_at_decision > 0 else None,
    )


@mcp.tool()
def switch_to_live_mode(log_path: str = "") -> str:
    """从离线回放模式切换回实时监听模式（自动追踪 Player.log / UTC_Log）。"""
    rt = get_runtime()
    return rt.switch_to_live(log_path=log_path.strip() or None)


def main() -> None:
    """MCP Server 命令行入口（默认使用 stdio 传输）。"""
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
