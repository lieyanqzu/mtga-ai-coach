"""MTGA GRE 权威对局状态机模块（负责 Full/Diff 合并、牌库追踪、决策捕获与战报记录）。"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from mtga_coach.card_db import CardDatabase

# 需要玩家做出交互决策的 GRE 消息类型集合
SIDEBOARD_REQ = "GREMessageType_SubmitDeckReq"
DECISION_MESSAGE_TYPES = {
    SIDEBOARD_REQ,
    "GREMessageType_ActionsAvailableReq",
    "GREMessageType_DeclareAttackersReq",
    "GREMessageType_DeclareBlockersReq",
    "GREMessageType_SelectTargetsReq",
    "GREMessageType_SelectNReq",
    "GREMessageType_MulliganReq",
    "GREMessageType_PayCostsReq",
    "GREMessageType_OrderReq",
    "GREMessageType_OptionalActionMessage",
    "GREMessageType_ChooseStartingPlayerReq",
    "GREMessageType_AssignDamageReq",
    "GREMessageType_SelectFromGroupsReq",
    "GREMessageType_SearchFromGroupsReq",
    "GREMessageType_GroupReq",
    "GREMessageType_DistributionReq",
    "GREMessageType_SelectCountersReq",
    "GREMessageType_CastingTimeOptionsReq",
    "GREMessageType_OrderCombatDamageReq",
}


def _extract_int_val(val: Any) -> int | None:
    """兼容提取 GRE 中的整数值（纯 int、数字字符串或 {'value': int} 包装对象）。"""
    if isinstance(val, dict):
        val = val.get("value")
    if val is None or isinstance(val, bool):
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


# GRE 永久物上可能挂载动态异能列表的字段集合（真实 Player.log 权威字段为 uniqueAbilities，同时兼容 abilities / abilityIds）
ABILITY_LIST_KEYS: tuple[str, ...] = ("uniqueAbilities", "abilities", "abilityIds")


def extract_ability_id(item: Any) -> int | None:
    """统一解析 GRE 动态异能条目（兼容纯整数、{'grpId': N}、{'value': N}、{'abilityId': N}）。"""
    if isinstance(item, dict):
        val = item.get("grpId")
        if val is None:
            val = item.get("value")
        if val is None:
            val = item.get("abilityId")
    else:
        val = item
    if val is None or isinstance(val, bool):
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def extract_object_ability_ids(obj: dict[str, Any]) -> tuple[int, ...]:
    """提取永久物上挂载的全部动态异能 ID（统一遍历 ABILITY_LIST_KEYS 并排序去重）。"""
    out: set[int] = set()
    for key in ABILITY_LIST_KEYS:
        raw = obj.get(key)
        if isinstance(raw, list):
            for item in raw:
                aid = extract_ability_id(item)
                if aid is not None:
                    out.add(aid)
    return tuple(sorted(out))


@dataclass
class PendingDecision:
    """当前等待玩家处理的 GRE 决策请求。"""

    seq: int
    msg_id: int
    game_state_id: int
    msg_type: str
    system_seat_ids: list[int]
    raw_message: dict[str, Any]
    turn_number: int
    phase: str
    step: str
    game_number: int = 1


@dataclass
class HistoryEntry:
    """单条浓缩的对局历史战报。"""

    turn: int
    phase: str
    summary: str
    seq: int = 0


@dataclass
class MatchSummary:
    """已完成或进行中的对局摘要（用于多局复盘索引）。"""

    match_index: int
    match_id: str
    event_id: str
    players: dict[int, str]
    status: str
    decision_count: int
    final_turn: int


@dataclass
class GameRecord:
    """小局独立战报和公开信息，保留当局生效牌表。"""

    number: int
    main: Counter[int]
    side: Counter[int]
    revealed: Counter[int]
    history: list[HistoryEntry]
    turn: int
    started: int | None
    mulligans: int


@dataclass
class Swap:
    """确认后的实际换备，目标局号作为索引。"""

    added: Counter[int]
    removed: Counter[int]
    matched: bool | None
    verified: bool = True


@dataclass
class MatchState:
    """单场 MTGA 对局的完整内存状态。"""

    match_index: int = 0
    match_id: str = ""
    event_id: str = ""
    room_state: str = "Idle"
    match_result_text: str = ""
    local_seat_id: int | None = None
    player_names: dict[int, str] = field(default_factory=dict)

    # 套牌信息（来自 ConnectResp）
    initial_deck: Counter[int] = field(default_factory=Counter)
    sideboard: Counter[int] = field(default_factory=Counter)
    commanders: list[int] = field(default_factory=list)

    registered_deck: Counter[int] = field(default_factory=Counter)
    registered_sideboard: Counter[int] = field(default_factory=Counter)
    game_number: int = 1
    games: dict[int, GameRecord] = field(default_factory=dict)
    results: dict[int, str] = field(default_factory=dict)
    swaps: dict[int, Swap] = field(default_factory=dict)
    sideboard_request: int | None = None
    submitted: tuple[Counter[int], Counter[int]] | None = None
    suggested: Counter[int] | None = None
    best_of_three: bool = False
    my_team: int | None = None
    started: int | None = None
    mulligans: int = 0
    peak_revealed: Counter[int] = field(default_factory=Counter)
    matchup: str = ""
    predictions: list[str] = field(default_factory=list)

    @property
    def game_key(self) -> str:
        """为预思考、去重和增量快照提供小局隔离键。"""
        return (
            self.session_key if self.game_number == 1 else f"{self.session_key}/G{self.game_number}"
        )

    @property
    def score(self) -> str:
        """按小局编号去重后计算我方与对手胜场。"""
        return (
            f"{list(self.results.values()).count('胜')}–{list(self.results.values()).count('负')}"
        )

    @property
    def series_label(self) -> str:
        """换备时指向目标局，普通对局沿用当前局号。"""
        target = max(
            self.game_number + int(self.sideboard_request is not None), max(self.swaps, default=1)
        )
        return f"BO3 · G{target} · {self.score}" if self.best_of_three else ""

    def record(self) -> GameRecord:
        """取得当前小局快照，归档后各容器不再原地修改。"""
        return GameRecord(
            self.game_number,
            self.initial_deck,
            self.sideboard,
            self.peak_revealed | self.get_opponent_revealed_cards(),
            self.history,
            int(self.turn_info.get("turnNumber", 0)),
            self.started,
            self.mulligans,
        )

    def update_results(self, results: list[dict[str, Any]]) -> None:
        """按 GRE 的累计小局结果更新比分，忽略整场胜负条目。"""
        team = self.my_team or self.players.get(self.local_seat_id, {}).get("teamId")
        rows = [r for r in results if r.get("scope") == "MatchScope_Game"]
        for i, row in enumerate(rows, 1):
            winner = row.get("winningTeamId")
            number = int(row.get("gameNumber") or i)
            if row.get("result") == "ResultType_Draw":
                self.results[number] = "平"
            elif team and winner:
                self.results[number] = "胜" if int(winner) == int(team) else "负"

    # 核心 GRE 盘面状态
    game_state_id: int = 0
    game_info: dict[str, Any] = field(default_factory=dict)
    turn_info: dict[str, Any] = field(default_factory=dict)
    players: dict[int, dict[str, Any]] = field(default_factory=dict)
    zones: dict[int, dict[str, Any]] = field(default_factory=dict)
    game_objects: dict[int, dict[str, Any]] = field(default_factory=dict)
    timers: dict[int, dict[str, Any]] = field(default_factory=dict)
    persistent_annotations: dict[int, dict[str, Any]] = field(default_factory=dict)
    # 实时指示物账本（消费瞬时 CounterAdded/CounterRemoved，涵盖 Charge/Lore/Time/Stun/Shield/+1/+1 等）
    object_counters: dict[int, dict[int, int]] = field(default_factory=dict)
    # 永久物选定状态（生物类别、地类别或牌名）
    object_choices: dict[int, str] = field(default_factory=dict)

    # 历史对象档案（防止离场删除后无法翻译目标/战报中的 instanceId）
    instance_archive: dict[int, dict[str, Any]] = field(default_factory=dict)

    # 对手已曝光的卡牌（记录 instanceId -> grpId 避免同一张牌重复计数）
    opponent_seen_instances: dict[int, int] = field(default_factory=dict)
    # 己方历史见过的卡牌（含已被洗回/放逐等，用于辅助参考）
    local_seen_instances: dict[int, int] = field(default_factory=dict)

    # 当前待决策请求与统计
    pending_decision: PendingDecision | None = None
    decision_seq: int = 0
    decision_history: list[PendingDecision] = field(default_factory=list)
    history: list[HistoryEntry] = field(default_factory=list)
    history_seq: int = 0
    gre_message_count: int = 0
    session_id: int = 0

    @property
    def session_key(self) -> str:
        """以本地场次编号隔离决策，晚到的房间标识不改变已分配的身份。"""
        if self.session_id:
            return f"session:{self.session_id}"
        return self.match_id or f"match#{self.match_index}"

    @property
    def token_index(self) -> int:
        """返回本进程内跨日志唯一的对局编号，兼容手动构建的盘面。"""
        return self.session_id or self.match_index

    def opponent_seat_id(self) -> int | None:
        """返回对手座位号（双人对局场景）。"""
        if self.local_seat_id is None:
            return None
        for seat in sorted(self.players.keys() or self.player_names.keys()):
            if seat != self.local_seat_id:
                return seat
        return 2 if self.local_seat_id == 1 else 1

    def get_zone_by_type(
        self, zone_type: str, owner_seat_id: int | None = None
    ) -> dict[str, Any] | None:
        """按区域类型和归属座位查找区域对象。"""
        for z in self.zones.values():
            if z.get("type") != zone_type:
                continue
            if owner_seat_id is not None and z.get("ownerSeatId") != owner_seat_id:
                continue
            return z
        return None

    def get_zone_objects(
        self, zone_type: str, owner_seat_id: int | None = None
    ) -> list[dict[str, Any]]:
        """按区域顺序返回指定区域内的全部 GameObject 列表。"""
        zone = self.get_zone_by_type(zone_type, owner_seat_id)
        if not zone:
            return []
        result: list[dict[str, Any]] = []
        for iid in zone.get("objectInstanceIds", []):
            obj = self.game_objects.get(iid)
            if obj is not None:
                result.append(obj)
        return result

    def get_battlefield_objects(self, controller_seat_id: int) -> list[dict[str, Any]]:
        """返回指定控制者在战场上的全部永久物。"""
        bf_zone = self.get_zone_by_type("ZoneType_Battlefield")
        if not bf_zone:
            return []
        objs: list[dict[str, Any]] = []
        for iid in bf_zone.get("objectInstanceIds", []):
            obj = self.game_objects.get(iid)
            if obj and obj.get("controllerSeatId") == controller_seat_id:
                objs.append(obj)
        return objs

    def get_remaining_deck(self) -> tuple[Counter[int], int]:
        """推算己方牌库剩余卡牌分布。

        算法说明：
        基于 ConnectResp 提供的初始套牌，扣除当前所有非牌库公开/私有区域
        （手牌、战场、坟场、放逐、堆叠、揭示区、指挥官区）中属于我方原牌的实例。
        这种方式天然免疫调度（Mulligan）放回牌库底、洗回牌库等区域迁移导致的误差。

        返回:
            (remaining_counter, library_zone_count):
            remaining_counter 为各 grpId 剩余张数；
            library_zone_count 为 GRE 报告的牌库精确张数（可用于校验守恒）。
        """
        my_seat = self.local_seat_id
        lib_zone = self.get_zone_by_type("ZoneType_Library", my_seat) if my_seat else None
        lib_count = len(lib_zone.get("objectInstanceIds", [])) if lib_zone else 0

        if not self.initial_deck or my_seat is None:
            return Counter(), lib_count

        remaining = Counter(self.initial_deck)
        counted_ids: set[int] = set()

        non_library_zone_types = {
            "ZoneType_Hand",
            "ZoneType_Battlefield",
            "ZoneType_Graveyard",
            "ZoneType_Exile",
            "ZoneType_Stack",
            "ZoneType_Revealed",
            "ZoneType_Command",
        }

        for z in self.zones.values():
            if z.get("type") not in non_library_zone_types:
                continue
            for iid in z.get("objectInstanceIds", []):
                if iid in counted_ids:
                    continue
                obj = self.game_objects.get(iid)
                if not obj:
                    continue
                if obj.get("ownerSeatId") != my_seat:
                    continue
                # 排除衍生物、异能对象与复制品
                if obj.get("type") not in (
                    "GameObjectType_Card",
                    "GameObjectType_SplitCard",
                    "GameObjectType_MDFCBack",
                ):
                    continue
                if obj.get("isCopy"):
                    continue
                grp_id = obj.get("grpId")
                if not grp_id:
                    continue
                counted_ids.add(iid)
                if remaining.get(grp_id, 0) > 0:
                    remaining[grp_id] -= 1
                    if remaining[grp_id] == 0:
                        del remaining[grp_id]

        return remaining, lib_count

    def get_opponent_revealed_cards(self) -> Counter[int]:
        """统计对手本局迄今为止已曝光的卡牌及最小已知张数。"""
        opp_seat = self.opponent_seat_id()
        if opp_seat is None:
            return Counter()

        # 以当前公开区域中对手的非衍生物实卡 + 历史见过的最大同 grpId 数量做稳健估计
        current_counts: Counter[int] = Counter()
        counted: set[int] = set()
        for z in self.zones.values():
            if z.get("type") in ("ZoneType_Library", "ZoneType_Limbo", "ZoneType_Sideboard"):
                continue
            for iid in z.get("objectInstanceIds", []):
                obj = self.game_objects.get(iid)
                if not obj:
                    continue
                if (
                    iid in counted
                    or obj.get("visibility", "Visibility_Public") != "Visibility_Public"
                ):
                    continue
                counted.add(iid)
                if obj.get("ownerSeatId") != opp_seat:
                    continue
                if obj.get("type") != "GameObjectType_Card" or obj.get("isCopy"):
                    continue
                grp_id = obj.get("grpId")
                if grp_id:
                    current_counts[grp_id] += 1

        # 补充曾经见过但可能被洗回牌库的牌（至少知道对手带了 1 张）
        for grp_id in set(self.opponent_seen_instances.values()):
            if current_counts[grp_id] == 0:
                current_counts[grp_id] = 1

        return current_counts

    def get_object_counters(self, instance_id: int) -> dict[int, int]:
        """返回指定永久物当前的实时指示物数量（优先使用瞬时事件精确账本，兼容持久注释兜底）。"""
        live = self.object_counters.get(instance_id)
        if live:
            return {k: v for k, v in live.items() if v > 0}

        counters: dict[int, int] = {}
        for ann in self.persistent_annotations.values():
            types = ann.get("type", [])
            if "AnnotationType_CounterAdded" not in types:
                continue
            if instance_id not in ann.get("affectedIds", []):
                continue
            ctype = None
            amount = 1
            for d in ann.get("details", []):
                key = d.get("key")
                vals = d.get("valueInt32", [])
                if key == "counter_type" and vals:
                    ctype = int(vals[0])
                elif key in ("transaction_amount", "counter_count") and vals:
                    amount = int(vals[0])
            if ctype is not None:
                counters[ctype] = counters.get(ctype, 0) + amount
        return counters

    def get_object_choice(self, instance_id: int) -> str:
        """返回指定永久物的选定标签（如所选生物类别、选定地类或选定牌名）。"""
        return self.object_choices.get(instance_id, "")

    def get_attachments_for(self, instance_id: int) -> list[int]:
        """返回当前结附/佩带到指定永久物上的其他对象 instanceId 列表。"""
        attached: list[int] = []
        for ann in self.persistent_annotations.values():
            if "AnnotationType_AttachmentCreated" in ann.get("type", []):
                if instance_id in ann.get("affectedIds", []):
                    src = ann.get("affectorId")
                    if src and src in self.game_objects:
                        attached.append(int(src))
        return attached


class MatchStateStore:
    """管理所有对局的生命周期，实时消费日志事件并维护当前权威状态。"""

    def __init__(self, card_db: CardDatabase) -> None:
        """初始化对局状态仓库。"""
        self.card_db = card_db
        self.current_match: MatchState = MatchState()
        self.completed_matches: list[MatchState] = []
        self.total_events_processed: int = 0
        self._match_counter: int = 0
        self._pending_cast: tuple[int, int, dict, dict, list[HistoryEntry]] | None = None
        self._cancel_state_id: int | None = None
        self._session_counter = 0  # reset 只重置日志内局号，保留令牌序号

    def new_replay_store(self) -> MatchStateStore:
        """创建独立回放仓库，保留已分配的会话编号。"""
        store = MatchStateStore(self.card_db)
        store._session_counter = self._session_counter
        return store

    def reset(self) -> None:
        """清空全部历史与当前对局状态。"""
        self._pending_cast = None
        self._cancel_state_id = None
        self.current_match = MatchState()
        self.completed_matches.clear()
        self.total_events_processed = 0
        self._match_counter = 0

    def _start_new_match(self, match_id: str, event_id: str) -> None:
        """归档旧对局并初始化新对局容器。"""
        if (
            self.current_match.match_index > 0
            or self.current_match.match_id
            or self.current_match.gre_message_count > 0
        ):
            self.completed_matches.append(self.current_match)
        self._pending_cast = None
        self._cancel_state_id = None
        self._match_counter += 1
        self._session_counter += 1
        self.current_match = MatchState(
            session_id=self._session_counter,
            match_index=self._match_counter,
            match_id=match_id,
            event_id=event_id,
            room_state="Playing",
        )

    def ingest_event(
        self,
        payload: dict[str, Any],
        *,
        stop_at_decision: int | None = None,
        target_match_index: int | None = None,
    ) -> None:
        """消费单条结构化日志 JSON 事件并驱动状态机前进。"""
        self.total_events_processed += 1

        if "cancelActionStateId" in payload:
            if payload["cancelActionStateId"] == self.current_match.game_state_id:
                self._cancel_state_id = self.current_match.game_state_id
                self.current_match.pending_decision = None
            return

        if "submittedDeck" in payload:
            m = self.current_match
            if (
                m.sideboard_request is not None
                and payload.get("respId") in (None, m.sideboard_request)
                and (
                    payload.get("gameStateId") is None
                    or not m.pending_decision
                    or not m.pending_decision.game_state_id
                    or payload["gameStateId"] == m.pending_decision.game_state_id
                )
            ):
                deck = payload["submittedDeck"]
                main, side = Counter(deck["deckCards"]), Counter(deck.get("sideboardCards", []))
                m.submitted = (
                    (main, side)
                    if not m.registered_deck
                    or main + side == m.registered_deck + m.registered_sideboard
                    else None
                )
                if m.pending_decision and m.pending_decision.msg_type == SIDEBOARD_REQ:
                    m.pending_decision = None
            return
        if "matchGameRoomStateChangedEvent" in payload:
            self._handle_room_event(payload["matchGameRoomStateChangedEvent"])

        if "greToClientEvent" in payload:
            self._handle_gre_event(
                payload["greToClientEvent"], stop_at_decision, target_match_index
            )

    def _handle_room_event(self, event: dict[str, Any]) -> None:
        """处理房间状态变更事件（识别新对局开始、玩家昵称、赛制与对局结束）。"""
        room_info = event.get("gameRoomInfo") or {}
        config = room_info.get("gameRoomConfig") or {}
        state_type = room_info.get("stateType", "")
        match_id = config.get("matchId") or ""

        reserved = config.get("reservedPlayers") or room_info.get("players") or []
        event_id = ""
        names: dict[int, str] = {}
        for p in reserved:
            seat = p.get("systemSeatId")
            name = p.get("playerName")
            if seat and name:
                names[int(seat)] = str(name)
            if p.get("eventId") and not event_id:
                event_id = str(p["eventId"])

        if match_id and self.current_match.match_id and match_id != self.current_match.match_id:
            if state_type == "MatchGameRoomStateType_MatchCompleted":
                return  # 上一局迟到的终局事件不能结束新局

        if state_type == "MatchGameRoomStateType_Playing":
            if match_id and match_id != self.current_match.match_id:
                # 若当前局刚由早到的 ConnectResp 创建（尚无 match_id），直接绑定而非重建
                if (
                    not self.current_match.match_id
                    and self.current_match.match_index > 0
                    and self.current_match.room_state != "Completed"
                ):
                    self.current_match.match_id = match_id
                else:
                    self._start_new_match(match_id=match_id, event_id=event_id)
            if names:
                self.current_match.player_names.update(names)
            if event_id:
                self.current_match.event_id = event_id
            if (
                "traditional" in event_id.lower()
                or "bo3" in event_id.lower()
                or config.get("matchWinCondition") == "MatchWinCondition_Best2of3"
            ):
                self.current_match.best_of_three = True
            self.current_match.room_state = "Playing"
        elif state_type == "MatchGameRoomStateType_MatchCompleted":
            self.current_match.room_state = "Completed"
            self.current_match.pending_decision = None
            final_result = room_info.get("finalMatchResult") or {}
            results = final_result.get("resultList") or []
            self.current_match.update_results(results)
            self.current_match.sideboard_request = None
            self.current_match.submitted = self.current_match.suggested = None
            for r in results:
                if r.get("scope") == "MatchScope_Match":
                    win_team = r.get("winningTeamId")
                    my_team = self.current_match.my_team
                    if not my_team and self.current_match.local_seat_id is not None:
                        my_team = self.current_match.players.get(
                            self.current_match.local_seat_id, {}
                        ).get("teamId")
                    if r.get("result") == "ResultType_Draw":
                        outcome = "平局"
                    elif my_team is not None and win_team is not None:
                        outcome = "我方获胜 🎉" if int(win_team) == int(my_team) else "对手获胜"
                    else:
                        outcome = f"胜方 Team {win_team}"
                    self.current_match.match_result_text = outcome
                    self._append_history(f"对局结束（{outcome}）")

    def _handle_gre_event(
        self,
        gre_event: dict[str, Any],
        stop_at_decision: int | None,
        target_match_index: int | None,
    ) -> None:
        """按序处理 GRE 下发的消息列表。"""
        messages = gre_event.get("greToClientMessages") or []
        for msg in messages:
            self._handle_single_gre_message(msg)
            if (
                stop_at_decision is not None
                and self.current_match.decision_seq == stop_at_decision
                and target_match_index in (None, self.current_match.match_index)
            ):
                break

    def _handle_single_gre_message(self, msg: dict[str, Any]) -> None:
        """处理单条 GRE 消息。"""
        msg_type = msg.get("type", "")
        # 先切局再记账，避免将新局的首个连接消息记到上一局或虚构的第 0 局。
        if msg_type == "GREMessageType_ConnectResp" and (
            self.current_match.room_state == "Completed" or self.current_match.match_index == 0
        ):
            self._start_new_match(match_id="", event_id="")
        m = self.current_match
        m.gre_message_count += 1
        seat_ids = [int(s) for s in msg.get("systemSeatIds", [])]

        # 单一接收座位即为本机玩家座位
        if len(seat_ids) == 1 and m.local_seat_id is None:
            m.local_seat_id = seat_ids[0]

        if msg_type == "GREMessageType_ConnectResp":
            self._handle_connect_resp(msg.get("connectResp") or {})
            return

        if msg_type in ("GREMessageType_GameStateMessage", "GREMessageType_QueuedGameStateMessage"):
            gsm = msg.get("gameStateMessage")
            if gsm:
                self._apply_game_state_message(gsm)
            return

        if msg_type == "GREMessageType_TimerStateMessage":
            tsm = msg.get("timerStateMessage") or {}
            for t in tsm.get("timers", []):
                tid = t.get("timerId")
                if tid is not None:
                    m.timers.setdefault(int(tid), {}).update(t)
            return

        if msg_type == "GREMessageType_SubmitDeckConfirmation":
            if m.sideboard_request is not None and (not seat_ids or m.local_seat_id in seat_ids):
                self._finish_sideboard()
            return
        if msg_type in DECISION_MESSAGE_TYPES:
            # 仅记录发给我方座位的决策请求
            if m.local_seat_id is None or not seat_ids or m.local_seat_id in seat_ids:
                if m.sideboard_request is not None and msg_type != SIDEBOARD_REQ:
                    return
                if msg_type == SIDEBOARD_REQ:
                    request = int(msg.get("msgId", 0))
                    if m.sideboard_request == request or m.game_number + 1 in m.swaps:
                        return
                    m.best_of_three = True
                    m.sideboard_request = request
                    m.submitted = m.suggested = None
                    deck = msg.get("submitDeckReq", {}).get("deck", {})
                    if deck.get("deckCards") and (not m.initial_deck or not m.registered_deck):
                        self._handle_connect_resp({"deckMessage": deck})
                m.decision_seq += 1
                decision = PendingDecision(
                    seq=m.decision_seq,
                    game_number=m.game_number,
                    msg_id=int(msg.get("msgId", 0)),
                    game_state_id=int(msg.get("gameStateId", m.game_state_id)),
                    msg_type=msg_type,
                    system_seat_ids=seat_ids,
                    raw_message=msg,
                    turn_number=int(m.turn_info.get("turnNumber", 0)),
                    phase=str(m.turn_info.get("phase", "")),
                    step=str(m.turn_info.get("step", "")),
                )
                m.pending_decision = decision
                m.decision_history.append(decision)

    def _handle_connect_resp(self, resp: dict[str, Any]) -> None:
        """解析 ConnectResp 中的初始主牌、备牌与指挥官列表。"""
        deck_msg = resp.get("deckMessage") or {}
        deck_cards = deck_msg.get("deckCards") or []
        sideboard_cards = deck_msg.get("sideboardCards") or []
        commander_cards = deck_msg.get("commanderCards") or []

        m = self.current_match
        if m.registered_deck and m.initial_deck and (m.game_number > 1 or m.swaps):
            return
        if deck_cards and not m.registered_deck:
            m.registered_deck = Counter(map(int, deck_cards))
            m.registered_sideboard = Counter(map(int, sideboard_cards))
        if deck_cards:
            self.current_match.initial_deck = Counter(int(c) for c in deck_cards)
        if sideboard_cards:
            self.current_match.sideboard = Counter(int(c) for c in sideboard_cards)
        if commander_cards:
            self.current_match.commanders = [int(c) for c in commander_cards]

    def _finish_sideboard(self, confirmed: bool = True) -> None:
        """冻结上一局，只有已确认且库存一致的提交才可用于后续概率。"""
        m = self.current_match
        m.games[m.game_number] = m.record()
        if confirmed and m.submitted:
            main, side = m.submitted
            matched = main == m.suggested if m.suggested is not None else None
            swap = Swap(main - m.initial_deck, m.initial_deck - main, matched)
            m.initial_deck, m.sideboard = main, side
        else:
            swap = Swap(Counter(), Counter(), None, False)
            m.initial_deck, m.sideboard = Counter(), Counter()
        m.swaps[m.game_number + 1] = swap
        m.sideboard_request = m.submitted = m.suggested = None
        if m.pending_decision and m.pending_decision.msg_type == SIDEBOARD_REQ:
            m.pending_decision = None

    def _next_game(self, number: int) -> None:
        """保留整场的决策流水号和情报，清空上一小局的可变状态。"""
        m = self.current_match
        if m.sideboard_request is not None:
            self._finish_sideboard(confirmed=False)
        if m.game_number not in m.games:
            m.games[m.game_number] = m.record()
        if number not in m.swaps and m.game_info.get("gameNumber"):
            # 丢失整段局间消息时不能把上一局的牌表当成本局事实。
            m.swaps[number] = Swap(Counter(), Counter(), None, False)
            m.initial_deck, m.sideboard = Counter(), Counter()
        m.game_number = number
        m.best_of_three = True
        self._cancel_state_id = self._pending_cast = None
        m.game_state_id = m.mulligans = 0
        m.started = None
        m.pending_decision = None
        m.history = []
        m.history_seq = 0
        m.peak_revealed = Counter()
        for data in (
            m.turn_info,
            m.players,
            m.zones,
            m.game_objects,
            m.timers,
            m.persistent_annotations,
            m.object_counters,
            m.object_choices,
            m.instance_archive,
            m.opponent_seen_instances,
            m.local_seen_instances,
        ):
            data.clear()
        m.game_info = {
            k: v
            for k, v in m.game_info.items()
            if k in ("deckConstraintInfo", "matchWinCondition", "superFormat")
        }

    def _handle_cast_rollback(self, gsm: dict[str, Any]) -> None:
        """取消施放后若缺失回滚帧且对象编号被复用，先还原施放前区域再合并新差分。"""
        m = self.current_match
        previous, self._pending_cast = self._pending_cast, None
        cancelled, self._cancel_state_id = self._cancel_state_id, None
        if gsm.get("type") != "GameStateType_Diff":
            return
        if (
            previous
            and cancelled == m.game_state_id
            and gsm.get("prevGameStateId") == cancelled + 1
        ):
            state_id, spell_id, zones, objects, history = previous
            # GRE 复用堆叠对象 ID，旧栈和新异能不可能同时成立。
            reused = any(
                obj.get("instanceId") == spell_id and obj.get("type") == "GameObjectType_Ability"
                for obj in gsm.get("gameObjects", [])
            )
            if state_id == cancelled and reused:
                m.zones, m.game_objects = zones, objects
                m.history = history

        if gsm.get("update") != "GameStateUpdate_Send":
            return
        for ann in gsm.get("annotations", []):
            if "AnnotationType_ZoneTransfer" not in ann.get("type", []):
                continue
            if any(
                d.get("key") == "category" and d.get("valueString") == ["CastSpell"]
                for d in ann.get("details", [])
            ):
                ids = ann.get("affectedIds", [])
                if len(ids) == 1 and gsm.get("gameStateId") is not None:
                    # 区域与对象在合并时整项替换，浅拷贝即可保留上一帧。
                    self._pending_cast = (
                        int(gsm["gameStateId"]),
                        int(ids[0]),
                        m.zones.copy(),
                        m.game_objects.copy(),
                        m.history.copy(),
                    )
                break

    def _apply_game_state_message(self, gsm: dict[str, Any]) -> None:
        """执行 GRE GameStateType_Full 与 GameStateType_Diff 状态合并。"""
        m = self.current_match
        info = gsm.get("gameInfo") or {}
        number = int(info.get("gameNumber") or m.game_number)
        if number < m.game_number:
            return
        if number > m.game_number:
            self._next_game(number)
        if condition := info.get("matchWinCondition"):
            m.best_of_three = condition == "MatchWinCondition_Best2of3"
        if info.get("stage") == "GameStage_GameOver" and m.sideboard_request is None:
            m.pending_decision = None
        self._handle_cast_rollback(gsm)
        gs_type = gsm.get("type", "")
        gs_id = gsm.get("gameStateId")
        if gs_id is not None:
            m.game_state_id = int(gs_id)

        if gs_type == "GameStateType_Full":
            m.zones.clear()
            m.game_objects.clear()
            m.players.clear()
            m.persistent_annotations.clear()
            m.object_counters.clear()
            m.object_choices.clear()

        if "gameInfo" in gsm:
            m.game_info.update(gsm["gameInfo"])

        prev_turn = m.turn_info.get("turnNumber")
        if "turnInfo" in gsm:
            new_ti = gsm["turnInfo"]
            # 进入新阶段且 GRE 未提供 step（如 Main1/Main2 无子步骤）时清除旧 step
            if "phase" in new_ti and "step" not in new_ti:
                m.turn_info.pop("step", None)
            m.turn_info.update(new_ti)
            new_turn = m.turn_info.get("turnNumber")
            if new_turn and new_turn != prev_turn:
                active = m.turn_info.get("activePlayer")
                who = self._seat_label(active)
                self._append_history(f"=== 第 {new_turn} 回合开始（主动玩家: {who}）===")

        for p in gsm.get("players", []):
            seat = p.get("systemSeatNumber")
            if seat is not None:
                m.players.setdefault(int(seat), {}).update(p)

        me = m.players.get(m.local_seat_id, {})
        m.my_team = me.get("teamId", m.my_team)
        m.mulligans = max(m.mulligans, int(me.get("mulliganCount", 0)))
        if m.turn_info.get("turnNumber") == 1 and m.turn_info.get("activePlayer"):
            m.started = m.turn_info["activePlayer"]
        if info.get("results"):
            m.update_results(info["results"])
        for t in gsm.get("timers", []):
            tid = t.get("timerId")
            if tid is not None:
                m.timers.setdefault(int(tid), {}).update(t)

        # 合并区域（注意：Diff 中出现的 zone 若省略 objectInstanceIds 代表该区域变空）
        for z in gsm.get("zones", []):
            zid = z.get("zoneId")
            if zid is None:
                continue
            zid = int(zid)
            existing = m.zones.get(zid, {})
            merged = dict(existing)
            merged.update(z)
            if "objectInstanceIds" not in z:
                merged["objectInstanceIds"] = []
            m.zones[zid] = merged

        # 删除已销毁的持久注释与游戏对象
        for aid in gsm.get("diffDeletedPersistentAnnotationIds", []):
            m.persistent_annotations.pop(int(aid), None)

        for iid in gsm.get("diffDeletedInstanceIds", []):
            iid_int = int(iid)
            m.game_objects.pop(iid_int, None)
            m.object_counters.pop(iid_int, None)
            m.object_choices.pop(iid_int, None)

        # 合并持久注释
        for ann in gsm.get("persistentAnnotations", []):
            aid = ann.get("id")
            if aid is not None:
                m.persistent_annotations[int(aid)] = ann

        # 合并 GameObjects（GRE Diff 中每个对象都是当前完整快照，Protobuf 省略默认值 false/0/None，须完整替换）
        opp_seat = m.opponent_seat_id()
        for obj in gsm.get("gameObjects", []):
            iid = obj.get("instanceId")
            if iid is None:
                continue
            iid = int(iid)
            replaced = dict(obj)
            m.game_objects[iid] = replaced
            m.instance_archive[iid] = {
                "grpId": replaced.get("grpId"),
                "objectSourceGrpId": replaced.get("objectSourceGrpId"),
                "type": replaced.get("type"),
                "ownerSeatId": replaced.get("ownerSeatId"),
                "controllerSeatId": replaced.get("controllerSeatId"),
            }

            grp_id = replaced.get("grpId")
            if (
                grp_id
                and replaced.get("type") == "GameObjectType_Card"
                and not replaced.get("isCopy")
            ):
                if (
                    opp_seat is not None
                    and replaced.get("ownerSeatId") == opp_seat
                    and replaced.get("visibility", "Visibility_Public") == "Visibility_Public"
                    and m.zones.get(replaced.get("zoneId"), {}).get("type")
                    not in ("ZoneType_Limbo", "ZoneType_Sideboard", "ZoneType_Library")
                ):
                    m.opponent_seen_instances[iid] = int(grp_id)
                elif m.local_seat_id is not None and replaced.get("ownerSeatId") == m.local_seat_id:
                    m.local_seen_instances[iid] = int(grp_id)

        if m.best_of_three:
            m.peak_revealed |= m.get_opponent_revealed_cards()

        # 如果状态推进后决策权已转移给对手，清空过期的待决策缓存
        dec_player = m.turn_info.get("decisionPlayer")
        if (
            m.pending_decision is not None
            and m.pending_decision.msg_type != SIDEBOARD_REQ
            and m.local_seat_id is not None
            and dec_player is not None
            and int(dec_player) != m.local_seat_id
            and m.game_state_id > m.pending_decision.game_state_id
        ):
            m.pending_decision = None

        # 解析瞬时注释，写入紧凑战报历史
        self._record_annotations(gsm.get("annotations", []))

    def _record_annotations(self, annotations: list[dict[str, Any]]) -> None:
        """从 GRE 瞬时 annotations 中同步指示物账本、永久物喊种/选牌与关键对局战报。"""
        m = self.current_match
        subtypes_map = self.card_db._enums.get("SubType", {})

        for ann in annotations:
            types = ann.get("type", [])
            affector = ann.get("affectorId")
            affected = ann.get("affectedIds", [])
            details = ann.get("details", [])

            # 1. 精确维护全场指示物增减账本（Charge / Lore / Time / Stun / Shield / +1/+1 / -1/-1 等）
            if (
                "AnnotationType_CounterAdded" in types or "AnnotationType_CounterRemoved" in types
            ) and affected:
                ctype = None
                amount = 1
                for d in details:
                    key = d.get("key")
                    vals = d.get("valueInt32", [])
                    if key == "counter_type" and vals:
                        ctype = int(vals[0])
                    elif key in ("transaction_amount", "counter_count") and vals:
                        amount = int(vals[0])
                if ctype is not None:
                    delta = amount if "AnnotationType_CounterAdded" in types else -amount
                    for target_iid in affected:
                        tid = int(target_iid)
                        bag = m.object_counters.setdefault(tid, {})
                        new_val = bag.get(ctype, 0) + delta
                        if new_val > 0:
                            bag[ctype] = new_val
                        else:
                            bag.pop(ctype, None)
                            if not bag:
                                m.object_counters.pop(tid, None)

            # 2. 精确捕获永久物进场选择（选生物类别 Domain=5、选基本地类 Domain=9、选牌名 Domain=13）
            if "AnnotationType_ChoiceResult" in types and affector:
                c_val = None
                c_domain = None
                for d in details:
                    key = d.get("key")
                    vals = d.get("valueInt32", [])
                    if key == "Choice_Value" and vals:
                        c_val = int(vals[0])
                    elif key == "Choice_Domain" and vals:
                        c_domain = int(vals[0])
                if c_val is not None and c_domain in (5, 9, 13):
                    label = ""
                    if c_domain in (5, 9):
                        label = subtypes_map.get(c_val, "")
                    elif c_domain == 13:
                        label = self.card_db._lookup_loc_en(c_val)
                    if label:
                        m.object_choices[int(affector)] = label

            # 3. 浓缩战报日志记录
            if "AnnotationType_ResolutionStart" in types and affected:
                card_str = self._describe_instance(affected[0])
                self._append_history(f"结算: {card_str}")
            elif "AnnotationType_DamageDealt" in types and affected:
                dmg = None
                for d in details:
                    if d.get("key") == "damage" and d.get("valueInt32"):
                        dmg = d["valueInt32"][0]
                if dmg:
                    src = self._describe_instance(affector) if affector else "未知来源"
                    tgt = self._describe_target(affected[0])
                    self._append_history(f"伤害: {src} 对 {tgt} 造成 {dmg} 点伤害")
            elif "AnnotationType_ModifiedLife" in types and affected:
                delta = None
                for d in details:
                    if d.get("key") == "life" and d.get("valueInt32"):
                        delta = d["valueInt32"][0]
                if delta:
                    who = self._seat_label(affected[0])
                    sign = "+" if delta > 0 else ""
                    self._append_history(f"生命变动: {who} {sign}{delta}")
            elif "AnnotationType_ZoneTransfer" in types and affected:
                cat = ""
                for d in details:
                    if d.get("key") == "category" and d.get("valueString"):
                        cat = d["valueString"][0]
                if cat in (
                    "CastSpell",
                    "PlayLand",
                    "Destroy",
                    "Exile",
                    "Discard",
                    "Countered",
                    "Sacrifice",
                ):
                    card_str = self._describe_instance(affected[0])
                    self._append_history(f"{cat}: {card_str}")

    def _seat_label(self, seat_id: Any) -> str:
        """将座位号转换为可读称呼（我方 / 对手）。"""
        if seat_id is None:
            return "未知玩家"
        seat = int(seat_id)
        name = self.current_match.player_names.get(seat, f"Seat{seat}")
        if self.current_match.local_seat_id == seat:
            return f"我方({name})"
        return f"对手({name})"

    def _describe_target(self, target_id: int) -> str:
        """将目标 ID 翻译为玩家名或卡牌实例名。"""
        if target_id in self.current_match.players or target_id in (1, 2):
            return self._seat_label(target_id)
        return self._describe_instance(target_id)

    def _describe_instance(self, instance_id: int | None) -> str:
        """通过当前盘面或历史档案解析 instanceId 的可读名称。"""
        if not instance_id:
            return "未知对象"
        obj = self.current_match.game_objects.get(
            instance_id
        ) or self.current_match.instance_archive.get(instance_id)
        if not obj:
            return f"Obj#{instance_id}"
        obj_type = obj.get("type", "")
        if obj_type == "GameObjectType_Ability":
            src_grp = obj.get("objectSourceGrpId")
            card = self.card_db.get_card(int(src_grp)) if src_grp else None
            src_name = card.display_name if card else f"Src#{src_grp}"
            return f"{src_name} 的异能"
        grp_id = obj.get("grpId")
        owner = self._seat_label(obj.get("controllerSeatId") or obj.get("ownerSeatId"))
        if grp_id == 3:
            return f"[{owner}] Face-Down Creature (面朝下盖牌生物)#{instance_id}"
        card = self.card_db.get_card(int(grp_id)) if grp_id else None
        name = card.display_name if card else f"Card#{grp_id}"
        return f"[{owner}] {name}#{instance_id}"

    def _append_history(self, summary: str) -> None:
        """向当前对局追加一条历史战报（自动截断过长历史避免内存膨胀）。"""
        m = self.current_match
        m.history_seq += 1
        entry = HistoryEntry(
            turn=int(m.turn_info.get("turnNumber", 0)),
            phase=str(m.turn_info.get("phase", "")).replace("Phase_", ""),
            summary=summary,
            seq=m.history_seq,
        )
        m.history.append(entry)
        if len(m.history) > 500:
            m.history = m.history[-500:]

    def list_matches(self) -> list[MatchSummary]:
        """列出已解析的全部对局摘要（含已完成和当前对局）。"""
        all_matches = [*self.completed_matches]
        if (
            self.current_match.match_index > 0
            or self.current_match.match_id
            or self.current_match.gre_message_count > 0
        ):
            all_matches.append(self.current_match)
        summaries: list[MatchSummary] = []
        for m in all_matches:
            summaries.append(
                MatchSummary(
                    match_index=m.match_index,
                    match_id=m.match_id,
                    event_id=m.event_id,
                    players=dict(m.player_names),
                    status=m.room_state,
                    decision_count=len(m.decision_history),
                    final_turn=int(m.turn_info.get("turnNumber", 0)),
                )
            )
        return summaries
