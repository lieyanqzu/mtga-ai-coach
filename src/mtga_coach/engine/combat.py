"""万智牌确定性全局战斗结算内核（全局先攻步 -> SBA 胜负检查 -> 全局普通步）与统一 GRE 约束解析。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class Creature:
    """战斗模拟用的生物实体（支持完整关键异能、横置、召唤失调与防御目标信息）。"""

    cid: str  # 例如 "#101"
    name: str
    power: int
    toughness: int
    keywords: frozenset[str] = frozenset()
    tapped: bool = False
    summoning_sick: bool = False
    # 宣阻阶段记录该进攻生物是否正在攻击玩家（False 代表正在攻击鹏洛客/战役，不计入玩家掉血）
    attacks_player: bool = True
    # 战阶前已经标记在生物身上的伤害（CR 702.19b：不灭生物已有致命伤时践踏需分 0 点，全额穿透！）
    marked_damage: int = 0

    @property
    def instance_id(self) -> int | None:
        """从 '#101' 提取整数 instanceId（若无则返回 None）。"""
        s = self.cid.lstrip("#")
        return int(s) if s.isdigit() else None

    @property
    def material_value(self) -> float:
        """按面板攻防与强力关键字估算生物的场面临界价值。"""
        base = 1.5 + max(0, self.power) * 0.65 + max(0, self.toughness) * 0.45
        if "flying" in self.keywords:
            base += 0.8
        if "deathtouch" in self.keywords:
            base += 0.9
        if "double_strike" in self.keywords:
            base += max(0, self.power) * 0.5
        if "lifelink" in self.keywords:
            base += 0.6
        if "indestructible" in self.keywords:
            base += 1.5
        return base

    @property
    def label(self) -> str:
        kw_en = {
            "flying": "Flying",
            "reach": "Reach",
            "first_strike": "First strike",
            "double_strike": "Double strike",
            "deathtouch": "Deathtouch",
            "trample": "Trample",
            "menace": "Menace",
            "lifelink": "Lifelink",
            "indestructible": "Indestructible",
            "vigilance": "Vigilance",
        }
        tags: list[str] = [f"{self.power}/{self.toughness}"]
        kws = [kw_en[k] for k in sorted(self.keywords) if k in kw_en]
        if kws:
            tags.append(", ".join(kws))
        if self.tapped:
            tags.append("横置")
        if self.summoning_sick:
            tags.append("失调")
        return f"{self.cid} {self.name} [{' | '.join(tags)}]"

    def can_block(self, attacker: Creature) -> bool:
        """本地规则判断该阻挡者能否合法阻挡指定进攻者（优先服从外部 GRE CombatConstraints）。"""
        if self.tapped:
            return False
        if "flying" in attacker.keywords:
            return "flying" in self.keywords or "reach" in self.keywords
        return True


@dataclass(frozen=True)
class CombatConstraints:
    """来自 MTGA GRE 引擎的权威战斗约束（统一封装，避免多处解析不一致）。"""

    legal_attackers: frozenset[int] | None = None  # None=预测模式；空集=0个合法攻击者
    legal_player_targets: dict[int, frozenset[int]] | None = (
        None  # attacker_iid -> 可攻击的 playerSeatIds
    )
    unknown_target_attackers: frozenset[int] = (
        frozenset()
    )  # GRE 缺失 legalDamageRecipients 字段的攻击者
    legal_blocks: dict[int, frozenset[int]] | None = None  # blocker_iid -> 可阻挡的 attacker_iids
    max_blocks: dict[int, int] = field(default_factory=dict)  # blocker_iid -> maxAttackers


def parse_combat_constraints(raw_gre_message: dict[str, Any]) -> CombatConstraints:
    """统一解析 GRE DeclareAttackersReq / DeclareBlockersReq 权威约束。

    关键细节：
    1. 严格检查 `"qualifiedAttackers" in req`（不用 `or`），防止空列表 `[]` 被 `attackers` 覆盖；
    2. 严格区分 `legalDamageRecipients` 缺失（记录进 unknown_target_attackers 并降级可信度）vs 显式空列表/仅鹏洛客！
    """
    mtype = raw_gre_message.get("type", "")
    if mtype == "GREMessageType_DeclareAttackersReq":
        req = raw_gre_message.get("declareAttackersReq") or {}
        if "qualifiedAttackers" in req:
            atks = req.get("qualifiedAttackers") or []
        else:
            atks = req.get("attackers") or []

        legal_atks: set[int] = set()
        legal_players: dict[int, frozenset[int]] = {}
        unknown_targets: set[int] = set()
        for a in atks:
            aid = a.get("attackerInstanceId")
            if aid is None:
                continue
            aid_int = int(aid)
            legal_atks.add(aid_int)
            if "legalDamageRecipients" not in a or a.get("legalDamageRecipients") is None:
                unknown_targets.add(aid_int)
                continue
            p_targets: set[int] = set()
            for rec in a.get("legalDamageRecipients") or []:
                ps = rec.get("playerSystemSeatId")
                if ps is not None:
                    p_targets.add(int(ps))
            legal_players[aid_int] = frozenset(p_targets)
        return CombatConstraints(
            legal_attackers=frozenset(legal_atks),
            legal_player_targets=legal_players,
            unknown_target_attackers=frozenset(unknown_targets),
        )

    if mtype == "GREMessageType_DeclareBlockersReq":
        req = raw_gre_message.get("declareBlockersReq") or {}
        blockers = req.get("blockers") or []
        legal_blocks: dict[int, frozenset[int]] = {}
        max_blocks: dict[int, int] = {}
        for b in blockers:
            bid = b.get("blockerInstanceId")
            if bid is None:
                continue
            bid_int = int(bid)
            legal_blocks[bid_int] = frozenset(int(x) for x in (b.get("attackerInstanceIds") or []))
            max_blocks[bid_int] = int(b.get("maxAttackers", 1) or 1)
        return CombatConstraints(
            legal_blocks=legal_blocks,
            max_blocks=max_blocks,
        )

    return CombatConstraints()


def life_utility(hp: int) -> float:
    """严格连续单调递增的生命值效用函数：残血每点血权重更高，绝无断崖反转。"""
    if hp <= 0:
        return -10000.0
    return min(hp, 6) * 2.0 + max(hp - 6, 0) * 1.0


def _is_creature_dead(c: Creature, dmg: int, dt: bool) -> bool:
    if "indestructible" in c.keywords:
        return False
    if dt and dmg > 0:
        return True
    return dmg >= c.toughness


def simulate_combat_exchange(
    attacker: Creature,
    blockers: list[Creature],
) -> tuple[int, int, int, bool, list[bool]]:
    """兼容旧接口的单对多战斗结算（委托给统一的全局两阶段战斗内核）。"""
    atk_dmg = 0
    atk_dt = False
    blk_dmg = [0] * len(blockers)
    blk_dt = [False] * len(blockers)
    total_player_dmg = 0
    total_atk_ll = 0
    total_def_ll = 0

    def _step(is_fs: bool) -> None:
        nonlocal atk_dmg, atk_dt, total_player_dmg, total_atk_ll, total_def_ll
        if not blockers:
            strikes = (
                is_fs
                and ("first_strike" in attacker.keywords or "double_strike" in attacker.keywords)
            ) or (
                not is_fs
                and (
                    "first_strike" not in attacker.keywords or "double_strike" in attacker.keywords
                )
            )
            if strikes and attacker.power > 0:
                if attacker.attacks_player:
                    total_player_dmg += attacker.power
                if "lifelink" in attacker.keywords:
                    total_atk_ll += attacker.power
            return

        atk_alive = not _is_creature_dead(attacker, atk_dmg, atk_dt)
        atk_strikes = atk_alive and (
            (
                is_fs
                and ("first_strike" in attacker.keywords or "double_strike" in attacker.keywords)
            )
            or (
                not is_fs
                and (
                    "first_strike" not in attacker.keywords or "double_strike" in attacker.keywords
                )
            )
        )
        alive_blks = [
            i for i, b in enumerate(blockers) if not _is_creature_dead(b, blk_dmg[i], blk_dt[i])
        ]

        if atk_strikes and attacker.power > 0:
            rem = attacker.power
            has_dt = "deathtouch" in attacker.keywords
            for i in alive_blks:
                if rem <= 0:
                    break
                b = blockers[i]
                # CR 702.2c & 702.19b：跨伤害步骤时，先前步骤的死触标记不会减少当前新步骤的分配门槛！
                rem_t = max(0, b.toughness - blk_dmg[i])
                need = 0 if rem_t == 0 else (1 if has_dt else rem_t)
                assign = (
                    min(rem, need)
                    if ("trample" in attacker.keywords or i != alive_blks[-1])
                    else rem
                )
                blk_dmg[i] += assign
                if assign > 0 and has_dt:
                    blk_dt[i] = True
                if "lifelink" in attacker.keywords:
                    total_atk_ll += assign
                rem -= assign
            if rem > 0 and "trample" in attacker.keywords:
                if attacker.attacks_player:
                    total_player_dmg += rem
                if "lifelink" in attacker.keywords:
                    total_atk_ll += rem

        for i in alive_blks:
            b = blockers[i]
            b_strikes = (
                is_fs and ("first_strike" in b.keywords or "double_strike" in b.keywords)
            ) or (not is_fs and ("first_strike" not in b.keywords or "double_strike" in b.keywords))
            if b_strikes and b.power > 0:
                atk_dmg += b.power
                if "deathtouch" in b.keywords:
                    atk_dt = True
                if "lifelink" in b.keywords:
                    total_def_ll += b.power

    has_fs = (
        "first_strike" in attacker.keywords
        or "double_strike" in attacker.keywords
        or any("first_strike" in b.keywords or "double_strike" in b.keywords for b in blockers)
    )
    if has_fs:
        _step(True)
    _step(False)
    return (
        total_player_dmg,
        total_atk_ll,
        total_def_ll,
        _is_creature_dead(attacker, atk_dmg, atk_dt),
        [_is_creature_dead(b, blk_dmg[i], blk_dt[i]) for i, b in enumerate(blockers)],
    )


def _generate_blocker_damage_distributions(
    attacker: Creature,
    alive_blks: list[int],
    blockers: list[Creature],
    blk_dmg: list[int],
    blk_dt: list[bool],
    max_combos: int = 36,
) -> tuple[list[tuple[tuple[int, ...], int]], bool]:
    """为单个被多重阻挡的攻击者精确枚举合法伤害分配方案（遵循 CR 510.1c & 702.19b）。

    返回:
        (distributions, is_exact_complete)
        每项为 (damages_per_blocker_tuple, trample_dmg_to_player)。
    """
    power = max(0, attacker.power)
    n = len(alive_blks)
    if power == 0 or n == 0:
        return [(tuple(0 for _ in alive_blks), 0)], True

    has_dt = "deathtouch" in attacker.keywords
    has_trample = "trample" in attacker.keywords

    # 每个阻挡者在当前伤害步骤所需的“致命伤害门槛”（CR 702.2c & 702.19b）：
    # 若已标记伤害 >= toughness 则剩需 0 点；否则死触在本步骤需再分 1 点（不跨伤害步骤沿用旧 blk_dt！）
    needs = []
    for bi in alive_blks:
        rem_t = max(0, blockers[bi].toughness - blk_dmg[bi])
        if rem_t == 0:
            needs.append(0)
        elif has_dt:
            needs.append(1)
        else:
            needs.append(rem_t)

    # 先按精确组合数学检查总分配数是否在预算内（无践踏时优先聚焦“有效致命分配+集中火力”，小规模全枚举）
    results: list[tuple[tuple[int, ...], int]] = []
    seen: set[tuple[tuple[int, ...], int]] = set()
    complete = True

    def _add(dmgs: tuple[int, ...], trample: int) -> None:
        item = (dmgs, trample)
        if item not in seen:
            seen.add(item)
            results.append(item)

    if has_trample:
        # 践踏合法穿透条件：必须先给每个阻挡者分配至少 need[i] 点致命伤，多余部分才可穿透给玩家！
        total_need = sum(needs)
        if power >= total_need:
            _add(tuple(needs), power - total_need)

    # 小规模精确枚举整数分配（4只阻挡者×3攻也仅 C(6,3)=20 种，远低于 36 上限！）
    if (n <= 3 and power <= 8) or (n == 4 and power <= 4):
        cur = [0] * n

        def _enum(idx: int, rem: int) -> None:
            nonlocal complete
            if not complete:
                return
            if idx == n - 1:
                cur[idx] = rem
                _add(tuple(cur), 0)
                if len(results) >= max_combos:
                    complete = False
                return
            for v in range(rem + 1):
                cur[idx] = v
                _enum(idx + 1, rem - v)
                if not complete:
                    return

        _enum(0, power)
        if complete:
            return results, True

    # 超出全枚举预算时，使用修正后的启发式策略集合（严格跳过不灭生物的击杀优先级！）
    complete = False
    for mode in ("kill_lifelink_mortal", "kill_high_value_mortal", "kill_most_mortal"):
        order = sorted(
            range(n),
            key=lambda pos: (
                # 不灭生物无法被伤害消灭 -> 击杀优先级排最后！
                1 if "indestructible" in blockers[alive_blks[pos]].keywords else 0,
                0
                if (
                    mode == "kill_lifelink_mortal"
                    and "lifelink" in blockers[alive_blks[pos]].keywords
                    and needs[pos] <= power
                )
                else 1,
                0 if needs[pos] <= power else 1,
                (
                    -blockers[alive_blks[pos]].material_value
                    if mode == "kill_high_value_mortal"
                    else needs[pos]
                ),
                needs[pos],
                blockers[alive_blks[pos]].cid,
            ),
        )
        dmgs = [0] * n
        rem = power
        for k, pos in enumerate(order):
            if rem <= 0:
                break
            assign = rem if (k == n - 1 and not has_trample) else min(rem, needs[pos])
            dmgs[pos] = assign
            rem -= assign
        trample_out = rem if (has_trample and all(dmgs[i] >= needs[i] for i in range(n))) else 0
        if rem > 0 and trample_out == 0:
            dmgs[order[0]] += rem
        _add(tuple(dmgs), trample_out)

    return results, complete


def resolve_global_combat(
    attackers: list[Creature],
    blockers: list[Creature],
    assignment: tuple[int, ...],
    def_hp: int,
    legal_blocks: dict[int, frozenset[int]] | None = None,
    max_dist_branches: int = 48,
) -> tuple[bool, int, int, int, float, float, bool]:
    """严格遵循 CR 510.1c / 510.4 / 704.5a 的排列不变全局两阶段战斗结算内核。

    对小规模多重阻挡完整枚举合法伤害分配，攻击方取对防御方最坏（自身最有利，尤其是能直接致死）的分配！

    返回:
        (is_legal, new_def_hp, def_lost_cnt, atk_killed_cnt, def_val_lost, atk_val_killed, dist_exact)
    """
    n_atk = len(attackers)
    grouped: list[list[int]] = [[] for _ in range(n_atk)]
    for b_idx, a_idx in enumerate(assignment):
        if a_idx == -1:
            continue
        b = blockers[b_idx]
        a = attackers[a_idx]
        if legal_blocks is not None and b.instance_id is not None and a.instance_id is not None:
            if a.instance_id not in legal_blocks.get(b.instance_id, frozenset()):
                return False, def_hp, 99, 0, 999.0, 0.0, True
        elif not b.can_block(a):
            return False, def_hp, 99, 0, 999.0, 0.0, True
        grouped[a_idx].append(b_idx)

    for a_idx, b_list in enumerate(grouped):
        if "menace" in attackers[a_idx].keywords and len(b_list) == 1:
            return False, def_hp, 99, 0, 999.0, 0.0, True
        # 组内按阻挡者 cid 稳定排序，100% 消除输入数组顺序影响
        b_list.sort(key=lambda bi: blockers[bi].cid)

    has_any_fs = any(
        "first_strike" in c.keywords or "double_strike" in c.keywords
        for c in (*attackers, *blockers)
    )

    def _finish_outcome(
        cur_hp: int, a_dmg: list[int], a_dt: list[bool], b_dmg: list[int], b_dt: list[bool]
    ) -> tuple[int, int, int, float, float]:
        ak = sum(1 for i, a in enumerate(attackers) if _is_creature_dead(a, a_dmg[i], a_dt[i]))
        dl = sum(1 for i, b in enumerate(blockers) if _is_creature_dead(b, b_dmg[i], b_dt[i]))
        av = sum(
            a.material_value
            for i, a in enumerate(attackers)
            if _is_creature_dead(a, a_dmg[i], a_dt[i])
        )
        dv = sum(
            b.material_value
            for i, b in enumerate(blockers)
            if _is_creature_dead(b, b_dmg[i], b_dt[i])
        )
        return cur_hp, dl, ak, dv, av

    def _run_step_branches(
        is_fs: bool,
        cur_hp: int,
        a_dmg: list[int],
        a_dt: list[bool],
        b_dmg: list[int],
        b_dt: list[bool],
    ) -> tuple[list[tuple[int, list[int], list[bool], list[int], list[bool]]], bool]:
        """执行单个伤害步骤（先攻或普通），对多重阻挡生成全部攻击方合法伤害分配分支。"""
        base_def_dmg = 0
        base_def_gain = 0
        next_a_dmg = list(a_dmg)
        next_a_dt = list(a_dt)
        next_b_dmg = list(b_dmg)
        next_b_dt = list(b_dt)

        multi_choices: list[tuple[int, list[int], list[tuple[tuple[int, ...], int]]]] = []
        step_exact = True

        for a_idx, atk in enumerate(attackers):
            if _is_creature_dead(atk, a_dmg[a_idx], a_dt[a_idx]):
                continue
            b_indices = grouped[a_idx]
            atk_strikes = (
                is_fs and ("first_strike" in atk.keywords or "double_strike" in atk.keywords)
            ) or (
                not is_fs
                and ("first_strike" not in atk.keywords or "double_strike" in atk.keywords)
            )

            if not b_indices:
                if atk_strikes and atk.power > 0 and atk.attacks_player:
                    base_def_dmg += atk.power
                continue

            alive_blks = [
                bi for bi in b_indices if not _is_creature_dead(blockers[bi], b_dmg[bi], b_dt[bi])
            ]

            # 阻挡者反击伤害与攻击方分配无关，先计入基础量
            for bi in alive_blks:
                b = blockers[bi]
                b_strikes = (
                    is_fs and ("first_strike" in b.keywords or "double_strike" in b.keywords)
                ) or (
                    not is_fs
                    and ("first_strike" not in b.keywords or "double_strike" in b.keywords)
                )
                if b_strikes and b.power > 0:
                    next_a_dmg[a_idx] += b.power
                    if "deathtouch" in b.keywords:
                        next_a_dt[a_idx] = True
                    if "lifelink" in b.keywords:
                        base_def_gain += b.power

            if not atk_strikes or atk.power <= 0:
                continue

            # CR 702.19d：已被阻挡但所有阻挡者在先攻步骤中已阵亡时，
            # 具有践踏的进攻生物在普通伤害步骤将全部力量穿透打给防御玩家；无践踏则无法造成伤害！
            if not alive_blks:
                if "trample" in atk.keywords and atk.attacks_player:
                    base_def_dmg += atk.power
                continue

            if len(alive_blks) == 1:
                bi = alive_blks[0]
                b = blockers[bi]
                has_dt = "deathtouch" in atk.keywords
                # CR 702.2c & 702.19b：死触仅对本伤害步骤新分配的 1 点伤生效，绝不跨伤害步骤沿用 b_dt！
                rem_t = max(0, b.toughness - b_dmg[bi])
                if rem_t == 0:
                    need = 0
                elif has_dt:
                    need = 1
                else:
                    need = rem_t
                assign_dmg = min(atk.power, need) if "trample" in atk.keywords else atk.power
                next_b_dmg[bi] += assign_dmg
                if assign_dmg > 0 and has_dt:
                    next_b_dt[bi] = True
                rem = atk.power - assign_dmg
                if rem > 0 and "trample" in atk.keywords and atk.attacks_player:
                    base_def_dmg += rem
            else:
                dists, d_ok = _generate_blocker_damage_distributions(
                    atk, alive_blks, blockers, b_dmg, b_dt
                )
                step_exact = step_exact and d_ok
                multi_choices.append((a_idx, alive_blks, dists))

        if not multi_choices:
            nhp = cur_hp - base_def_dmg + base_def_gain
            return [(nhp, next_a_dmg, next_a_dt, next_b_dmg, next_b_dt)], step_exact

        import itertools

        branches: list[tuple[int, list[int], list[bool], list[int], list[bool]]] = []
        for combo in itertools.product(*(mc[2] for mc in multi_choices)):
            if len(branches) >= max_dist_branches:
                step_exact = False
                break
            b_dmg_copy = list(next_b_dmg)
            b_dt_copy = list(next_b_dt)
            extra_player_dmg = 0
            for (a_idx, alive_blks, _), (dmgs, trample_dmg) in zip(multi_choices, combo):
                has_dt = "deathtouch" in attackers[a_idx].keywords
                for bi, d in zip(alive_blks, dmgs):
                    if d > 0:
                        b_dmg_copy[bi] += d
                        if has_dt:
                            b_dt_copy[bi] = True
                if trample_dmg > 0 and attackers[a_idx].attacks_player:
                    extra_player_dmg += trample_dmg
            nhp = cur_hp - (base_def_dmg + extra_player_dmg) + base_def_gain
            branches.append((nhp, list(next_a_dmg), list(next_a_dt), b_dmg_copy, b_dt_copy))

        return branches, step_exact

    init_state = (
        def_hp,
        [max(0, a.marked_damage) for a in attackers],
        [False] * n_atk,
        [max(0, b.marked_damage) for b in blockers],
        [False] * len(blockers),
    )
    exact_all = True
    final_outcomes: list[tuple[int, int, int, float, float]] = []

    if has_any_fs:
        fs_branches, fs_exact = _run_step_branches(True, *init_state)
        exact_all = exact_all and fs_exact
    else:
        fs_branches = [init_state]

    for hp1, ad1, adt1, bd1, bdt1 in fs_branches:
        if has_any_fs and hp1 <= 0:
            # CR 510.4 & 704.5a：先攻步后防御方生命<=0 直接落败，普通步不再发生！
            final_outcomes.append(_finish_outcome(hp1, ad1, adt1, bd1, bdt1))
            continue
        norm_branches, n_exact = _run_step_branches(False, hp1, ad1, adt1, bd1, bdt1)
        exact_all = exact_all and n_exact
        for hp2, ad2, adt2, bd2, bdt2 in norm_branches:
            final_outcomes.append(_finish_outcome(hp2, ad2, adt2, bd2, bdt2))
            if len(final_outcomes) >= max_dist_branches * 2:
                exact_all = False
                break

    # 攻击方挑选对防御方最坏（能致死优先，其次防御方综合效用最低！）的伤害分配结果
    worst_def_score = 1e18
    best_for_atk = (def_hp, 0, 0, 0.0, 0.0)
    for out in final_outcomes:
        nhp, dl, ak, dvl, avk = out
        score = life_utility(nhp) + avk - dvl
        if score < worst_def_score:
            worst_def_score = score
            best_for_atk = out

    return (
        True,
        best_for_atk[0],
        best_for_atk[1],
        best_for_atk[2],
        best_for_atk[3],
        best_for_atk[4],
        exact_all,
    )


def evaluate_block_assignment(
    attackers: list[Creature],
    blockers: list[Creature],
    assignment: tuple[int, ...],
    def_hp: int,
    legal_blocks: dict[int, frozenset[int]] | None = None,
) -> tuple[bool, int, int, int]:
    """全局两阶段战斗评估（简化四元组返回，兼容全部既有调用）。"""
    ok, new_hp, def_lost, atk_killed, _, _, _ = resolve_global_combat(
        attackers, blockers, assignment, def_hp, legal_blocks=legal_blocks
    )
    return ok, new_hp, def_lost, atk_killed


def evaluate_block_assignment_detailed(
    attackers: list[Creature],
    blockers: list[Creature],
    assignment: tuple[int, ...],
    def_hp: int,
    legal_blocks: dict[int, frozenset[int]] | None = None,
) -> tuple[bool, int, int, int, float, float]:
    """全局两阶段战斗评估（含双方阵亡生物身材加权价值）。"""
    ok, new_hp, def_lost, atk_killed, dvl, avk, _ = resolve_global_combat(
        attackers, blockers, assignment, def_hp, legal_blocks=legal_blocks
    )
    return ok, new_hp, def_lost, atk_killed, dvl, avk
