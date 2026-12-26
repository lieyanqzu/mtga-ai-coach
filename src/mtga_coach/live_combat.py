"""MTGA 实战确定性战斗精算器（白名单可信度 + 全局两阶段战斗 + 生成器单次遍历 + GRE 目标与阻挡约束）。"""

from __future__ import annotations

import itertools
import re
from dataclasses import dataclass
from typing import Any, Iterator

from mtga_coach.card_db import CardDatabase
from mtga_coach.engine.combat import (
    CombatConstraints,
    Creature,
    life_utility,
    resolve_global_combat,
)
from mtga_coach.state_store import (
    ABILITY_LIST_KEYS,
    MatchState,
    _extract_int_val,
    extract_ability_id,
)


@dataclass(frozen=True)
class CombatAttackAnalysis:
    """结构化宣攻精算结果（便于单元测试直接断言数学结论，与展示文案彻底解耦）。"""

    confidence: str  # EXACT | PREDICTED | CONDITIONAL | APPROXIMATE | UNKNOWN
    search_complete: bool
    rules_complete: bool
    guaranteed_lethal: bool
    lethal_attackers: tuple[str, ...] = ()
    lethal_min_damage: int = 0
    best_value_attackers: tuple[str, ...] = ()
    best_value_damage: int = 0
    missing_stats: tuple[int, ...] = ()
    unresolved_abilities: tuple[int, ...] = ()
    markdown: str = ""


@dataclass(frozen=True)
class CombatBlockAnalysis:
    """结构化宣阻精算结果（便于单元测试直接断言数学结论，与展示文案彻底解耦）。"""

    confidence: str  # EXACT | PREDICTED | CONDITIONAL | APPROXIMATE | UNKNOWN
    search_complete: bool
    rules_complete: bool
    no_block_hp: int
    best_defender_hp: int
    net_damage_taken: int
    own_lost: int
    opp_killed: int
    best_pairs: tuple[tuple[str, str], ...] = ()
    missing_stats: tuple[int, ...] = ()
    unresolved_abilities: tuple[int, ...] = ()
    markdown: str = ""


# 已完整建模的 10 种标准战斗关键字（整段精确白名单匹配）
_EXACT_COMBAT_KEYWORDS: dict[str, str] = {
    "flying": "flying",
    "reach": "reach",
    "first strike": "first_strike",
    "double strike": "double_strike",
    "deathtouch": "deathtouch",
    "trample": "trample",
    "menace": "menace",
    "lifelink": "lifelink",
    "indestructible": "indestructible",
    "vigilance": "vigilance",
}

# 真正完全不影响单次无咒语战斗伤害与阻挡合法性的纯静态关键字白名单（不含 defender/skulk/bushido/flanking/exalted！）
_PURE_NON_COMBAT_KEYWORDS: set[str] = {
    "haste",
    "flash",
    "hexproof",
    "shroud",
}


def _human_creature_name(c: Creature) -> str:
    """提取适合玩家一眼看懂的完整中文牌名+攻防（优先括号内中文名，兼容纯英文牌）。"""
    m = re.search(r"\(([^()]+)\)$", c.name.strip())
    if m:
        return f"{m.group(1)}({c.power}/{c.toughness})"
    return f"{c.name}({c.power}/{c.toughness})"


def parse_standalone_keywords(
    ability_lines: list[str],
) -> tuple[frozenset[str], bool, bool]:
    """采用严格白名单解析生物自身关键字，返回 (own_combat_keywords, has_defender, rules_complete)。

    设计原则（绝不漏网）：
    - 仅当整行全部词段均落在【已完整建模战斗关键字 + 纯非战斗静态关键字 + defender】白名单内，才判定 rules_complete=True；
    - 任何普通英文规则句子（如 "Other creatures you control have flying."、"Skulk"、"Whenever ... attacks"、触发异能、启动异能等）
      都会将 rules_complete 置为 False（降级为 CONDITIONAL），且绝不误提取其内部出现的关键字词！
    """
    kws: set[str] = set()
    has_defender = False
    rules_complete = True

    for raw in ability_lines:
        for line in str(raw).splitlines():
            clean = line.strip().rstrip(".")
            if not clean:
                continue

            # 含句号、冒号、破折号或超长的行属于完整规则句/异能，不视为独立关键字行，标记 rules_complete=False
            if "." in clean or ":" in clean or "—" in clean or len(clean) > 70:
                rules_complete = False
                continue

            parts = [p.strip().lower() for p in re.split(r"[,;]", clean) if p.strip()]
            if not parts:
                continue

            all_known = True
            line_kws: list[str] = []
            line_def = False
            for p in parts:
                if p in _EXACT_COMBAT_KEYWORDS:
                    line_kws.append(_EXACT_COMBAT_KEYWORDS[p])
                elif p == "defender":
                    line_def = True
                elif p in _PURE_NON_COMBAT_KEYWORDS:
                    continue
                else:
                    all_known = False
                    break

            if all_known:
                kws.update(line_kws)
                if line_def:
                    has_defender = True
            else:
                rules_complete = False

    return frozenset(kws), has_defender, rules_complete


def _extract_creature_from_obj(
    obj: dict[str, Any],
    card_db: CardDatabase,
    attacks_player: bool = True,
) -> tuple[Creature | None, bool, bool, list[int]]:
    """将 GRE GameObject 转换为 Creature，返回 (creature, has_defender, rules_complete, unresolved_ability_ids)。

    严格执行：凡是 uniqueAbilities 存在缺失 grpId 或在本地卡牌库中查不到规则文本的异能，
    立刻将 rules_complete 置为 False 并记录至 unresolved_ability_ids，绝不静默跳过误报 EXACT！
    """
    p = _extract_int_val(obj.get("power"))
    t = _extract_int_val(obj.get("toughness"))
    if p is None or t is None:
        return None, False, False, []

    iid = int(obj.get("instanceId", 0))
    grp_id = obj.get("grpId")
    card = card_db.get_card(int(grp_id)) if grp_id else None
    if card is None and grp_id != 3:
        name = f"Card#{grp_id}"
        text_chunks: list[str] = []
        base_complete = False
    else:
        name = card.display_name if card else "Face-Down 2/2"
        text_chunks = list(card.abilities_en) if (card and card.abilities_en) else []
        base_complete = True

    unresolved_ab_ids: list[int] = []
    seen_dynamic_ab_ids: set[int] = set()
    for ab_key in ABILITY_LIST_KEYS:
        raw_list = obj.get(ab_key)
        if not isinstance(raw_list, list):
            continue
        for ua in raw_list:
            agid = extract_ability_id(ua)
            if not agid:
                base_complete = False
                unresolved_ab_ids.append(0)
                continue
            if agid in seen_dynamic_ab_ids:
                continue
            seen_dynamic_ab_ids.add(agid)
            ab_t = card_db.get_ability_text(agid)
            if not ab_t:
                base_complete = False
                unresolved_ab_ids.append(agid)
                continue
            text_chunks.append(ab_t)

    kws, has_defender, kw_rules_complete = parse_standalone_keywords(text_chunks)
    dmg_marked = max(0, int(obj.get("damage", 0) or 0))

    return (
        Creature(
            cid=f"#{iid}",
            name=name,
            power=p,
            toughness=t,
            keywords=kws,
            tapped=bool(obj.get("isTapped")),
            summoning_sick=bool(obj.get("hasSummoningSickness")),
            attacks_player=attacks_player,
            marked_damage=dmg_marked,
        ),
        has_defender,
        base_complete and kw_rules_complete,
        unresolved_ab_ids,
    )


def _iter_legal_assignments_gen(
    attackers: list[Creature],
    blockers: list[Creature],
    legal_blocks: dict[int, frozenset[int]] | None = None,
) -> Iterator[tuple[int, ...]]:
    """生成器方式按高攻优先顺序流式枚举防御方合法阻挡分配（零预分配列表开销）。"""
    if not blockers or not attackers:
        yield tuple(-1 for _ in blockers)
        return

    atk_order = sorted(
        range(len(attackers)),
        key=lambda i: (
            -(
                (attackers[i].power if attackers[i].attacks_player else 0)
                * (2 if "double_strike" in attackers[i].keywords else 1)
            )
        ),
    )

    choices_per_blocker: list[list[int]] = []
    for b in blockers:
        opts: list[int] = []
        for a_idx in atk_order:
            a = attackers[a_idx]
            if legal_blocks is not None and b.instance_id is not None and a.instance_id is not None:
                if a.instance_id in legal_blocks.get(b.instance_id, frozenset()):
                    opts.append(a_idx)
            elif b.can_block(a):
                opts.append(a_idx)
        opts.append(-1)
        choices_per_blocker.append(opts)

    menace_indices = [i for i, a in enumerate(attackers) if "menace" in a.keywords]
    for assign in itertools.product(*choices_per_blocker):
        if menace_indices:
            ok = True
            for mi in menace_indices:
                if assign.count(mi) == 1:
                    ok = False
                    break
            if not ok:
                continue
        yield assign


def check_guaranteed_lethal(
    attackers: list[Creature],
    blockers: list[Creature],
    def_hp: int,
    legal_blocks: dict[int, frozenset[int]] | None = None,
    max_states: int = 2000,
) -> tuple[bool, bool, int]:
    """独立早停必杀验证器（流式生成器，遇到任意让防御方存活的阻挡立刻终止并返回 False）。"""
    min_dmg = 10**9
    checked = 0
    all_dist_exact = True
    for assign in _iter_legal_assignments_gen(attackers, blockers, legal_blocks=legal_blocks):
        if checked >= max_states:
            return False, False, (0 if min_dmg == 10**9 else min_dmg)
        checked += 1
        ok, new_hp, _dl, _ak, _dvl, _avk, dist_exact = resolve_global_combat(
            attackers, blockers, assign, def_hp, legal_blocks=legal_blocks
        )
        if not ok:
            continue
        dmg_net = def_hp - new_hp
        if dmg_net < min_dmg:
            min_dmg = dmg_net
        # 只要找到一个让防御方存活的阻挡（且该阻挡下的伤害分配已精确校验），必杀立刻证伪！
        if new_hp > 0 and dist_exact:
            return False, True, min_dmg
        if not dist_exact:
            all_dist_exact = False

    if not all_dist_exact:
        return False, False, (0 if min_dmg == 10**9 else min_dmg)
    return True, True, (0 if min_dmg == 10**9 else min_dmg)


def _evaluate_attack_subset_single_pass(
    attackers: list[Creature],
    blockers: list[Creature],
    def_hp: int,
    legal_blocks: dict[int, frozenset[int]] | None = None,
    max_states: int = 2000,
) -> dict[str, Any]:
    """单次流式遍历同时算出必杀状态、保底伤害、最优防御分配、双方价值交换与分配搜索完整度。"""
    best_def_score = -1e18
    best_def_state: tuple[int, int, int, int, float, float, tuple[int, ...]] = (
        def_hp,
        0,
        0,
        0,
        0.0,
        0.0,
        tuple(-1 for _ in blockers),
    )
    min_guaranteed_dmg = 10**9
    defender_can_survive = False
    complete = True
    checked = 0

    for assign in _iter_legal_assignments_gen(attackers, blockers, legal_blocks=legal_blocks):
        if checked >= max_states:
            complete = False
            break
        checked += 1

        ok, new_hp, def_lost, atk_killed, def_val_lost, atk_val_killed, dist_exact = (
            resolve_global_combat(attackers, blockers, assign, def_hp, legal_blocks=legal_blocks)
        )
        if not ok:
            continue
        if not dist_exact:
            complete = False

        dmg_net = def_hp - new_hp
        if dmg_net < min_guaranteed_dmg:
            min_guaranteed_dmg = dmg_net
        if new_hp > 0:
            defender_can_survive = True

        def_score = life_utility(new_hp) + atk_val_killed - def_val_lost
        if def_score > best_def_score:
            best_def_score = def_score
            best_def_state = (
                new_hp,
                dmg_net,
                atk_killed,
                def_lost,
                atk_val_killed,
                def_val_lost,
                assign,
            )

    is_lethal = complete and not defender_can_survive and checked > 0
    return {
        "complete": complete,
        "is_lethal": is_lethal,
        "min_guaranteed_dmg": 0 if min_guaranteed_dmg == 10**9 else min_guaranteed_dmg,
        "best_def_new_hp": best_def_state[0],
        "dmg_vs_best_def": best_def_state[1],
        "my_lost": best_def_state[2],
        "opp_killed": best_def_state[3],
        "my_val_lost": best_def_state[4],
        "opp_val_killed": best_def_state[5],
        "best_assign": best_def_state[6],
    }


def compute_declare_attackers_analysis(
    match: MatchState,
    card_db: CardDatabase,
    qualified_attacker_iids: list[int] | None = None,
    constraints: CombatConstraints | None = None,
) -> CombatAttackAnalysis | None:
    """计算结构化宣攻精算对象（供测试直接断言数学结论，并生成格式化 Markdown）。"""
    my_seat = match.local_seat_id or 1
    opp_seat = match.opponent_seat_id() or (2 if my_seat == 1 else 1)
    opp_hp = int(match.players.get(opp_seat, {}).get("lifeTotal", 20) or 20)

    gre_authoritative = False
    legal_player_targets: dict[int, frozenset[int]] | None = None
    unknown_target_set: frozenset[int] = frozenset()

    if constraints is not None and constraints.legal_attackers is not None:
        qual_set: frozenset[int] | None = constraints.legal_attackers
        legal_player_targets = constraints.legal_player_targets
        unknown_target_set = constraints.unknown_target_attackers
        gre_authoritative = True
    elif qualified_attacker_iids is not None:
        qual_set = frozenset(int(x) for x in qualified_attacker_iids)
        gre_authoritative = True
    else:
        qual_set = None

    if qual_set is not None and len(qual_set) == 0:
        return None

    my_bf = match.get_battlefield_objects(my_seat)
    attackers: list[Creature] = []
    missing_creatures: list[int] = []
    unresolved_abs: list[int] = []
    rules_complete = True

    for o in my_bf:
        iid = int(o.get("instanceId", 0))
        if "CardType_Creature" not in (o.get("cardTypes") or []):
            continue
        if qual_set is not None and iid not in qual_set:
            continue
        if qual_set is None and (o.get("isTapped") or o.get("hasSummoningSickness")):
            continue

        can_hit_player = True
        if iid in unknown_target_set:
            can_hit_player = True
            rules_complete = False
        elif legal_player_targets is not None:
            can_hit_player = opp_seat in legal_player_targets.get(iid, frozenset())

        c, has_def, c_rules_ok, u_abs = _extract_creature_from_obj(
            o, card_db, attacks_player=can_hit_player
        )
        rules_complete = rules_complete and c_rules_ok
        unresolved_abs.extend(u_abs)
        if c is None:
            missing_creatures.append(iid)
            continue
        if c.power <= 0:
            continue
        if qual_set is None and has_def:
            continue
        if not can_hit_player:
            continue

        attackers.append(c)

    blockers: list[Creature] = []
    for o in match.get_battlefield_objects(opp_seat):
        iid = int(o.get("instanceId", 0))
        if "CardType_Creature" not in (o.get("cardTypes") or []):
            continue
        if o.get("isTapped"):
            continue
        c, _has_def, c_rules_ok, u_abs = _extract_creature_from_obj(o, card_db)
        rules_complete = rules_complete and c_rules_ok
        unresolved_abs.extend(u_abs)
        if c is None:
            missing_creatures.append(iid)
            continue
        blockers.append(c)

    if missing_creatures:
        ids_s = ", ".join(f"#{i}" for i in sorted(set(missing_creatures)))
        md = (
            f"### ⚔️ 确定性宣攻精算 [UNKNOWN]\n"
            f"- ⚠️ 场上存在未能解析攻防数据的生物（{ids_s}），无法确认必杀或最优交换，请直接依据盘面人工判断。"
        )
        return CombatAttackAnalysis(
            confidence="UNKNOWN",
            search_complete=False,
            rules_complete=False,
            guaranteed_lethal=False,
            missing_stats=tuple(sorted(set(missing_creatures))),
            unresolved_abilities=tuple(sorted(set(unresolved_abs))),
            markdown=md,
        )

    if not attackers:
        return None

    attackers.sort(key=lambda c: c.cid)
    blockers.sort(key=lambda c: c.cid)

    if len(attackers) > 5 or len(blockers) > 4:
        unblocked_sum = sum(
            a.power * (2 if "double_strike" in a.keywords else 1) for a in attackers
        )
        md = (
            f"⚔️ **战斗概览 [APPROXIMATE]**: 我方 {len(attackers)} 只可攻玩家 (空场满攻 {unblocked_sum}) "
            f"vs 对手 {len(blockers)} 只未横置阻挡（场面生物过多未穷举，请重点核对飞行/延势与防白送）"
        )
        return CombatAttackAnalysis(
            confidence="APPROXIMATE",
            search_complete=False,
            rules_complete=rules_complete,
            guaranteed_lethal=False,
            unresolved_abilities=tuple(sorted(set(unresolved_abs))),
            markdown=md,
        )

    lethal_subsets: list[tuple[list[Creature], int]] = []
    lethal_proof_complete = False
    all_complete = True
    best_value_score = -1e18
    best_value_item: tuple[list[Creature], int, int, int, int] | None = None
    best_dmg_item: tuple[list[Creature], int, int, int, int] | None = None

    for mask in range(1, 1 << len(attackers)):
        sub = [attackers[i] for i in range(len(attackers)) if (mask >> i) & 1]
        ev = _evaluate_attack_subset_single_pass(sub, blockers, opp_hp, max_states=2000)
        all_complete = all_complete and ev["complete"]
        if ev["is_lethal"] and ev["complete"]:
            lethal_subsets.append((sub, ev["min_guaranteed_dmg"]))
            lethal_proof_complete = True

        max_unblocked_dmg = sum(a.power * (2 if "double_strike" in a.keywords else 1) for a in sub)
        dmg_net = ev["dmg_vs_best_def"]
        my_lost = ev["my_lost"]
        opp_killed = ev["opp_killed"]

        atk_score = (
            dmg_net * 1.0 + ev["opp_val_killed"] - ev["my_val_lost"] * 1.15 - len(sub) * 0.05
        )
        if atk_score > best_value_score:
            best_value_score = atk_score
            best_value_item = (sub, dmg_net, max_unblocked_dmg, my_lost, opp_killed)

        if (
            best_dmg_item is None
            or dmg_net > best_dmg_item[1]
            or (dmg_net == best_dmg_item[1] and my_lost < best_dmg_item[3])
        ):
            best_dmg_item = (sub, dmg_net, max_unblocked_dmg, my_lost, opp_killed)

    # 独立判定单条必杀路线的完整度：即使其他无关地面组合被截断，
    # 只要存在一条规则完整且自身全部合法阻挡已完整证毕的必杀子集，仍可确认 EXACT 必杀！
    has_exact_proven_lethal = lethal_proof_complete and rules_complete and gre_authoritative
    if has_exact_proven_lethal:
        confidence = "EXACT"
        conf_note = "GRE 权威约束 · 必杀路线完整证毕 · 假设对手无手牌瞬间诡计"
    elif not all_complete:
        confidence = "APPROXIMATE"
        conf_note = "部分路线搜索已截断，仅供参考"
    elif not rules_complete:
        confidence = "CONDITIONAL"
        conf_note = "存在未解析异能或未建模触发/静态规则，仅基于当前面板攻防与标准关键字"
    elif not gre_authoritative:
        confidence = "PREDICTED"
        conf_note = "主阶段提前预测 · 缺少 GRE 战阶权威约束"
    else:
        confidence = "EXACT"
        conf_note = "GRE 权威约束 · 全局两阶段完整搜索 · 假设对手无手牌瞬间诡计"

    def _fmt_sub(sub: list[Creature]) -> str:
        return " + ".join(f"{_human_creature_name(c)}[{c.cid}]" for c in sub)

    lines: list[str] = [f"### ⚔️ 确定性宣攻精算 [{confidence}] ({conf_note})"]
    l_atks: tuple[str, ...] = ()
    l_min_dmg = 0

    if lethal_subsets and lethal_proof_complete:
        lethal_subsets.sort(key=lambda x: (len(x[0]), -x[1]))
        l_sub, l_min_dmg = lethal_subsets[0]
        l_atks = tuple(c.cid for c in l_sub)
        if has_exact_proven_lethal:
            lines.append(
                f"- 🎯 **确定必杀 (Guaranteed Lethal)**: 宣攻 `{_fmt_sub(l_sub)}` -> 对手任何合法阻挡均至少掉 **{l_min_dmg}** 血 (当前 {opp_hp} 血，直接获胜)！"
            )
            return CombatAttackAnalysis(
                confidence="EXACT",
                search_complete=True,
                rules_complete=True,
                guaranteed_lethal=True,
                lethal_attackers=l_atks,
                lethal_min_damage=l_min_dmg,
                best_value_attackers=l_atks,
                best_value_damage=l_min_dmg,
                unresolved_abilities=tuple(sorted(set(unresolved_abs))),
                markdown="\n".join(lines),
            )
        lines.append(
            f"- 🎯 **面板必杀 ({confidence} Lethal · 需核对特殊异能)**: 宣攻 `{_fmt_sub(l_sub)}` -> 面板结算至少掉 **{l_min_dmg}** 血 (当前 {opp_hp} 血)"
        )

    bv_atks: tuple[str, ...] = ()
    bv_dmg = 0
    if best_value_item is not None and best_value_score > 0.1:
        sub, dmg, max_d, ml, ok = best_value_item
        bv_atks = tuple(c.cid for c in sub)
        bv_dmg = dmg
        lines.append(
            f"- **稳健价值线**: 宣攻 `{_fmt_sub(sub)}` -> 对手最优阻挡打 **{dmg}** 血 (不挡打 {max_d} | 我方损 {ml} / 杀敌 {ok})"
        )
    elif not lethal_subsets:
        lines.append(
            "- **稳健价值线**: 建议 **全员留守不攻**（当前任何进攻组合在对手最优阻挡下均无净收益）"
        )

    if (
        best_dmg_item is not None
        and best_value_item is not None
        and [c.cid for c in best_dmg_item[0]] != [c.cid for c in best_value_item[0]]
        and best_dmg_item[1] > best_value_item[1]
    ):
        sub, dmg, max_d, ml, ok = best_dmg_item
        lines.append(
            f"- **激进抢血线**: 宣攻 `{_fmt_sub(sub)}` -> 最优阻挡打 **{dmg}** 血 (不挡打 {max_d} | 代价: 我方损 {ml} / 杀敌 {ok})"
        )

    return CombatAttackAnalysis(
        confidence=confidence,
        search_complete=all_complete,
        rules_complete=rules_complete,
        guaranteed_lethal=False,
        lethal_attackers=l_atks,
        lethal_min_damage=l_min_dmg,
        best_value_attackers=bv_atks,
        best_value_damage=bv_dmg,
        unresolved_abilities=tuple(sorted(set(unresolved_abs))),
        markdown="\n".join(lines),
    )


def analyze_declare_attackers(
    match: MatchState,
    card_db: CardDatabase,
    qualified_attacker_iids: list[int] | None = None,
    constraints: CombatConstraints | None = None,
) -> str:
    """返回宣攻精算 Markdown 字符串。"""
    res = compute_declare_attackers_analysis(
        match, card_db, qualified_attacker_iids=qualified_attacker_iids, constraints=constraints
    )
    return res.markdown if res is not None else ""


def compute_declare_blockers_analysis(
    match: MatchState,
    card_db: CardDatabase,
    constraints: CombatConstraints | None = None,
) -> CombatBlockAnalysis | None:
    """计算结构化宣阻精算对象（供测试直接断言最终血量/存活/可信度，并生成 Markdown）。"""
    my_seat = match.local_seat_id or 1
    opp_seat = match.opponent_seat_id() or (2 if my_seat == 1 else 1)
    my_hp = int(match.players.get(my_seat, {}).get("lifeTotal", 20) or 20)

    legal_blocks = constraints.legal_blocks if constraints is not None else None
    has_extra_multi_block = bool(
        constraints and any(v > 1 for v in constraints.max_blocks.values())
    )

    attackers: list[Creature] = []
    missing_creatures: list[int] = []
    unresolved_abs: list[int] = []
    rules_complete = not has_extra_multi_block
    for o in match.get_battlefield_objects(opp_seat):
        iid = int(o.get("instanceId", 0))
        atk_st = str(o.get("attackState") or "")
        if atk_st and atk_st != "AttackState_None":
            target_id = (o.get("attackInfo") or {}).get("targetId")
            if target_id is None:
                # 缺失攻击目标时保守按攻击我方玩家估算，但严格降级 rules_complete=False（绝不报 EXACT！）
                rules_complete = False
                hits_me = True
            else:
                hits_me = int(target_id) == my_seat
            c, _has_def, c_rules_ok, u_abs = _extract_creature_from_obj(
                o, card_db, attacks_player=hits_me
            )
            rules_complete = rules_complete and c_rules_ok
            unresolved_abs.extend(u_abs)
            if c is None:
                missing_creatures.append(iid)
                continue
            attackers.append(c)

    blockers: list[Creature] = []
    for o in match.get_battlefield_objects(my_seat):
        iid = int(o.get("instanceId", 0))
        if "CardType_Creature" not in (o.get("cardTypes") or []):
            continue
        if legal_blocks is not None:
            if iid not in legal_blocks or not legal_blocks[iid]:
                continue
        elif o.get("isTapped"):
            continue
        c, _has_def, c_rules_ok, u_abs = _extract_creature_from_obj(o, card_db)
        rules_complete = rules_complete and c_rules_ok
        unresolved_abs.extend(u_abs)
        if c is None:
            missing_creatures.append(iid)
            continue
        blockers.append(c)

    if missing_creatures:
        ids_s = ", ".join(f"#{i}" for i in sorted(set(missing_creatures)))
        md = (
            f"### ⚔️ 确定性宣阻精算 [UNKNOWN]\n"
            f"- ⚠️ 场上存在未能解析攻防数据的生物（{ids_s}），无法确认最优阻挡，请直接依据盘面人工判断。"
        )
        return CombatBlockAnalysis(
            confidence="UNKNOWN",
            search_complete=False,
            rules_complete=False,
            no_block_hp=my_hp,
            best_defender_hp=my_hp,
            net_damage_taken=0,
            own_lost=0,
            opp_killed=0,
            missing_stats=tuple(sorted(set(missing_creatures))),
            unresolved_abilities=tuple(sorted(set(unresolved_abs))),
            markdown=md,
        )

    if not attackers or not blockers:
        return None
    if len(attackers) > 5 or len(blockers) > 4:
        return None

    attackers.sort(key=lambda c: c.cid)
    blockers.sort(key=lambda c: c.cid)

    ev = _evaluate_attack_subset_single_pass(
        attackers, blockers, my_hp, legal_blocks=legal_blocks, max_states=2000
    )
    _, no_blk_hp, _, _, _, _, _ = resolve_global_combat(
        attackers, blockers, tuple(-1 for _ in blockers), my_hp, legal_blocks=legal_blocks
    )

    # 与宣攻完全一致的可信度判定：APPROXIMATE > CONDITIONAL > PREDICTED > EXACT
    if not ev["complete"]:
        confidence = "APPROXIMATE"
        conf_note = "搜索或多重阻挡伤害分配已截断，仅供参考"
    elif not rules_complete:
        confidence = "CONDITIONAL"
        conf_note = "存在未解析异能或未建模规则，仅按面板攻防与合法关系计算"
    elif legal_blocks is None:
        confidence = "PREDICTED"
        conf_note = "预测模式 · 缺少 GRE 权威阻挡列表"
    else:
        confidence = "EXACT"
        conf_note = "GRE 权威约束 · 全局两阶段与合法伤害分配完整搜索"

    pair_tuples: list[tuple[str, str]] = []
    pair_descs: list[str] = []
    for b_idx, a_idx in enumerate(ev["best_assign"]):
        if a_idx >= 0:
            b = blockers[b_idx]
            a = attackers[a_idx]
            pair_tuples.append((b.cid, a.cid))
            pair_descs.append(
                f"{_human_creature_name(b)}[{b.cid}] 挡 {_human_creature_name(a)}[{a.cid}]"
            )
    assign_desc = "、".join(pair_descs) if pair_descs else "全员不阻挡"

    lines = [f"### ⚔️ 确定性宣阻精算 [{confidence}] ({conf_note})"]
    lines.append(
        f"- **全不阻挡后果**: 我方血量 {my_hp} → **{no_blk_hp}**"
        + ("（🚨 直接致命！）" if no_blk_hp <= 0 else "")
    )
    lines.append(
        f"- **最优合法阻挡**: `{assign_desc}` -> 我方剩 **{ev['best_def_new_hp']}** 血 "
        f"(净承伤 {ev['dmg_vs_best_def']} | 我方损 {ev['opp_killed']} / 杀敌 {ev['my_lost']})"
    )
    return CombatBlockAnalysis(
        confidence=confidence,
        search_complete=ev["complete"],
        rules_complete=rules_complete,
        no_block_hp=no_blk_hp,
        best_defender_hp=ev["best_def_new_hp"],
        net_damage_taken=ev["dmg_vs_best_def"],
        own_lost=ev["opp_killed"],
        opp_killed=ev["my_lost"],
        best_pairs=tuple(pair_tuples),
        unresolved_abilities=tuple(sorted(set(unresolved_abs))),
        markdown="\n".join(lines),
    )


def analyze_declare_blockers(
    match: MatchState,
    card_db: CardDatabase,
    constraints: CombatConstraints | None = None,
) -> str:
    """返回宣阻精算 Markdown 字符串。"""
    res = compute_declare_blockers_analysis(match, card_db, constraints=constraints)
    return res.markdown if res is not None else ""
