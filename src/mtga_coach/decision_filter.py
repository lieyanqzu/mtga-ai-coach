"""MTGA 决策去噪分类器与对手回合预思考（Pre-computation）触发引擎。"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from mtga_coach.card_db import CardDatabase
from mtga_coach.state_store import (
    MatchState,
    PendingDecision,
    _extract_int_val,
    extract_object_ability_ids,
)

# 纯微操作/冗余确认类动作，不具备独立策略分支意义
_TRIVIAL_ACTION_TYPES = {
    "ActionType_Activate_Mana",
    "ActionType_FloatMana",
    "ActionType_Pass",
    "ActionType_AutoTap",
}


def _signature(value: Any) -> str:
    """按键排序，保留嵌套的目标、费用与模式差异。"""
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _action_signature(action: dict[str, Any]) -> str:
    """去掉自动横置预览与界面高亮，保留实际费用、目标和替代施放方式。"""
    transient = {"autoTapSolution", "highlight", "shouldStop", "manaSelections"}
    return _signature({k: v for k, v in action.items() if k not in transient})


def _combat_signature(match: MatchState, msg: dict[str, Any]) -> tuple[Any, ...]:
    """合并点选回显，合法目标、战斗费用或生物属性变动时重新分析。"""
    req = dict(msg.get("declareAttackersReq") or msg.get("declareBlockersReq") or {})
    for group in ("attackers", "qualifiedAttackers", "blockers", "qualifiedBlockers"):
        if group not in req:
            continue
        normalized = []
        for raw in req[group] or []:
            unit = dict(raw)
            unit.pop("selectedDamageRecipient", None)
            if "selectedAttackerInstanceIds" in unit or "attackerInstanceIds" in unit:
                unit["attackerInstanceIds"] = sorted(
                    set(unit.get("attackerInstanceIds") or [])
                    | set(unit.pop("selectedAttackerInstanceIds", []) or [])
                )
            normalized.append(unit)
        req[group] = normalized
    board = tuple(
        (
            obj.get("instanceId"),
            obj.get("grpId"),
            obj.get("controllerSeatId"),
            _extract_int_val(obj.get("power")),
            _extract_int_val(obj.get("toughness")),
            obj.get("damage", 0),
            extract_object_ability_ids(obj),
            tuple(sorted(match.get_object_counters(obj.get("instanceId", 0)).items())),
        )
        for obj in match.get_zone_objects("ZoneType_Battlefield")
    )
    life = tuple(sorted((seat, p.get("lifeTotal")) for seat, p in match.players.items()))
    return _signature(req), board, life


@dataclass(frozen=True)
class FilterResult:
    """决策去噪判定结果。"""

    keep: bool
    priority: str  # "CRITICAL" | "NORMAL" | "NOISE"
    reason: str


@dataclass(frozen=True)
class PrethinkTrigger:
    """对手回合预思考触发信号。"""

    seq: int
    turn_number: int
    phase: str
    reason: str
    new_opp_grp_ids: tuple[int, ...]


class DecisionClassifier:
    """过滤无策略意义的微交互与重复确认回显，只放行真正需要 AI 思考的决策点。"""

    def __init__(self, card_db: CardDatabase) -> None:
        self.card_db = card_db
        self._last_match_id: str = ""
        self._last_combat: tuple[Any, ...] | None = None
        self._last_optional: tuple[Any, ...] | None = None
        self._last_action_fingerprint: tuple[Any, ...] | None = None
        self._last_action_board_state: dict[str, Any] | None = None
        # 同回合内已提醒过的“纯启动异能”上下文快照，用于过滤每过一个子步骤就连环弹窗的 Pass 噪音
        self._last_activate_only_key: tuple[Any, ...] | None = None
        # 记录上一次正式放行的 (turn, strategic_state_fp, action_fp_set)，用于跳过我方回合零变化过渡微步骤
        self._last_kept_action_ctx: tuple[int, tuple[Any, ...], frozenset[Any]] | None = None
        self._last_target_fingerprint: tuple[Any, ...] | None = None
        self._last_select_fingerprint: tuple[Any, ...] | None = None

    def reset(self) -> None:
        """在新对局开始时重置去重记忆。"""
        self._last_combat = None
        self._last_optional = None
        self._clear_actions()
        self._last_target_fingerprint = None
        self._last_select_fingerprint = None

    def _clear_actions(self) -> None:
        """进入其他决策时终止连续动作去重，避免跨响应窗口吞掉新机会。"""
        self._last_action_fingerprint = None
        self._last_action_board_state = None
        self._last_activate_only_key = None
        self._last_kept_action_ctx = None

    def _sync_match(self, match: MatchState) -> None:
        if match.game_key != self._last_match_id:
            self._last_match_id = match.game_key
            self.reset()

    def classify(
        self,
        match: MatchState,
        decision: PendingDecision,
        filter_level: str = "aggressive",
    ) -> FilterResult:
        """判断当前 GRE 决策是否值得触发 AI Coach 推理。

        参数:
            filter_level:
              - "aggressive"（默认）：过滤已确认的重复提示与无新动作的纯下地延续窗口；
              - "balanced"：保留跨阶段操作和下地后的响应机会。
        """
        self._sync_match(match)
        msg = decision.raw_message
        mtype = decision.msg_type
        if mtype not in ("GREMessageType_DeclareAttackersReq", "GREMessageType_DeclareBlockersReq"):
            self._last_combat = None
        if mtype != "GREMessageType_SelectTargetsReq":
            self._last_target_fingerprint = None
        if mtype != "GREMessageType_SelectNReq":
            self._last_select_fingerprint = None
        if mtype != "GREMessageType_OptionalActionMessage":
            self._last_optional = None
        if mtype != "GREMessageType_ActionsAvailableReq":
            self._clear_actions()

        if mtype == "GREMessageType_SubmitDeckReq":
            return FilterResult(True, "CRITICAL", "局间换备")
        # 1. 法术力支付：常规施放付费 (AllowCancel_Abort) 为纯微操作噪音；
        #    可选触发付费 (AllowCancel_Continue，如“是否支付{1}发动触发异能”) 为真实策略决策，必须放行！
        if mtype == "GREMessageType_PayCostsReq":
            allow_cancel = str(msg.get("allowCancel") or "")
            cost_text = _signature(msg.get("payCostsReq") or {}).lower()
            if any(
                key in cost_text for key in ("discard", "sacrifice", "paylife", "exile", "mill")
            ):
                return FilterResult(True, "CRITICAL", "涉及资源选择的额外费用")
            if allow_cancel == "AllowCancel_Continue":
                return FilterResult(True, "CRITICAL", "可选触发付费决策 (PayCosts)")
            return FilterResult(False, "NOISE", "跳过常规施放法术力支付微步骤 (PayCostsReq)")

        # 2. 起手调度与先后手：最高优先级，永不跳过
        if mtype in ("GREMessageType_MulliganReq", "GREMessageType_ChooseStartingPlayerReq"):
            return FilterResult(True, "CRITICAL", "开局核心决策")

        # 3. 战斗宣攻 / 宣阻：仅过滤相邻、盘面与请求均相同的确认回显
        if mtype in ("GREMessageType_DeclareAttackersReq", "GREMessageType_DeclareBlockersReq"):
            combat_key = (
                decision.turn_number,
                decision.phase,
                decision.step,
                mtype,
                _combat_signature(match, msg),
            )
            if combat_key == self._last_combat:
                return FilterResult(False, "NOISE", f"跳过战斗确认回显 ({mtype})")
            self._last_combat = combat_key
            return FilterResult(True, "CRITICAL", "战斗阶段攻防决策")

        # 4. 选目标：高优先级，但过滤已选满等待点击 Submit 的确认帧及相同来源回显
        if mtype == "GREMessageType_SelectTargetsReq":
            req = msg.get("selectTargetsReq") or {}
            slots = req.get("targets") or []
            # 若所有目标槽均已选满（或只剩 Unselect 操作），说明玩家已完成选择，仅在等点确认按钮
            if slots and all(
                int(s.get("selectedTargets", 0)) >= int(s.get("maxTargets", 1))
                or (
                    s.get("targets")
                    and all(t.get("legalAction") == "SelectAction_Unselect" for t in s["targets"])
                )
                for s in slots
            ):
                return FilterResult(False, "NOISE", "跳过已选满目标确认帧 (Submit)")

            fp = (decision.turn_number, decision.phase, decision.game_state_id, _signature(req))
            if fp == self._last_target_fingerprint:
                return FilterResult(False, "NOISE", "跳过选目标确认回显")
            self._last_target_fingerprint = fp
            return FilterResult(True, "CRITICAL", "关键目标选择")

        # 5. SelectNReq（如弃牌/占卜/找牌）：对完全相同的选项回显去重
        if mtype == "GREMessageType_SelectNReq":
            req = msg.get("selectNReq") or {}
            fp = (decision.turn_number, decision.phase, decision.game_state_id, _signature(req))
            if fp == self._last_select_fingerprint:
                return FilterResult(False, "NOISE", "跳过多选确认回显")
            self._last_select_fingerprint = fp
            return FilterResult(True, "CRITICAL", "关键多选决策 (SelectN)")

        # 支付生命即使在激进模式也有策略价值，只合并同一状态的连续回显。
        if mtype == "GREMessageType_OptionalActionMessage":
            key = (
                decision.turn_number,
                decision.game_state_id,
                _signature({k: v for k, v in msg.items() if k != "msgId"}),
            )
            if filter_level == "aggressive" and key == self._last_optional:
                return FilterResult(False, "NOISE", "重复可选动作确认")
            self._last_optional = key
            return FilterResult(True, "NORMAL", "可选异能/生命确认决策")

        # 7. ActionsAvailableReq：过滤纯 Pass 窗口与完全重复的动作集合
        if mtype == "GREMessageType_ActionsAvailableReq":
            actions = (msg.get("actionsAvailableReq") or {}).get("actions") or []
            meaningful = [
                a
                for a in actions
                if a.get("actionType") not in _TRIVIAL_ACTION_TYPES
                or a.get("isManaAbilityWithSideEffect")
            ]
            if not meaningful:
                self._clear_actions()
                return FilterResult(False, "NOISE", "无实质动作（仅可 Pass/产费）")

            # 生成归一化动作指纹，过滤同一盘面重复弹窗
            action_fp = tuple(sorted(_action_signature(a) for a in meaningful))
            my_seat = match.local_seat_id or 1
            opp_seat = match.opponent_seat_id() or (2 if my_seat == 1 else 1)
            my_hand_objs = match.get_zone_objects("ZoneType_Hand", my_seat)
            my_hand_ids = tuple(int(o.get("instanceId", 0)) for o in my_hand_objs)
            my_bf_objs = match.get_battlefield_objects(my_seat)
            opp_bf_objs = match.get_battlefield_objects(opp_seat)
            my_bf_land_ids = tuple(
                int(o.get("instanceId", 0))
                for o in my_bf_objs
                if "CardType_Land" in (o.get("cardTypes") or [])
            )
            opp_hand_zone = match.get_zone_by_type("ZoneType_Hand", opp_seat)
            opp_hand_count = len((opp_hand_zone or {}).get("objectInstanceIds", []))
            stack_objs = match.get_zone_objects("ZoneType_Stack")
            stack_ids = tuple(int(o.get("instanceId", 0)) for o in stack_objs)
            stack_len = len(stack_ids)

            def _bf_sig(objs: list[dict[str, Any]]) -> tuple[Any, ...]:
                return tuple(
                    (
                        int(o.get("instanceId", 0)),
                        int(o.get("grpId", 0) or 0),
                        int(o.get("controllerSeatId", 0) or 0),
                        _extract_int_val(o.get("power")),
                        _extract_int_val(o.get("toughness")),
                        bool(o.get("isTapped")),
                        str(o.get("attackState") or ""),
                        str(o.get("blockState") or ""),
                        int(o.get("damage", 0) or 0),
                        tuple(
                            sorted(match.get_object_counters(int(o.get("instanceId", 0))).items())
                        ),
                        extract_object_ability_ids(o),
                    )
                    for o in objs
                )

            my_gy_ids = tuple(
                int(o.get("instanceId", 0))
                for o in match.get_zone_objects("ZoneType_Graveyard", my_seat)
            )
            opp_gy_ids = tuple(
                int(o.get("instanceId", 0))
                for o in match.get_zone_objects("ZoneType_Graveyard", opp_seat)
            )
            my_hp = match.players.get(my_seat, {}).get("lifeTotal")
            opp_hp = match.players.get(opp_seat, {}).get("lifeTotal")

            # 完整策略状态指纹：纳入堆叠、血量、双方战场横置/攻防/伤害/指示物、双方坟场，杜绝堆叠追加咒语被误杀！
            resources = (
                _signature(match.players.get(my_seat, {}).get("manaPool")),
                _signature(match.players.get(my_seat, {}).get("manaPoolInfo")),
                _signature(match.players.get(opp_seat, {}).get("manaPool")),
                tuple(
                    (obj.get("instanceId"), obj.get("grpId"))
                    for obj in match.get_zone_objects("ZoneType_Exile")
                ),
                match.turn_info.get("activePlayer"),
            )
            strategic_state_fp = (
                _signature(stack_objs),
                tuple(
                    sorted(
                        _signature(
                            {
                                "source": annotation.get("affectorId"),
                                "targets": annotation.get("affectedIds"),
                                "slots": [
                                    detail
                                    for detail in annotation.get("details", [])
                                    if detail.get("key") in ("index", "abilityGrpId")
                                ],
                            }
                        )
                        for annotation in match.persistent_annotations.values()
                        if "AnnotationType_TargetSpec" in annotation.get("type", [])
                        and annotation.get("affectorId") in stack_ids
                    )
                ),
                resources,
                my_hp,
                opp_hp,
                my_hand_ids,
                opp_hand_count,
                _bf_sig(my_bf_objs),
                _bf_sig(opp_bf_objs),
                my_gy_ids,
                opp_gy_ids,
            )
            fp = (
                decision.turn_number,
                decision.phase,
                decision.step,
                action_fp,
                strategic_state_fp,
            )
            if fp == self._last_action_fingerprint:
                return FilterResult(False, "NOISE", "跳过重复动作清单")

            # 同回合重复“纯启动异能”连环 Pass 去噪：
            # 直接复用完整 strategic_state_fp（涵盖双方战场攻防/异能/grpId/横置/指示物/血量/手牌/坟场/堆叠），
            # 防止我方生物变大或获得新异能时在 aggressive/balanced 模式下被误杀！
            all_activate_only = all(
                a.get("actionType") == "ActionType_Activate" for a in meaningful
            )
            if all_activate_only and stack_len == 0 and filter_level == "aggressive":
                act_only_key = (
                    decision.turn_number,
                    action_fp,
                    strategic_state_fp,
                )
                if (
                    act_only_key == self._last_activate_only_key
                    and decision.phase == "Phase_Combat"
                    and decision.step in ("Step_BeginCombat", "Step_EndCombat")
                ):
                    self._last_action_fingerprint = fp
                    return FilterResult(
                        False,
                        "NOISE",
                        "跳过同回合盘面无变化的重复纯启动异能响应窗口 (防连环 Pass)",
                    )
                self._last_activate_only_key = act_only_key
            else:
                self._last_activate_only_key = None

            # 下地前后只允许手牌减少已打出的地、己方战场增加该地、动作集合缩小。
            prev = self._last_action_board_state
            cur_hand_set = set(my_hand_ids)
            cur_land_set = set(my_bf_land_ids)
            cur_action_set = frozenset(action_fp)
            land_context = (
                decision.turn_number,
                decision.phase,
                decision.step,
                resources,
                my_hp,
                opp_hp,
                my_gy_ids,
                opp_gy_ids,
                opp_hand_count,
                _bf_sig(opp_bf_objs),
            )
            self._last_action_board_state = {
                "context": land_context,
                "hand": cur_hand_set,
                "lands": cur_land_set,
                "board": _bf_sig(my_bf_objs),
                "actions": cur_action_set,
                "empty": not stack_len,
            }
            if (
                filter_level == "aggressive"
                and prev
                and prev["context"] == land_context
                and prev["empty"]
                and not stack_len
                and cur_action_set <= prev["actions"]
                and cur_hand_set < prev["hand"]
                and len(prev["hand"] - cur_hand_set) == 1
                and prev["lands"] < cur_land_set
                and len(cur_land_set - prev["lands"]) == 1
                and match.turn_info.get("activePlayer") == my_seat
            ):
                removed = next(iter(prev["hand"] - cur_hand_set))
                added = next(iter(cur_land_set - prev["lands"]))
                gid = match.instance_archive.get(removed, {}).get("grpId")
                card = self.card_db.get_card(int(gid)) if gid else None
                before = _bf_sig([o for o in my_bf_objs if o.get("instanceId") != added])
                if (
                    card
                    and card.is_land
                    and match.game_objects[added].get("grpId") == gid
                    and prev["board"] == before
                ):
                    self._last_action_fingerprint = fp
                    return FilterResult(False, "NOISE", "跳过纯下地后无新增动作的延续窗口")

            # 我方回合零变化过渡微步骤去噪（仅 aggressive 模式；绝不触碰对手回合、宣阻后、或任何盘面变化）：
            # 典型场景：手牌捏着瞬间，Main1/Main2 已决策留着不打，切到 BeginCombat / EndCombat / Ending(End) 时
            # 盘面完全零变化（堆叠空、血量/手牌/战场/坟场全不变）且可用动作是上一次已放行动作的子集 -> 静默跳过！
            # 若玩家希望在过渡步骤强行重新评估，可随时点击悬浮窗「⚡ 决策」一键绕过降噪！
            active = match.turn_info.get("activePlayer")
            # 信息不完整（主动玩家未知）时绝不走激进跳过
            is_my_turn = active is not None and int(active) == my_seat
            is_transition_microstep = (
                decision.phase == "Phase_Combat"
                and decision.step in ("Step_BeginCombat", "Step_EndCombat")
            ) or (
                decision.phase == "Phase_Ending"
                and decision.step in ("", "Step_End", "Step_Cleanup")
            )
            if (
                filter_level != "balanced"
                and is_my_turn
                and stack_len == 0
                and is_transition_microstep
                and self._last_kept_action_ctx is not None
                and self._last_kept_action_ctx[0] == decision.turn_number
                and self._last_kept_action_ctx[1] == strategic_state_fp
                and cur_action_set <= self._last_kept_action_ctx[2]
            ):
                self._last_action_fingerprint = fp
                return FilterResult(
                    False,
                    "NOISE",
                    f"跳过我方回合零变化过渡微步骤 ({decision.phase}/{decision.step}，可用动作为已评估动作子集)",
                )

            self._last_action_fingerprint = fp
            self._last_kept_action_ctx = (decision.turn_number, strategic_state_fp, cur_action_set)
            # 对手回合出现可施放的瞬间/异能属于关键响应窗口
            if active is not None and int(active) != my_seat:
                return FilterResult(True, "CRITICAL", "对手回合可响应窗口")
            return FilterResult(True, "NORMAL", f"主行动窗口 ({len(meaningful)} 个实质动作)")

        # 8. 其他未归类的交互请求（如 OrderReq、AssignDamageReq）默认保留
        return FilterResult(True, "NORMAL", f"常规决策 ({mtype})")


class PrethinkDetector:
    """对手回合预思考检测器：在敌方新威胁落场或对手回合尾声提前唤醒 AI 规划下回合预案。"""

    def __init__(self) -> None:
        self._last_match_id: str = ""
        self._prethink_seq: int = 0
        self._known_opp_nonland_iids: set[int] = set()
        self._seen_oracle_grp_ids: set[int] = set()
        self.seen_keywords: set[str] = set()
        self.deck_brief_shown: bool = False
        self._prethought_turns: set[int] = set()
        self._last_prethink_bf_signature: tuple[Any, ...] | None = None

    def reset(self) -> None:
        """新对局重置预思考与已展示知识状态。"""
        self._prethink_seq = 0
        self._known_opp_nonland_iids.clear()
        self._seen_oracle_grp_ids.clear()
        self.seen_keywords.clear()
        self.deck_brief_shown = False
        self._prethought_turns.clear()
        self._last_prethink_bf_signature = None

    def _sync_match(self, match: MatchState) -> None:
        if match.game_key != self._last_match_id:
            self._last_match_id = match.game_key
            self.reset()

    def mark_oracles_shown(self, grp_ids: list[int] | set[int]) -> None:
        """标记哪些卡牌的规则文本已经向 AI 展示过，避免重复刷屏。"""
        for g in grp_ids:
            if g:
                self._seen_oracle_grp_ids.add(int(g))

    def mark_keywords_shown(self, keywords: list[str] | set[str]) -> None:
        """标记哪些关键字规则已在本局中注解过。"""
        for kw in keywords:
            if kw:
                self.seen_keywords.add(kw.lower())

    def sync_match_context(self, match: MatchState) -> None:
        """供外部调用，确保新对局切换时及时重置知识记忆。"""
        self._sync_match(match)

    def get_unseen_nonland_grps(self, match: MatchState) -> list[int]:
        """收集当前战场/堆叠/手牌中尚未展示过完整 Oracle 的非地卡牌 grpId。"""
        grps: list[int] = []
        seen_local: set[int] = set()
        my_seat = match.local_seat_id or 1
        opp_seat = match.opponent_seat_id() or (2 if my_seat == 1 else 1)

        candidates = [
            *match.get_battlefield_objects(opp_seat),
            *match.get_battlefield_objects(my_seat),
            *match.get_zone_objects("ZoneType_Stack"),
            *match.get_zone_objects("ZoneType_Hand", my_seat),
        ]
        for o in candidates:
            if "CardType_Land" in (o.get("cardTypes") or []):
                continue
            gid = o.get("grpId")
            if o.get("type") == "GameObjectType_Ability":
                gid = o.get("objectSourceGrpId")
            if not gid:
                continue
            gid_int = int(gid)
            if gid_int not in self._seen_oracle_grp_ids and gid_int not in seen_local:
                seen_local.add(gid_int)
                grps.append(gid_int)
        return grps

    def check(self, match: MatchState) -> PrethinkTrigger | None:
        """检查当前对手回合盘面是否达到“值得提前预思考下回合”的条件。

        触发条件（满足其一且当前不是我方回合、对局正在进行、没有挂起的我方决策）：
        1. 对手战场上刚刚落场了新的非地永久物，且对手进入战斗/Main2/Ending 阶段或法术力已基本横光；
        2. 对手进入 Main2 或 Ending 阶段且尚未在当前对手回合做过预思考（且对手场上有非地永久物或手牌变化）。
        """
        self._sync_match(match)
        if match.room_state != "Playing" or match.local_seat_id is None:
            return None

        my_seat = match.local_seat_id
        opp_seat = match.opponent_seat_id()
        if opp_seat is None:
            return None

        turn_num = int(match.turn_info.get("turnNumber", 0))
        active = match.turn_info.get("activePlayer")
        phase = str(match.turn_info.get("phase", ""))
        step = str(match.turn_info.get("step", ""))

        # 仅在对手回合（且第 1 回合之后，至少对手已经开始展开）触发预思考
        if turn_num <= 0 or active is None or int(active) == my_seat:
            return None

        # 如果此刻正好轮到我方决策（如宣阻或瞬间响应），直接走正式 DECISION 而不重复发 PRETHINK
        if match.pending_decision is not None:
            return None

        opp_bf = match.get_battlefield_objects(opp_seat)
        opp_nonlands = [o for o in opp_bf if "CardType_Land" not in (o.get("cardTypes") or [])]
        opp_lands = [o for o in opp_bf if "CardType_Land" in (o.get("cardTypes") or [])]
        untapped_lands = sum(1 for o in opp_lands if not o.get("isTapped"))

        new_nonlands = [
            o
            for o in opp_nonlands
            if int(o.get("instanceId", 0)) not in self._known_opp_nonland_iids
        ]
        new_grp_ids = tuple(sorted({int(o["grpId"]) for o in new_nonlands if o.get("grpId")}))

        # 生成对手战场签名，防止同一盘面重复触发
        bf_sig = (
            turn_num,
            tuple(sorted(int(o.get("instanceId", 0)) for o in opp_nonlands)),
            len(opp_lands),
            untapped_lands,
        )

        should_trigger = False
        reason = ""

        # 条件 A：对手刚拍出新的非地永久物，且处于对手已经横光地或已过 Main1（对手大概率无后续大动作）
        if new_nonlands and (
            untapped_lands == 0 or phase in ("Phase_Combat", "Phase_Main2", "Phase_Ending")
        ):
            should_trigger = True
            reason = f"对手新拍出 {len(new_nonlands)} 个非地永久物，提前规划应对预案"

        # 条件 B：对手进入 Main2 / Ending 阶段（即将交回合给我方），且本回合尚未预思考
        elif (
            phase in ("Phase_Main2", "Phase_Ending")
            and turn_num not in self._prethought_turns
            and bf_sig != self._last_prethink_bf_signature
            and (opp_nonlands or len(opp_lands) >= 2)
        ):
            should_trigger = True
            reason = f"对手进入 {phase.replace('Phase_', '')}（即将轮到我方），预思考下回合路线"

        if not should_trigger:
            return None

        for o in opp_nonlands:
            self._known_opp_nonland_iids.add(int(o.get("instanceId", 0)))
        self._prethought_turns.add(turn_num)
        self._last_prethink_bf_signature = bf_sig
        self._prethink_seq += 1

        return PrethinkTrigger(
            seq=self._prethink_seq,
            turn_number=turn_num,
            phase=f"{phase.replace('Phase_', '')}{('/' + step.replace('Step_', '')) if step else ''}",
            reason=reason,
            new_opp_grp_ids=new_grp_ids,
        )
