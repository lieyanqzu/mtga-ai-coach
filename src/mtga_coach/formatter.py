"""MTGA 对局状态语义压缩器与超几何抽牌概率计算模块。"""

from __future__ import annotations

import math
import re
from collections import Counter
from typing import Any

from mtga_coach.card_db import CardDatabase, CardInfo
from mtga_coach.engine.combat import parse_combat_constraints
from mtga_coach.live_combat import analyze_declare_attackers, analyze_declare_blockers
from mtga_coach.playbook import (
    PlaybookStore,
    analyze_deck_auto_insights,
)
from mtga_coach.rulings import RulingStore
from mtga_coach.seventeen_lands import (
    SeventeenLandsClient,
    extract_expansion_from_event,
    format_live_trick_radar,
    infer_format_from_event,
)
from mtga_coach.state_store import MatchState, PendingDecision, _extract_int_val

_MANA_COLOR_SHORT = {
    "ManaColor_White": "W",
    "ManaColor_Blue": "U",
    "ManaColor_Black": "B",
    "ManaColor_Red": "R",
    "ManaColor_Green": "G",
    "ManaColor_Colorless": "C",
    "ManaColor_Generic": "",
    "ManaColor_Any": "Any",
}


def format_gre_mana_cost(mana_cost: list[dict[str, Any]] | None) -> str:
    """将 GRE 的 manaCost 数组格式化为 {2}{U}{B} 字符串。"""
    if not mana_cost:
        return ""
    parts: list[str] = []
    for item in mana_cost:
        colors = item.get("color") or []
        count = int(item.get("count", 0))
        if not colors or count <= 0:
            continue
        if colors == ["ManaColor_Generic"]:
            parts.append(f"{{{count}}}")
        elif len(colors) == 1:
            sym = _MANA_COLOR_SHORT.get(colors[0], colors[0].replace("ManaColor_", ""))
            parts.append(f"{{{sym}}}" * count)
        else:
            hybrid = "/".join(_MANA_COLOR_SHORT.get(c, c) for c in colors)
            parts.append(f"{{{hybrid}}}" * count)
    return "".join(parts)


def hypergeometric_at_least_one(population: int, successes: int, draws: int) -> float:
    """计算超几何分布下在接下来 draws 次抓牌中至少抓到 1 张目标牌的概率。"""
    if population <= 0 or successes <= 0 or draws <= 0:
        return 0.0
    if successes >= population or draws > population - successes:
        return 1.0
    no_hit = math.comb(population - successes, draws) / math.comb(population, draws)
    return max(0.0, min(1.0, 1.0 - no_hit))


def _short_enum(val: str | None, prefix: str) -> str:
    """去掉 GRE 枚举前缀，便于阅读。"""
    if not val:
        return ""
    return val[len(prefix) :] if val.startswith(prefix) else val


class StateFormatter:
    """将 MatchState 压缩为低 Token、高信息密度的 AI Coach 盘面视图。"""

    def __init__(
        self,
        card_db: CardDatabase,
        playbook_store: PlaybookStore | None = None,
        seventeen_lands: SeventeenLandsClient | None = None,
        rulings: RulingStore | None = None,
    ) -> None:
        self.card_db = card_db
        self.playbook_store = playbook_store or PlaybookStore()
        self.seventeen_lands = seventeen_lands
        self.rulings = rulings or RulingStore()

    def _card_label(self, grp_id: int | None, with_cost: bool = False) -> str:
        """返回带双语名与可选费用的卡牌简短标签（兼容 MTGA 面朝下盖牌占位 ID=3）。"""
        if not grp_id:
            return "Unknown"
        if int(grp_id) == 3:
            return "Face-Down Creature (面朝下盖牌生物)"
        card = self.card_db.get_card(int(grp_id))
        if not card:
            return f"Card#{grp_id}"
        if with_cost and card.mana_cost:
            return f"{card.display_name} {card.mana_cost}"
        return card.display_name

    def _format_object_brief(
        self,
        match: MatchState,
        obj: dict[str, Any],
        include_oracle: bool = False,
    ) -> str:
        """将单个 GameObject 格式化为紧凑的单行状态描述。"""
        iid = int(obj.get("instanceId", 0))
        grp_id = obj.get("grpId")
        obj_type = obj.get("type", "")
        card: CardInfo | None = self.card_db.get_card(int(grp_id)) if grp_id else None

        if obj_type == "GameObjectType_Ability":
            src_grp = obj.get("objectSourceGrpId")
            src_card = self.card_db.get_card(int(src_grp)) if src_grp else None
            src_name = src_card.display_name if src_card else f"Src#{src_grp}"
            ab_text = self.card_db.get_ability_text(
                int(grp_id or 0), src_card.name_en if src_card else ""
            )
            short_ab = ab_text[:120] + ("..." if len(ab_text) > 120 else "")
            return f"#{iid} [异能] {src_name}: {short_ab or f'Ability#{grp_id}'}"

        if grp_id == 3:
            name = "Face-Down Creature (面朝下盖牌生物)"
        else:
            name = card.display_name if card else f"Card#{grp_id}"
        tags: list[str] = []

        if obj_type == "GameObjectType_Token" or obj.get("isCopy"):
            tags.append("Token/Copy")

        # 攻防与伤害
        p = _extract_int_val(obj.get("power"))
        t = _extract_int_val(obj.get("toughness"))
        if p is not None and t is not None:
            dmg = int(obj.get("damage", 0) or 0)
            pt_str = f"{p}/{t}" + (f"(已伤{dmg})" if dmg > 0 else "")
            tags.append(pt_str)

        # 鹏洛客忠诚度
        loyalty = _extract_int_val(obj.get("loyalty"))
        if loyalty is not None:
            tags.append(f"忠诚:{loyalty}")

        # 横置 / 召唤失调 / 攻防状态
        if obj.get("isTapped"):
            tags.append("横置")
        if obj.get("hasSummoningSickness"):
            tags.append("失调")

        atk_state = _short_enum(obj.get("attackState"), "AttackState_")
        if atk_state and atk_state not in ("None", ""):
            target_id = (obj.get("attackInfo") or {}).get("targetId")
            tags.append(f"进攻->{target_id}" if target_id else f"进攻({atk_state})")

        blk_state = _short_enum(obj.get("blockState"), "BlockState_")
        if blk_state and blk_state not in ("None", ""):
            atk_ids = (obj.get("blockInfo") or {}).get("attackerIds") or []
            tags.append(f"阻挡->{atk_ids}" if atk_ids else f"阻挡({blk_state})")

        # 指示物（从 persistentAnnotations 汇总）
        counters = match.get_object_counters(iid)
        if counters:
            c_map = self.card_db._enums.get("CounterType", {})
            c_parts = [f"{c_map.get(k, f'C{k}')}×{v}" for k, v in counters.items() if v > 0]
            if c_parts:
                tags.append("指示物:" + ",".join(c_parts))

        # 结附物
        attachments = match.get_attachments_for(iid)
        if attachments:
            att_names = [
                self._card_label(match.game_objects[a].get("grpId"))
                for a in attachments
                if a in match.game_objects
            ]
            if att_names:
                tags.append("结附:" + ",".join(att_names))

        # 永久物进场选择（如 Pithing Needle 禁牌名、选择种族等）
        chosen = match.get_object_choice(iid)
        if chosen:
            tags.append(f"选:{chosen}")

        cost_part = f" {card.mana_cost}" if (card and card.mana_cost and not card.is_land) else ""
        tag_part = f" [{' | '.join(tags)}]" if tags else ""
        line = f"#{iid} {name}{cost_part}{tag_part} (grpId:{grp_id})"

        if include_oracle and card and card.oracle_text_en:
            compact_text = card.oracle_text_en.replace("\n", " ; ")
            if len(compact_text) > 180:
                compact_text = compact_text[:177] + "..."
            line += f"\n    规则: {compact_text}"
        return line

    def _infer_land_colors(self, match: MatchState, obj: dict[str, Any]) -> set[str]:
        """精确推断战场上单张地牌当前能产出的法术力颜色集合（W/U/B/R/G/C）。"""
        colors: set[str] = set()
        subtype_to_color = {
            "SubType_Plains": "W",
            "SubType_Island": "U",
            "SubType_Swamp": "B",
            "SubType_Mountain": "R",
            "SubType_Forest": "G",
            "Plains": "W",
            "Island": "U",
            "Swamp": "B",
            "Mountain": "R",
            "Forest": "G",
        }
        for st in obj.get("subtypes") or []:
            if st in subtype_to_color:
                colors.add(subtype_to_color[st])

        iid = int(obj.get("instanceId", 0))
        chosen = match.get_object_choice(iid)
        if chosen in subtype_to_color:
            colors.add(subtype_to_color[chosen])

        grp_id = obj.get("grpId")
        card = self.card_db.get_card(int(grp_id)) if grp_id else None
        if card:
            for st in card.subtypes:
                if st in subtype_to_color:
                    colors.add(subtype_to_color[st])
            text_low = card.oracle_text_en.lower()
            # 只把未限定用途的任意色能力计作普通瞬间的色源，按异能逐条检查。
            for ability in card.abilities_en:
                text = ability.lower()
                if "mana of any color" in text and "spend this mana only" not in text:
                    colors.update({"W", "U", "B", "R", "G"})
            for sym in re.findall(r"add\s+\{([wubrgc])\}", text_low):
                colors.add(sym.upper())
            for pair in re.findall(r"add\s+\{([wubrgc])\}\s+or\s+\{([wubrgc])\}", text_low):
                colors.add(pair[0].upper())
                colors.add(pair[1].upper())

        if not colors:
            colors.add("C")
        return colors

    def _get_untapped_land_mana_options(self, match: MatchState, seat_id: int) -> list[set[str]]:
        """返回指定玩家当前所有未横置地牌的产色选项列表。"""
        opts: list[set[str]] = []
        for o in match.get_battlefield_objects(seat_id):
            if "CardType_Land" in (o.get("cardTypes") or []) and not o.get("isTapped"):
                opts.append(self._infer_land_colors(match, o))
        return opts

    def infer_limited_expansion(self, match: MatchState) -> tuple[str, str]:
        """判断当前是否为限制赛对局并返回 (expansion, format)，非限制赛返回 ('', '')。"""
        ev = match.event_id or ""
        exp = extract_expansion_from_event(ev)
        if exp:
            return exp, infer_format_from_event(ev)
        total_main = sum(match.initial_deck.values()) if match.initial_deck else 0
        # 明确的构筑赛事件不能仅因日志牌表残缺而被判成限制赛。
        if ev and not any(tag in ev.lower() for tag in ("draft", "sealed")):
            return "", ""
        if total_main == 40 or ev:
            exp_counts: Counter[str] = Counter()
            for gid, cnt in match.initial_deck.items():
                c = self.card_db.get_card(gid)
                if c and not c.is_land and c.expansion:
                    exp_counts[c.expansion.upper()] += cnt
            if exp_counts:
                code, count = exp_counts.most_common(1)[0]
                if count * 2 > sum(exp_counts.values()):
                    return code, infer_format_from_event(ev)
        return "", ""

    def _infer_opponent_known_colors(self, match: MatchState, opp_seat: int) -> set[str]:
        """从对手已曝光的非地卡牌与非五色地牌推断对手本局真实套牌颜色集合（防止 1 张五色地稀释雷达精度）。"""
        cmap = {"White": "W", "Blue": "U", "Black": "B", "Red": "R", "Green": "G"}
        known: set[str] = set()
        for grp_id in match.get_opponent_revealed_cards():
            c = self.card_db.get_card(grp_id)
            if not c:
                continue
            if not c.is_land:
                for col in c.colors:
                    if col in cmap:
                        known.add(cmap[col])
        # 补充对手场上非五色地的明确产色（例如前期刚下 1 块平原还没出咒语）
        for o in match.get_battlefield_objects(opp_seat):
            if "CardType_Land" in (o.get("cardTypes") or []):
                lcols = self._infer_land_colors(match, o) - {"C"}
                if 1 <= len(lcols) <= 2:
                    known.update(lcols)
        return known

    def _build_live_trick_radar_line(self, match: MatchState) -> str:
        """在限制赛中，若对手手牌 ≥ 1 且有未横置地，利用本地已缓存数据零阻塞生成实时诡计雷达。"""
        if self.seventeen_lands is None or match.room_state != "Playing":
            return ""
        exp, fmt = self.infer_limited_expansion(match)
        if not exp:
            return ""
        my_seat = match.local_seat_id or 1
        opp_seat = match.opponent_seat_id() or (2 if my_seat == 1 else 1)
        opp_hand_zone = match.get_zone_by_type("ZoneType_Hand", opp_seat)
        opp_hand_cnt = len((opp_hand_zone or {}).get("objectInstanceIds", []))
        if opp_hand_cnt <= 0:
            return ""
        mana_opts = self._get_untapped_land_mana_options(match, opp_seat)
        if not mana_opts:
            return ""

        # 绝对零联网：仅从内存或本地磁盘缓存读取（哪怕超过 12h TTL 也先用旧缓存，绝不发同步 HTTP 阻塞对局！）
        set_data = self.seventeen_lands.get_cached_set_data(exp, fmt, allow_stale=True)
        if set_data is None:
            return ""
        opp_cols = self._infer_opponent_known_colors(match, opp_seat)
        radar = format_live_trick_radar(
            set_data, self.card_db, mana_opts, opp_known_colors=opp_cols, max_items=4
        )
        if radar and not extract_expansion_from_event(match.event_id):
            radar += "（系列按牌表推测，请核实）"
        if radar and fmt != set_data.event_format:
            radar += f"（统计借用 {set_data.event_format}）"
        return radar

    def _format_battlefield(
        self, match: MatchState, seat_id: int, include_oracle: bool
    ) -> list[str]:
        """将某位玩家的战场分为地牌摘要（含喊种/可用法术力色源）与非地永久物列表。"""
        objs = match.get_battlefield_objects(seat_id)
        lands: list[dict[str, Any]] = []
        non_lands: list[dict[str, Any]] = []

        for o in objs:
            card_types = o.get("cardTypes") or []
            if "CardType_Land" in card_types:
                lands.append(o)
            else:
                non_lands.append(o)

        lines: list[str] = []
        untapped_lands = [o for o in lands if not o.get("isTapped")]
        tapped_lands = [o for o in lands if o.get("isTapped")]

        def _land_display(o: dict[str, Any]) -> str:
            base = self._card_label(o.get("grpId"))
            iid = int(o.get("instanceId", 0))
            chosen = match.get_object_choice(iid)
            if chosen:
                return f"{base}[喊:{chosen}]"
            return base

        def _group_lands(group: list[dict[str, Any]]) -> str:
            counter = Counter(_land_display(o) for o in group)
            return ", ".join(f"{name}×{cnt}" if cnt > 1 else name for name, cnt in counter.items())

        mana_hint = ""
        if untapped_lands:
            opts = [self._infer_land_colors(match, o) for o in untapped_lands]
            avail_colors = sorted(
                {c for s in opts for c in s if c in "WUBRG"},
                key=lambda c: "WUBRG".index(c),
            )
            mana_hint = f" | 可用颜色: {''.join(avail_colors) or 'C'}"

        lines.append(
            f"- 地牌 (总计 {len(lands)} | 未横置 {len(untapped_lands)} / 横置 {len(tapped_lands)}{mana_hint}):"
        )
        if untapped_lands:
            lines.append(f"  - 可用(未横置): {_group_lands(untapped_lands)}")
        if tapped_lands:
            lines.append(f"  - 已横置: {_group_lands(tapped_lands)}")

        if non_lands:
            lines.append(f"- 非地永久物 ({len(non_lands)}):")
            for o in non_lands:
                lines.append(
                    "  - " + self._format_object_brief(match, o, include_oracle=include_oracle)
                )
        else:
            lines.append("- 非地永久物: 无")
        return lines

    def _format_timer_summary(self, match: MatchState, seat_id: int) -> str:
        """提取指定玩家的剩余思考时间与绳子数。"""
        p = match.players.get(seat_id, {})
        timeouts = p.get("timeoutCount", 0)
        timer_ids = p.get("timerIds") or []
        active_remain = None
        for tid in timer_ids:
            t = match.timers.get(int(tid))
            if t and t.get("running") and t.get("durationSec"):
                dur = int(t.get("durationSec", 0))
                elap = int(t.get("elapsedSec", 0))
                active_remain = max(0, dur - elap)
                break
        if active_remain is not None:
            return f"计时:{active_remain}s, 绳子:{timeouts}"
        return f"绳子:{timeouts}"

    def _describe_instance_ref(self, match: MatchState, iid: int) -> str:
        """在决策选项中把 instanceId 或 seatId 翻译成简洁可读描述（支持堆叠异能与面朝下盖牌）。"""
        if iid in match.players:
            role = "我方" if iid == match.local_seat_id else "对手"
            name = match.player_names.get(iid, f"Seat{iid}")
            life = match.players[iid].get("lifeTotal", "?")
            return f"{role}({name}, HP:{life})"
        obj = match.game_objects.get(iid) or match.instance_archive.get(iid)
        if not obj:
            return f"#{iid}"

        owner_tag = "我方" if obj.get("controllerSeatId") == match.local_seat_id else "对手"
        if obj.get("type") == "GameObjectType_Ability":
            src_grp = obj.get("objectSourceGrpId")
            src_card = self.card_db.get_card(int(src_grp)) if src_grp else None
            src_name = src_card.display_name if src_card else f"Src#{src_grp}"
            ab_grp = obj.get("grpId")
            ab_text = self.card_db.get_ability_text(
                int(ab_grp or 0), src_card.name_en if src_card else ""
            )
            short_ab = ab_text[:160] + ("..." if len(ab_text) > 160 else "")
            return f"#{iid}[{owner_tag}异能] {src_name}: {short_ab or f'Ability#{ab_grp}'}"

        grp = obj.get("grpId")
        label = self._card_label(grp)
        p = _extract_int_val(obj.get("power"))
        t = _extract_int_val(obj.get("toughness"))
        pt = f" {p}/{t}" if (p is not None and t is not None) else ""
        return f"#{iid}[{owner_tag}] {label}{pt}"

    def _format_stack_object(
        self, match: MatchState, obj: dict[str, Any], *, include_oracle: bool = False
    ) -> str:
        """返回堆叠对象及引擎已提交的目标，保留目标槽和未知对象信息。"""
        text = self._format_object_brief(match, obj, include_oracle=include_oracle)
        instance_id = obj.get("instanceId")
        if not instance_id:
            return text
        annotations = [
            annotation
            for annotation in match.persistent_annotations.values()
            if "AnnotationType_TargetSpec" in annotation.get("type", [])
            and annotation.get("affectorId") == instance_id
        ]
        if not annotations:
            return text

        def target_slot(annotation: dict[str, Any]) -> int:
            """读取目标槽序号，旧日志缺少序号时保持注释顺序。"""
            for detail in annotation.get("details", []):
                values = detail.get("valueInt32", [])
                if detail.get("key") == "index" and values:
                    return _extract_int_val(values[0]) or 0
            return 0

        groups = []
        seen: set[tuple[int, tuple[int, ...]]] = set()
        for annotation in sorted(annotations, key=target_slot):
            affected = annotation.get("affectedIds")
            ids = tuple(
                value
                for item in (affected if isinstance(affected, (list, tuple)) else [])
                if not isinstance(item, bool)
                and (value := _extract_int_val(item)) is not None
                and value > 0
            )
            slot = target_slot(annotation)
            if slot and (slot, ids) in seen:
                continue
            seen.add((slot, ids))
            labels = []
            for target_id in ids:
                label = self._describe_instance_ref(match, target_id)
                if target_id not in match.players and target_id not in match.game_objects:
                    label += "（当前对象不可见）"
                labels.append(label)
            description = "、".join(labels) if labels else ("无" if affected == [] else "未知")
            groups.append((slot, description))
        if len(groups) == 1:
            targets = groups[0][1]
        else:
            targets = "；".join(
                f"槽 {slot or index}: {description}"
                for index, (slot, description) in enumerate(groups, 1)
            )
        first, separator, remaining = text.partition("\n")
        return first + f" | 目标: {targets}" + (separator + remaining if separator else "")

    def _action_ability_source(self, match: MatchState, action: dict[str, Any]) -> CardInfo | None:
        """沿 action 的来源对象查找许可或异能所属牌，无法确认时返回 None。"""
        source_id = _extract_int_val(action.get("sourceId"))
        seen: set[int] = set()
        while source_id and source_id not in seen:
            seen.add(source_id)
            source = match.game_objects.get(source_id) or match.instance_archive.get(source_id)
            if not source:
                break
            source_group = source.get("objectSourceGrpId")
            if not source_group and source.get("type") != "GameObjectType_Ability":
                source_group = source.get("grpId")
            if source_group:
                card = self.card_db.get_card(int(source_group))
                if card:
                    return card
            source_id = _extract_int_val(source.get("objectSourceId"))
        group = action.get("grpId")
        card = self.card_db.get_card(int(group)) if group else None
        if card and int(action.get("abilityGrpId") or 0) in card.ability_map_en:
            return card
        return None

    def format_decision(self, match: MatchState, decision: PendingDecision) -> list[str]:
        """将当前等待玩家响应的 GRE 决策请求格式化为结构化选项清单。"""
        msg = decision.raw_message
        dtype = _short_enum(decision.msg_type, "GREMessageType_")
        prompt_obj = msg.get("prompt") or {}
        prompt_text = self.card_db.get_prompt_text(prompt_obj.get("promptId"))

        lines: list[str] = [
            f"### 当前待决策 [{dtype}] (Decision#{decision.seq}, GS#{decision.game_state_id}, Token: M{match.token_index}-D{decision.seq})"
        ]
        if prompt_text and not prompt_text.startswith("#Deprecated"):
            lines.append(f"- 引擎提示: {prompt_text}")

        if decision.msg_type == "GREMessageType_ActionsAvailableReq":
            actions = (msg.get("actionsAvailableReq") or {}).get("actions") or []
            mana_actions = 0
            non_mana: list[dict[str, Any]] = []
            for a in actions:
                atype_raw = a.get("actionType")
                if atype_raw in (
                    "ActionType_Activate_Mana",
                    "ActionType_FloatMana",
                    "ActionType_Pass",
                ):
                    if atype_raw == "ActionType_Activate_Mana":
                        mana_actions += 1
                else:
                    non_mana.append(a)

            for idx, a in enumerate(non_mana, start=1):
                atype = _short_enum(a.get("actionType"), "ActionType_")
                iid = a.get("instanceId")
                grp = a.get("grpId")
                cost = format_gre_mana_cost(a.get("manaCost"))
                ab_grp = a.get("abilityGrpId")
                card_name = self._card_label(grp) if grp else (f"#{iid}" if iid else "")
                ab_hint = ""
                if ab_grp:
                    source = self._action_ability_source(match, a)
                    t = self.card_db.get_ability_text(int(ab_grp), source.name_en if source else "")
                    if t:
                        if a.get("actionType") == "ActionType_Cast":
                            if source and source.grp_id != grp:
                                ab_hint = (
                                    f" | 施放许可来源: {source.display_name} | 许可: {t[:100]}"
                                )
                            else:
                                label = "施放方式" if source else "施放说明（来源未知）"
                                ab_hint = f" | {label}: {t[:100]}"
                        else:
                            ab_hint = f" | 异能: {t[:100]}"
                cost_str = f" | 费用: {cost}" if cost else ""
                id_str = f" (#{iid})" if iid else ""
                lines.append(f"  - [A{idx}] {atype}: {card_name}{id_str}{cost_str}{ab_hint}")

            lines.append(f"  - [Pass] 让过优先权 (另有 {mana_actions} 个产费横置动作已折叠)")

        elif decision.msg_type == "GREMessageType_AssignDamageReq":
            assigners = (msg.get("assignDamageReq") or {}).get("damageAssigners") or []
            if not assigners:
                lines.append("  - 日志未提供伤害分配明细。")
            for assigner in assigners:
                source = self._describe_instance_ref(match, int(assigner.get("instanceId", 0)))
                total = _extract_int_val(assigner.get("totalDamage"))
                total_label = str(total) if total is not None else "未知"
                lines.append(f"  - 伤害来源: {source} | 可分配伤害: {total_label}")
                allocated = 0
                for assignment in assigner.get("assignments") or []:
                    target = self._describe_instance_ref(
                        match, int(assignment.get("instanceId", 0))
                    )
                    damage = _extract_int_val(assignment.get("assignedDamage")) or 0
                    allocated += damage
                    minimum = _extract_int_val(assignment.get("minDamage"))
                    reference = f" | 引擎参考伤害: {minimum}" if minimum is not None else ""
                    lines.append(f"    - 目标: {target} | 已分配: {damage}{reference}")
                lines.append(f"    - 已分配合计: {allocated} / {total_label}")
                if total is not None:
                    if allocated > total:
                        lines.append(
                            f"    - 分配超出可用伤害 {allocated - total} 点，需要重新核对。"
                        )
                    else:
                        lines.append(f"    - 待分配: {total - allocated}")
            if assigners:
                lines.append("  - 引擎参考伤害不是各目标必须凑满的合计，按本次实际分配限制选择。")

        elif decision.msg_type == "GREMessageType_MulliganReq":
            mull_type = (msg.get("mulliganReq") or {}).get("mulliganType", "London")
            lines.append(f"  - 调度规则: {mull_type}")
            lines.append("  - 可选操作: [Keep 保留起手] / [Mulligan 调度重抓]")

        elif decision.msg_type == "GREMessageType_DeclareAttackersReq":
            req = msg.get("declareAttackersReq") or {}
            # 严格区分 "qualifiedAttackers": [] 与字段缺失，绝不用 or 覆盖空列表！
            attackers = (
                (req.get("qualifiedAttackers") or [])
                if "qualifiedAttackers" in req
                else (req.get("attackers") or [])
            )
            lines.append(f"  - 可宣攻生物 ({len(attackers)} 个):")
            for a in attackers:
                aid = a.get("attackerInstanceId")
                if "legalDamageRecipients" not in a or a.get("legalDamageRecipients") is None:
                    target_desc = "未知目标(字段缺失)"
                else:
                    recs = a.get("legalDamageRecipients") or []
                    rec_strs = []
                    for r in recs:
                        if r.get("playerSystemSeatId"):
                            rec_strs.append(
                                self._describe_instance_ref(match, int(r["playerSystemSeatId"]))
                            )
                        elif r.get("planeswalkerInstanceId"):
                            rec_strs.append(
                                self._describe_instance_ref(match, int(r["planeswalkerInstanceId"]))
                            )
                    target_desc = ", ".join(rec_strs) if rec_strs else "无合法目标"
                lines.append(
                    f"    - {self._describe_instance_ref(match, int(aid))} -> 可攻击: {target_desc}"
                )
            lines.append("  - 可选组合: 选择任意子集宣攻，或不攻击直接跳过。")
            atk_constraints = parse_combat_constraints(msg)
            combat_md = analyze_declare_attackers(match, self.card_db, constraints=atk_constraints)
            if combat_md:
                lines.append("")
                lines.append(combat_md)

        elif decision.msg_type == "GREMessageType_DeclareBlockersReq":
            req = msg.get("declareBlockersReq") or {}
            blockers = req.get("blockers") or []
            lines.append(f"  - 可宣阻配置 ({len(blockers)} 个可用阻挡者):")
            for b in blockers:
                bid = int(b.get("blockerInstanceId", 0))
                atk_ids = [int(x) for x in (b.get("attackerInstanceIds") or [])]
                max_a = int(b.get("maxAttackers", 1) or 1)
                atk_descs = [self._describe_instance_ref(match, x) for x in atk_ids]
                lines.append(
                    f"    - {self._describe_instance_ref(match, bid)} (最多挡{max_a}个) 可阻挡: {', '.join(atk_descs)}"
                )
            lines.append("  - 也可选择不阻挡（承伤）。")
            blk_constraints = parse_combat_constraints(msg)
            combat_md = analyze_declare_blockers(match, self.card_db, constraints=blk_constraints)
            if combat_md:
                lines.append("")
                lines.append(combat_md)

        elif decision.msg_type == "GREMessageType_SelectTargetsReq":
            req = msg.get("selectTargetsReq") or {}
            for slot in req.get("targets") or []:
                min_t = slot.get("minTargets", 1)
                max_t = slot.get("maxTargets", 1)
                tlist = slot.get("targets") or []
                lines.append(f"  - 目标槽#{slot.get('targetIdx', 1)} (需选 {min_t}~{max_t} 个):")
                for t in tlist:
                    tid = int(t.get("targetInstanceId", 0))
                    hl = _short_enum(t.get("highlight"), "HighlightType_")
                    lines.append(f"    - {self._describe_instance_ref(match, tid)} ({hl})")

        elif decision.msg_type == "GREMessageType_SelectNReq":
            req = msg.get("selectNReq") or {}
            min_s = req.get("minSel", 0)
            max_s = req.get("maxSel", 1)
            src = req.get("sourceId")
            ids = req.get("ids") or []
            src_str = f" 来源:{self._describe_instance_ref(match, int(src))}" if src else ""
            lines.append(f"  - 需选择 {min_s}~{max_s} 项{src_str}:")
            ability_opt_count = 0
            for x in ids:
                if req.get("idType") == "IdType_CardGrpId":
                    lines.append(f"    - grpId:{x} {self._card_label(int(x))}")
                else:
                    obj = match.game_objects.get(int(x)) or match.instance_archive.get(int(x))
                    if obj and obj.get("type") == "GameObjectType_Ability":
                        ability_opt_count += 1
                    lines.append(f"    - {self._describe_instance_ref(match, int(x))}")
            if ability_opt_count >= 2:
                lines.append(
                    "  - _MTGA 堆叠顺序提示: 同时触发异能排序中，先放上堆叠的位于堆叠底（后结算），最后放上堆叠的位于堆叠顶（先结算）；若客户端显示「先结算/拖动」列表，按屏幕标注顺序确保想先触发的先结算。_"
                )

        elif decision.msg_type == "GREMessageType_GroupReq":
            req = msg.get("groupReq") or {}
            ctx = _short_enum(req.get("context"), "GroupingContext_")
            src = req.get("sourceId")
            iids = req.get("instanceIds") or []
            specs = req.get("groupSpecs") or []
            src_str = f" 来源:{self._describe_instance_ref(match, int(src))}" if src else ""
            ctx_cn = {
                "Surveil": "谍报/刺探 (Surveil)",
                "Scry": "占卜 (Scry)",
                "LondonMulligan": "伦敦调度放牌库底 (Mulligan)",
            }.get(ctx, ctx or "分组选择")
            lines.append(f"  - 分组类型: **{ctx_cn}**{src_str} | 可见待分配卡牌 ({len(iids)} 张):")
            for x in iids:
                obj = match.game_objects.get(int(x)) or match.instance_archive.get(int(x))
                desc = self._describe_instance_ref(match, int(x))
                extra = ""
                if obj and obj.get("grpId"):
                    c = self.card_db.get_card(int(obj["grpId"]))
                    if c:
                        cost_s = f" {c.mana_cost}" if c.mana_cost else ""
                        rule_s = " | ".join(a.replace("\n", " ") for a in c.abilities_en if a)
                        if len(rule_s) > 100:
                            rule_s = rule_s[:97] + "..."
                        extra = f"{cost_s}" + (f" — {rule_s}" if rule_s else "")
                lines.append(f"    - {desc}{extra}")
            if specs:
                spec_descs = []
                for sp in specs:
                    zt = _short_enum(sp.get("zoneType"), "ZoneType_")
                    szt = _short_enum(sp.get("subZoneType"), "SubZoneType_")
                    lo = sp.get("lowerBound", 0)
                    hi = sp.get("upperBound", len(iids))
                    loc = f"{zt}/{szt}" if szt else zt
                    spec_descs.append(f"{loc}({lo}~{hi}张)")
                lines.append("  - 可分配去向: " + " | ".join(spec_descs))

        elif decision.msg_type == "GREMessageType_PayCostsReq":
            req = msg.get("payCostsReq") or {}
            cost = format_gre_mana_cost(req.get("manaCost"))
            obj_ids = sorted(
                {int(mc["objectId"]) for mc in (req.get("manaCost") or []) if mc.get("objectId")}
            )
            src_info = (
                " | 来源: " + ", ".join(self._describe_instance_ref(match, oid) for oid in obj_ids)
                if obj_ids
                else ""
            )
            opt_tag = (
                "（可选付费：可选择 [支付发动] 或 [Decline 跳过]）"
                if msg.get("allowCancel") == "AllowCancel_Continue"
                else ""
            )
            lines.append(f"  - 需支付费用: **{cost or '参见提示'}**{src_info} {opt_tag}")

        elif decision.msg_type == "GREMessageType_OptionalActionMessage":
            src = (msg.get("optionalActionMessage") or {}).get("sourceId")
            lines.append(
                f"  - 可选触发/动作 (来源: {self._describe_instance_ref(match, int(src)) if src else '见提示'}) -> [Yes 执行] / [No 跳过]"
            )

        elif decision.msg_type == "GREMessageType_OrderReq":
            ids = (msg.get("orderReq") or {}).get("ids") or []
            items = [self._describe_instance_ref(match, int(x)) for x in ids]
            lines.append(f"  - 请排序以下 {len(items)} 项: {', '.join(items)}")
            ability_cnt = sum(
                1
                for x in ids
                if (match.game_objects.get(int(x)) or match.instance_archive.get(int(x)) or {}).get(
                    "type"
                )
                == "GameObjectType_Ability"
            )
            if ability_cnt >= 2:
                lines.append(
                    "  - _MTGA 堆叠排序提示: 堆叠遵循后进先出(LIFO)，请明确指出哪个异能应先结算、哪个后结算。_"
                )

        elif decision.msg_type == "GREMessageType_ChooseStartingPlayerReq":
            lines.append("  - 赢得掷骰！请选择: [Play 先手] / [Draw 后手]")

        return lines

    def _opponent_warnings(self, match: MatchState) -> list[str]:
        """仅按当前对手控制的永久物给出提醒，避免手牌、己方牌或堆叠造成误报。"""
        seat = match.opponent_seat_id()
        if seat is None:
            return []
        names = {
            card.name_en
            for obj in match.get_battlefield_objects(seat)
            if obj.get("grpId") and (card := self.card_db.get_card(int(obj["grpId"])))
        }
        return [
            f"- ⚠️ 本地对手提示（{name}） {text}"
            for name in sorted(names)
            if (text := self.rulings.lookup(name).opponent)
        ]

    def format_oracle_appendix(
        self,
        grp_ids: list[int],
        seen_keywords: set[str] | None = None,
    ) -> tuple[list[str], list[str]]:
        """将指定新出现卡牌的完整英文 Oracle Text 及涉及的新关键字规则格式化为速查附录。

        返回:
            (lines, newly_explained_keywords)
        """
        if not grp_ids:
            return [], []
        lines: list[str] = ["### 新出现卡牌规则速查 (Oracle Appendix)"]
        seen: set[int] = set()
        all_abilities: list[str] = []

        for gid in grp_ids:
            gid_int = int(gid)
            if gid_int in seen:
                continue
            seen.add(gid_int)
            card = self.card_db.get_card(gid_int)
            if not card or not card.oracle_text_en:
                continue
            pt = f" [{card.power}/{card.toughness}]" if (card.power or card.toughness) else ""
            cost = f" {card.mana_cost}" if card.mana_cost else ""
            text_one_line = " | ".join(a for a in card.abilities_en if a)
            lines.append(
                f"  - **{card.display_name}**{cost}{pt} ({card.type_line}): {text_one_line}"
            )
            all_abilities.extend(card.abilities_en)

        if len(lines) == 1:
            return [], []

        kw_entries = self.card_db.glossary.extract_from_abilities(
            all_abilities, exclude_keys=seen_keywords
        )
        explained_kws: list[str] = []
        if kw_entries:
            lines.append("")
            lines.append("### 涉及机制关键字官方规则注解 (Keyword Glossary)")
            for kw_name, kw_rule in kw_entries:
                lines.append(f"  - **{kw_name}**: {kw_rule}")
                explained_kws.append(kw_name)

        return lines, explained_kws

    def format_playbook(self, match: MatchState, *, compact: bool = False) -> list[str]:
        """按注册主牌重新匹配最新笔记，重复套牌只展示开局要点。"""

        def excerpt(text: str) -> str:
            """短版只取完整句，避免截断费用或条件。"""
            if not compact or len(text) <= 200:
                return text
            first = text.splitlines()[0]
            if len(first) <= 200:
                return first
            end = first.rfind("。", 0, 200)
            return (
                first[: end + 1] if end >= 0 else "内容较长，调用 get_my_deck_brief 查看完整笔记。"
            )

        matched_pb = self.playbook_store.find_matching(
            match.registered_deck or match.initial_deck,
            self.card_db,
            event_id=match.event_id,
            commanders=match.commanders,
        )
        if matched_pb is not None:
            pb, sim = matched_pb
            lines = []
            lines.append(f"### 已保存套牌战术指南 (Playbook: {pb.name}, 匹配度 {sim:.0%})")
            if pb.spell_counts:
                lines.append("- 已按牌张数量和地牌结构匹配。仅采用当前牌表支持的路线。")
            else:
                lines.append("- 旧笔记仅按非地牌名匹配，请复核赛制、数量、地牌和关键组件。")
            absent = set(pb.core_card_names) - {
                card.name_en
                for gid in match.initial_deck
                if (card := self.card_db.get_card(gid)) and not card.is_land
            }
            if absent:
                lines.append(
                    "- 笔记中本局未确认的牌：" + "、".join(sorted(absent)) + "。不要按这些牌规划。"
                )
            if pb.key_combos and not absent:
                lines.append(f"- **核心 Combo**: {excerpt(pb.key_combos)}")
            if pb.mulligan_guide:
                lines.append(f"- **调度原则**: {excerpt(pb.mulligan_guide)}")
            if pb.strategy_notes:
                lines.append(f"- **战术要点**: {excerpt(pb.strategy_notes)}")

            if match.best_of_three and pb.matchups:
                lines.append("- 对阵笔记可用：" + "、".join(item.matchup for item in pb.matchups))
                for item in pb.matchups:
                    if match.matchup and item.matchup == match.matchup and item.notes:
                        lines.append(f"- 对阵参考（推测为{item.matchup}）：{excerpt(item.notes)}")
            return lines
        return []

    def format_deck_brief(
        self,
        match: MatchState,
        seen_keywords: set[str] | None = None,
    ) -> tuple[str, list[int], list[str]]:
        """生成开局己方完整套牌 Oracle 简报（含全量去重单卡规则、地牌结构与机制关键字注解）。

        返回:
            (brief_markdown, included_grp_ids, explained_keywords)
        """
        if not match.initial_deck:
            return (
                "尚未捕获到本局初始套牌数据（需等待 ConnectResp 或处于有效对局中）。",
                [],
                [],
            )

        total_main = sum(match.initial_deck.values())
        nonlands: list[tuple[int, int, CardInfo]] = []
        lands: list[tuple[int, int, CardInfo]] = []
        unknowns: list[tuple[int, int]] = []
        all_abilities: list[str] = []
        included_grps: list[int] = []

        for grp_id, cnt in match.initial_deck.most_common():
            card = self.card_db.get_card(grp_id)
            if not card:
                unknowns.append((grp_id, cnt))
                continue
            included_grps.append(grp_id)
            if card.is_land:
                lands.append((grp_id, cnt, card))
            else:
                nonlands.append((grp_id, cnt, card))
                all_abilities.extend(card.abilities_en)

        land_total = sum(cnt for _, cnt, _ in lands)
        spell_total = sum(cnt for _, cnt, _ in nonlands)

        # 按同牌名合并地牌（兼容不同画面的同名圈地/基本地）
        land_by_name: Counter[str] = Counter()
        land_notes: dict[str, str] = {}
        for _, cnt, card in lands:
            land_by_name[card.display_name] += cnt
            if card.display_name not in land_notes and card.abilities_en:
                # 过滤最基础的 "{T}: Add {X}."，保留功能地的特殊异能
                special = [
                    a
                    for a in card.abilities_en
                    if not re.fullmatch(r"\{T\}: Add \{[WUBRGC]\}\.", a)
                ]
                if special:
                    land_notes[card.display_name] = " | ".join(special)
                    all_abilities.extend(special)

        lines: list[str] = [
            f"## 己方套牌情报 (Deck Brief) | 赛制: {match.event_id or 'Unknown'} | 主牌 {total_main} 张（咒语 {spell_total} / 地牌 {land_total}）",
            "_根据已识别牌张判断赢法和互动数量，缺失信息请勿自行补全。_",
            "",
            f"### 非地咒语 ({spell_total} 张 / {len(nonlands)} 种)",
        ]

        for grp_id, cnt, card in nonlands:
            pt = f" [{card.power}/{card.toughness}]" if (card.power or card.toughness) else ""
            cost = f" {card.mana_cost}" if card.mana_cost else ""
            oracle = " | ".join(a for a in card.abilities_en if a)
            lines.append(
                f"- **{cnt}× {card.display_name}**{cost}{pt} ({card.type_line}, grpId:{grp_id})"
            )
            if oracle:
                lines.append(f"  - Oracle: {oracle}")

        lines.append("")
        lines.append(f"### 地牌与法术力基础 ({land_total} 张)")
        for name, cnt in land_by_name.most_common():
            note = land_notes.get(name, "")
            if note:
                lines.append(f"- **{cnt}× {name}**: {note}")
            else:
                lines.append(f"- **{cnt}× {name}**")

        if match.commanders:
            lines.append("")
            lines.append("### 指挥官 (Commander)")
            for gid in match.commanders:
                c = self.card_db.get_card(gid)
                if c:
                    included_grps.append(gid)
                    lines.append(
                        f"- **{c.display_name}** {c.mana_cost}: {' | '.join(c.abilities_en)}"
                    )
                    all_abilities.extend(c.abilities_en)

        if match.sideboard:
            lines.append("")
            lines.append(f"### 备牌 ({sum(match.sideboard.values())} 张)")
            for gid, cnt in match.sideboard.most_common():
                c = self.card_db.get_card(gid)
                if c:
                    lines.append(f"- {cnt}× {c.display_name} {c.mana_cost} (grpId:{gid})")

        if unknowns:
            lines.append(f"- 未识别 grpIds: {unknowns}")

        kw_entries = self.card_db.glossary.extract_from_abilities(
            all_abilities, exclude_keys=seen_keywords
        )
        explained_kws: list[str] = []
        if kw_entries:
            lines.append("")
            lines.append("### 套牌机制关键字官方规则注解 (Keyword Glossary)")
            for kw_name, kw_rule in kw_entries:
                lines.append(f"- **{kw_name}**: {kw_rule}")
                explained_kws.append(kw_name)

        # 按当前主牌触发相关互动提示。
        auto_insights = analyze_deck_auto_insights(match, self.card_db)
        for name in sorted({card.name_en for _, _, card in nonlands + lands}):
            if note := self.rulings.lookup(name).note:
                auto_insights.append(f"本地注释（{name}） {note}")
        if auto_insights:
            lines.append("")
            lines.append("### 套牌参考信息（需核对当前盘面）")
            for ins in auto_insights:
                lines.append(f"- {ins}")

        strategy = self.format_playbook(match)
        if strategy:
            lines.extend(["", *strategy])
        elif nonlands and not unknowns and not self.infer_limited_expansion(match)[0]:
            lines.append("- 未匹配到战术笔记。先处理当前决策，空闲时可按本局牌表生成 Playbook。")

        exp, fmt = self.infer_limited_expansion(match)
        if exp and self.seventeen_lands is not None:
            source = (
                "活动"
                if extract_expansion_from_event(match.event_id)
                else "牌表推测，请核实系列和赛制"
            )
            lines.extend(
                [
                    "",
                    f"### 🃏 限制赛参考（{source}） {exp} / {fmt}",
                    f"- 仅在确认系列后按需调用 `get_set_combat_tricks(expansion='{exp}', event_format='{fmt}')`，结合实际开放法术力评估可能的响应。",
                ]
            )

        return "\n".join(lines), included_grps, explained_kws

    def format_snapshot(
        self,
        match: MatchState,
        verbosity: str = "compact",
        inline_oracle_grp_ids: list[int] | None = None,
        seen_keywords: set[str] | None = None,
        hint_fetch_deck_brief: bool = False,
        out_explained_keywords: list[str] | None = None,
    ) -> str:
        """生成面向 LLM 的紧凑对局盘面快照。

        参数:
            match: 当前对局状态。
            verbosity: "compact"（默认，最省 Token）或 "full"（附带场上/手牌规则摘要和完整坟场/放逐）。
            inline_oracle_grp_ids: 可选，自动附在快照末尾的未见过卡牌英文规则列表，省去二次查卡调用。
            seen_keywords: 可选，本局已注解过的关键字集合（自动跳过重复注解）。
            hint_fetch_deck_brief: 若为 True 且存在初始套牌，提示 AI 开局先拉一次己方全套牌 Oracle。
        """
        if not match.gre_message_count and not match.match_id:
            return "当前未检测到进行中的 MTGA 对局。请确认游戏正在对局中且已开启 Detailed Logs，或使用 load_replay_log 加载历史日志。"

        include_oracle = verbosity == "full"
        my_seat = match.local_seat_id or 1
        opp_seat = match.opponent_seat_id() or (2 if my_seat == 1 else 1)

        my_p = match.players.get(my_seat, {})
        opp_p = match.players.get(opp_seat, {})
        my_name = match.player_names.get(my_seat, f"Seat{my_seat}")
        opp_name = match.player_names.get(opp_seat, f"Seat{opp_seat}")

        turn_num = match.turn_info.get("turnNumber", 0)
        phase = _short_enum(match.turn_info.get("phase"), "Phase_")
        step = _short_enum(match.turn_info.get("step"), "Step_")
        active = match.turn_info.get("activePlayer")
        priority = match.turn_info.get("priorityPlayer")
        decision_p = match.turn_info.get("decisionPlayer")

        def _who(seat: Any) -> str:
            if seat is None:
                return "-"
            return "我方" if int(seat) == my_seat else "对手"

        my_hand = match.get_zone_objects("ZoneType_Hand", my_seat)
        opp_hand_zone = match.get_zone_by_type("ZoneType_Hand", opp_seat)
        opp_hand_count = len((opp_hand_zone or {}).get("objectInstanceIds", []))
        opp_known_hand = [
            o for o in match.get_zone_objects("ZoneType_Hand", opp_seat) if o.get("grpId")
        ]

        my_gy = match.get_zone_objects("ZoneType_Graveyard", my_seat)
        opp_gy = match.get_zone_objects("ZoneType_Graveyard", opp_seat)
        exile_all = match.get_zone_objects("ZoneType_Exile")
        revealed_all = match.get_zone_objects("ZoneType_Revealed")
        stack_objs = match.get_zone_objects("ZoneType_Stack")

        remaining_deck, my_lib_count = match.get_remaining_deck()
        opp_lib_zone = match.get_zone_by_type("ZoneType_Library", opp_seat)
        opp_lib_count = len((opp_lib_zone or {}).get("objectInstanceIds", []))

        lines: list[str] = []
        lines.append(
            f"## MTGA 对局快照 | 赛制: {match.event_id or 'Unknown'} | 状态: {match.room_state} | GS#{match.game_state_id}"
        )
        lines.append(
            f"- **回合**: 第 {turn_num} 回合 | **阶段**: {phase}{('/' + step) if step else ''} "
            f"| **主动玩家**: {_who(active)} | **优先权**: {_who(priority)} | **待决策方**: {_who(decision_p)}"
        )
        lines.append(
            f"- **我方 ({my_name}, Seat {my_seat})**: 生命 **{my_p.get('lifeTotal', '?')}** | "
            f"手牌 {len(my_hand)} | 牌库 {my_lib_count} | 坟场 {len(my_gy)} | {self._format_timer_summary(match, my_seat)}"
        )
        lines.append(
            f"- **对手 ({opp_name}, Seat {opp_seat})**: 生命 **{opp_p.get('lifeTotal', '?')}** | "
            f"手牌 {opp_hand_count} | 牌库 {opp_lib_count} | 坟场 {len(opp_gy)} | {self._format_timer_summary(match, opp_seat)}"
        )

        # 堆叠（最关键：LIFO 逆序展示，最顶层最先结算）
        if stack_objs:
            lines.append("")
            lines.append(f"### 堆叠 (Stack, 共 {len(stack_objs)} 项，由顶至底依次结算)")
            for idx, o in enumerate(reversed(stack_objs), start=1):
                ctrl = "我方" if o.get("controllerSeatId") == my_seat else "对手"
                lines.append(
                    f"  {idx}. [{ctrl}] " + self._format_stack_object(match, o, include_oracle=True)
                )

        # 我方手牌
        lines.append("")
        lines.append(f"### 我方手牌 ({len(my_hand)} 张)")
        if my_hand:
            for o in my_hand:
                lines.append(
                    "  - " + self._format_object_brief(match, o, include_oracle=include_oracle)
                )
        else:
            lines.append("  - (空)")

        if opp_known_hand:
            lines.append(f"### 对手已知/展示过的手牌 ({len(opp_known_hand)} / {opp_hand_count})")
            for o in opp_known_hand:
                lines.append("  - " + self._format_object_brief(match, o, include_oracle=False))

        # 战场
        lines.append("")
        lines.append(f"### 我方战场 ({my_name})")
        lines.extend(self._format_battlefield(match, my_seat, include_oracle=include_oracle))

        lines.append("")
        lines.append(f"### 对手战场 ({opp_name})")
        lines.extend(self._format_battlefield(match, opp_seat, include_oracle=include_oracle))

        # 坟场 & 放逐摘要
        def _format_pile(title: str, objs: list[dict[str, Any]], limit: int) -> None:
            if not objs:
                return
            lines.append("")
            lines.append(f"### {title} ({len(objs)} 张)")
            shown = objs if include_oracle else objs[-limit:]
            if len(shown) < len(objs):
                lines.append(f"  - (仅展示最近 {limit} 张，传 verbosity='full' 查看全部)")
            for o in shown:
                lines.append("  - " + self._format_object_brief(match, o, include_oracle=False))

        _format_pile("我方坟场", my_gy, limit=12)
        _format_pile("对手坟场", opp_gy, limit=12)
        if revealed_all:
            _format_pile("揭示区 (Revealed)", revealed_all, limit=8)
        if exile_all:
            _format_pile("放逐区 (Exile)", exile_all, limit=8)

        # 限制赛实时对手留费诡计雷达（仅在对手手牌≥1 且留有未横置地时亮起）
        radar_line = self._build_live_trick_radar_line(match)
        if radar_line:
            lines.append("")
            lines.append(radar_line)

        lines.extend(self._opponent_warnings(match))
        # 当前待决策动作
        if match.pending_decision is not None:
            lines.append("")
            lines.extend(self.format_decision(match, match.pending_decision))
        else:
            lines.append("")
            lines.append("### 当前待决策: 无（等待对手操作或事件结算中）")

        # 若开局尚未拉取过全套牌情报，提示 AI 优先调用一次 get_my_deck_brief()
        if hint_fetch_deck_brief and match.initial_deck:
            lines.append("")
            lines.append(
                "> 💡 **开局提示**: 尚未加载己方全套牌 Oracle，建议先调用 1 次 `get_my_deck_brief()` 核对本局牌表与关键字规则。"
            )

        # 自动附带新出现非地卡牌的完整英文规则及关键字注解，消除二次查卡往返延迟
        if inline_oracle_grp_ids and not include_oracle:
            appendix, explained_kws = self.format_oracle_appendix(
                inline_oracle_grp_ids, seen_keywords=seen_keywords
            )
            if out_explained_keywords is not None and explained_kws:
                out_explained_keywords.extend(explained_kws)
            if appendix:
                lines.append("")
                lines.extend(appendix)

        # 附注牌库校验提示
        if match.initial_deck:
            calc_total = sum(remaining_deck.values())
            if calc_total != my_lib_count:
                lines.append(
                    f"⚠️ 牌库数量相差 {abs(calc_total - my_lib_count)} 张，构成未确认，不宜据此精算。"
                )
            lines.append("")
            lines.append(
                f"_牌库追踪: 初始 {sum(match.initial_deck.values())} 张 -> 推算剩余 {calc_total} 张 (GRE 报告 {my_lib_count} 张)_"
            )

        return "\n".join(lines)

    def format_prethink_brief(
        self,
        match: MatchState,
        reason: str,
        inline_oracle_grp_ids: list[int] | None = None,
        seen_keywords: set[str] | None = None,
        out_explained_keywords: list[str] | None = None,
    ) -> str:
        """生成对手回合“预思考简报”，让 AI 在轮到我方之前就提前算好下回合最优路线与避坑点。"""
        base = self.format_snapshot(
            match,
            verbosity="compact",
            inline_oracle_grp_ids=inline_oracle_grp_ids,
            seen_keywords=seen_keywords,
            out_explained_keywords=out_explained_keywords,
        )
        remaining, lib_count = match.get_remaining_deck()
        pop = sum(remaining.values()) or lib_count
        land_cnt = sum(
            cnt for gid, cnt in remaining.items() if (c := self.card_db.get_card(gid)) and c.is_land
        )
        p_land = hypergeometric_at_least_one(pop, land_cnt, 1)

        my_seat = match.local_seat_id or 1
        my_hand = match.get_zone_objects("ZoneType_Hand", my_seat)
        hand_lands = [
            self._card_label(o.get("grpId"))
            for o in my_hand
            if "CardType_Land" in (o.get("cardTypes") or [])
        ]
        my_bf_lands = [
            o
            for o in match.get_battlefield_objects(my_seat)
            if "CardType_Land" in (o.get("cardTypes") or [])
        ]
        known_library = (
            bool(remaining)
            and sum(remaining.values()) == lib_count
            and all(self.card_db.get_card(gid) for gid in remaining)
        )
        land_odds = f"{p_land:.0%}" if known_library else "未知"

        header = [
            f"# ⚡ 预思考触发 (Pre-computation) — {reason}",
            f"- **当前资源**: 场上 {len(my_bf_lands)} 地，手牌 {len(hand_lands)} 地。下抽为地的估计概率 {land_odds}。",
            "- 结合横进、产色限制、额外法术力来源与已知互动，简述下一拍预案。抓牌或盘面变化后重新核对。",
            "",
        ]
        return "\n".join(header) + base

    def format_deck_odds(self, match: MatchState, query: str | None = None, draws: int = 1) -> str:
        """格式化己方剩余牌库组成、抽牌概率与对手已曝光牌表。"""
        remaining, lib_count = match.get_remaining_deck()
        total_rem = sum(remaining.values())

        lines: list[str] = ["## 牌库追踪与抽牌概率分析"]
        if not match.initial_deck:
            lines.append("- 未捕获到 ConnectResp 初始套牌数据（请确认日志包含开局阶段）。")
        else:
            land_count = 0
            non_land_count = 0
            unknown_count = 0
            entries: list[tuple[int, int, CardInfo | None]] = []
            for grp_id, cnt in remaining.most_common():
                card = self.card_db.get_card(grp_id)
                if not card:
                    unknown_count += cnt
                elif card.is_land:
                    land_count += cnt
                else:
                    non_land_count += cnt
                entries.append((grp_id, cnt, card))

            def probability(count: int) -> str:
                """数据不完整时不输出貌似精确的命中率。"""
                if total_rem != lib_count or unknown_count or not total_rem:
                    return "未知"
                return f"{hypergeometric_at_least_one(total_rem, count, draws):.1%}"

            if total_rem != lib_count:
                lines.append(f"⚠️ 牌库数量相差 {abs(total_rem - lib_count)} 张，暂不计算概率。")
            if unknown_count:
                lines.append(f"⚠️ 未识别 {unknown_count} 张，不计入地或非地，暂不计算概率。")
            lines.append(
                f"- **己方剩余牌库**: 推算 {total_rem} 张 (GRE 实际 {lib_count} 张) | "
                f"地牌 {land_count} 张 ({probability(land_count)}) / 非地咒语 {non_land_count} 张 ({probability(non_land_count)}) "
                f"[未来 {draws} 抽至少 1 张]"
            )

            if query:
                q_lower = query.lower()
                matched_cnt = 0
                matched_lines: list[str] = []
                for grp_id, cnt, card in entries:
                    haystack = (
                        f"{card.name_en} {card.name_zh} {card.type_line} {card.oracle_text_en}"
                        if card
                        else str(grp_id)
                    ).lower()
                    if q_lower in haystack:
                        matched_cnt += cnt

                        matched_lines.append(
                            f"  - {card.display_name if card else grp_id} ×{cnt} (未来{draws}抽命中率: {probability(cnt)})"
                        )

                lines.append(
                    f"- **关键词 `{query}` 匹配汇总**: 剩余 {matched_cnt} 张 | 未来 {draws} 抽命中率: **{probability(matched_cnt)}**"
                )
                lines.extend(matched_lines or ["  - 无匹配剩余卡牌"])
            else:
                lines.append("- **剩余牌表明细**:")
                for grp_id, cnt, card in entries:
                    label = card.display_name if card else f"Card#{grp_id}"
                    cost = f" {card.mana_cost}" if (card and card.mana_cost) else ""
                    lines.append(
                        f"  - {cnt}× {label}{cost} (grpId:{grp_id}, {draws}抽概率 {probability(cnt)})"
                    )

        opp_seen = match.get_opponent_revealed_cards()
        lines.append("")
        lines.append(f"### 对手已曝光牌表 (至少 {sum(opp_seen.values())} 张 / {len(opp_seen)} 种)")
        if opp_seen:
            for grp_id, cnt in opp_seen.most_common():
                card = self.card_db.get_card(grp_id)
                label = card.display_name if card else f"Card#{grp_id}"
                cost = f" {card.mana_cost}" if (card and card.mana_cost) else ""
                lines.append(f"  - ≥{cnt}× {label}{cost} (grpId:{grp_id})")
        else:
            lines.append("  - 暂未见到对手卡牌")

        return "\n".join(lines)


class SnapshotDeltaTracker:
    """同回合安全保守增量快照（Delta Snapshot）生成器，显著削减长会话上下文膨胀。"""

    def __init__(self, max_consecutive_deltas: int = 3) -> None:
        self.max_consecutive_deltas = max_consecutive_deltas
        self._last_match_id: str = ""
        self._last_turn: int = -1
        self._base_gs_id: int = 0
        self._consecutive_deltas: int = 0
        self._last_state: dict[str, Any] | None = None

    def reset(self) -> None:
        """重置基线状态（下一次必输出完整快照）。"""
        self._last_match_id = ""
        self._last_turn = -1
        self._base_gs_id = 0
        self._consecutive_deltas = 0
        self._last_state = None

    def _capture_state(self, match: MatchState, formatter: StateFormatter) -> dict[str, Any]:
        """捕获当前盘面中手牌、战场、坟场、放逐区全部对象的规范化指纹用于无损 Diff 比较。"""
        my_seat = match.local_seat_id or 1
        opp_seat = match.opponent_seat_id() or (2 if my_seat == 1 else 1)

        def _zone_map(objs: list[dict[str, Any]]) -> dict[int, str]:
            return {
                int(o["instanceId"]): formatter._format_object_brief(match, o, include_oracle=False)
                for o in objs
            }

        opp_hand_cnt = len(
            (match.get_zone_by_type("ZoneType_Hand", opp_seat) or {}).get("objectInstanceIds", [])
        )
        return {
            "match_id": match.game_key,
            "gs_id": match.game_state_id,
            "turn": int(match.turn_info.get("turnNumber", 0)),
            "my_hp": match.players.get(my_seat, {}).get("lifeTotal"),
            "opp_hp": match.players.get(opp_seat, {}).get("lifeTotal"),
            "my_hand": _zone_map(match.get_zone_objects("ZoneType_Hand", my_seat)),
            "opp_hand_cnt": opp_hand_cnt,
            "my_bf": _zone_map(match.get_battlefield_objects(my_seat)),
            "opp_bf": _zone_map(match.get_battlefield_objects(opp_seat)),
            "my_gy": _zone_map(match.get_zone_objects("ZoneType_Graveyard", my_seat)),
            "opp_gy": _zone_map(match.get_zone_objects("ZoneType_Graveyard", opp_seat)),
            "exile": _zone_map(match.get_zone_objects("ZoneType_Exile")),
        }

    def record_full_snapshot(self, match: MatchState, formatter: StateFormatter) -> None:
        """在发送了完整快照后更新基线。"""
        snap = self._capture_state(match, formatter)
        self._last_match_id = snap["match_id"]
        self._last_turn = snap["turn"]
        self._base_gs_id = snap["gs_id"]
        self._consecutive_deltas = 0
        self._last_state = snap

    def try_build_delta(
        self,
        match: MatchState,
        formatter: StateFormatter,
        inline_oracle_grp_ids: list[int] | None = None,
        seen_keywords: set[str] | None = None,
        out_explained_keywords: list[str] | None = None,
    ) -> str | None:
        """尝试生成同回合增量快照（含坟场与放逐区具体内容 Diff）；剧变或超上限自动回退完整快照。"""
        cur = self._capture_state(match, formatter)
        prev = self._last_state

        if (
            prev is None
            or cur["match_id"] != self._last_match_id
            or cur["turn"] != self._last_turn
            or cur["turn"] <= 0
            or self._consecutive_deltas >= self.max_consecutive_deltas
        ):
            return None

        changes: list[str] = []
        if cur["my_hp"] != prev["my_hp"] or cur["opp_hp"] != prev["opp_hp"]:
            changes.append(
                f"- **血量更新**: 我方 {prev['my_hp']}→**{cur['my_hp']}** | 对手 {prev['opp_hp']}→**{cur['opp_hp']}**"
            )
        if cur["opp_hand_cnt"] != prev["opp_hand_cnt"]:
            changes.append(f"- **对手手牌**: {prev['opp_hand_cnt']} → {cur['opp_hand_cnt']} 张")

        def _diff_zone(label: str, old_map: dict[int, str], new_map: dict[int, str]) -> int:
            cnt = 0
            for iid, desc in new_map.items():
                if iid not in old_map:
                    changes.append(f"- **{label}新增**: {desc}")
                    cnt += 1
                elif old_map[iid] != desc:
                    changes.append(f"- **{label}状态变更**: {desc}")
                    cnt += 1
            for iid, desc in old_map.items():
                if iid not in new_map:
                    changes.append(f"- **{label}离场**: {desc}")
                    cnt += 1
            return cnt

        mut_cnt = (
            _diff_zone("我方手牌", prev["my_hand"], cur["my_hand"])
            + _diff_zone("我方战场", prev["my_bf"], cur["my_bf"])
            + _diff_zone("对手战场", prev["opp_bf"], cur["opp_bf"])
            + _diff_zone("我方坟场", prev["my_gy"], cur["my_gy"])
            + _diff_zone("对手坟场", prev["opp_gy"], cur["opp_gy"])
            + _diff_zone("放逐区", prev["exile"], cur["exile"])
        )
        # 发生大规模清场/全复活/大磨牌等剧变时，自动切回完整快照以绝对防盲
        if mut_cnt > 8:
            return None

        my_seat = match.local_seat_id or 1
        opp_seat = match.opponent_seat_id() or (2 if my_seat == 1 else 1)
        phase = _short_enum(match.turn_info.get("phase"), "Phase_")
        step = _short_enum(match.turn_info.get("step"), "Step_")
        my_mana = formatter._get_untapped_land_mana_options(match, my_seat)
        opp_mana = formatter._get_untapped_land_mana_options(match, opp_seat)

        def _fmt_mana(opts: list[set[str]]) -> str:
            if not opts:
                return "0费"
            cols = sorted(
                {c for s in opts for c in s if c in "WUBRG"}, key=lambda c: "WUBRG".index(c)
            )
            return f"{len(opts)}费[{''.join(cols) or 'C'}]"

        lines: list[str] = [
            f"## MTGA 增量快照 (Delta · T{cur['turn']} {phase}{('/' + step) if step else ''} | 基准 GS#{self._base_gs_id} → GS#{match.game_state_id})",
            f"- **血量**: 我方 **{cur['my_hp']}** vs 对手 **{cur['opp_hp']}** | **未横置地**: 我方 {_fmt_mana(my_mana)} / 对手 {_fmt_mana(opp_mana)} | 手牌: 我方 {len(cur['my_hand'])} / 对手 {cur['opp_hand_cnt']} | 坟场: {len(cur['my_gy'])}/{len(cur['opp_gy'])}",
            "_（未列出的本回合战场、手牌、坟场与放逐区对象保持与基准帧一致）_",
        ]

        if changes:
            lines.append("")
            lines.append("### 本拍变动")
            lines.extend(changes)

        stack_objs = match.get_zone_objects("ZoneType_Stack")
        if stack_objs:
            lines.append("")
            lines.append(f"### 堆叠 (Stack, {len(stack_objs)} 项，由顶至底)")
            for idx, o in enumerate(reversed(stack_objs), start=1):
                ctrl = "我方" if o.get("controllerSeatId") == my_seat else "对手"
                lines.append(
                    f"  {idx}. [{ctrl}] "
                    + formatter._format_stack_object(match, o, include_oracle=True)
                )

        radar_line = formatter._build_live_trick_radar_line(match)
        if radar_line:
            lines.append("")
            lines.append(radar_line)

        lines.extend(formatter._opponent_warnings(match))
        if match.pending_decision is not None:
            lines.append("")
            lines.extend(formatter.format_decision(match, match.pending_decision))

        if inline_oracle_grp_ids:
            appendix, explained_kws = formatter.format_oracle_appendix(
                inline_oracle_grp_ids, seen_keywords=seen_keywords
            )
            if out_explained_keywords is not None and explained_kws:
                out_explained_keywords.extend(explained_kws)
            if appendix:
                lines.append("")
                lines.extend(appendix)

        self._last_state = cur
        self._consecutive_deltas += 1
        return "\n".join(lines)
