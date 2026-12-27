"""BO3 公开情报、换备核验与整场复盘。"""

from __future__ import annotations

import re
from collections import Counter

from mtga_coach.card_db import CardDatabase
from mtga_coach.playbook import BoardPlan, Matchup, PlaybookStore, _format_key
from mtga_coach.state_store import MatchState, Swap


def cards_text(cards: Counter[int], db: CardDatabase, ids: bool = False) -> str:
    """按印次列出完整牌名，仅向模型提供编号。"""
    parts = []
    for gid, count in cards.most_common():
        card = db.get_card(gid)
        name = (card.name_zh or card.name_en) if card else "未识别牌"
        parts.append(f"{name}×{count}" + (f" [{gid}]" if ids else ""))
    return "、".join(parts) or "无"


def _resolve(items: dict[str, int], pool: Counter[int], db: CardDatabase) -> Counter[int]:
    """优先匹配编号，完整牌名相同时按可用印次分配。"""
    used = Counter()
    for key, n in sorted(items.items(), key=lambda x: not str(x[0]).isdigit()):
        if type(n) is not int or n <= 0 or not str(key).strip():
            raise ValueError("请提供完整牌名或编号及正整数张数")
        name = str(key).strip().casefold()
        for gid, count in pool.items():
            card = db.get_card(gid)
            if name != str(gid) and (
                not card
                or name not in (card.name_en.casefold(), str(card.name_zh or "").casefold())
            ):
                continue
            take = min(count - used[gid], n)
            if take:
                used[gid] += take
                n -= take
            if n == 0:
                break
        if n:
            raise ValueError(f"{key} 库存不足或牌名不匹配，还缺 {n} 张")
    return used


def _mana(deck: Counter[int], db: CardDatabase) -> tuple[int, Counter[str], int]:
    """统计地牌与牌面明确的基本地类别及产色符号，复杂产费仅提示复核。"""
    lands = unknown = 0
    sources = Counter()
    for gid, n in deck.items():
        card = db.get_card(gid)
        if not card:
            unknown += n
        elif card.is_land:
            lands += n
            text = card.oracle_text_en
            for kind, symbol in zip(("Plains", "Island", "Swamp", "Mountain", "Forest"), "WUBRG"):
                if kind in card.subtypes or re.search(
                    r"\badd\b[^.\n]*\{" + symbol + r"\}", text, re.I
                ):
                    sources[symbol] += n
    return lands, sources, unknown


def validate(m: MatchState, plan: BoardPlan, db: CardDatabase) -> tuple[Counter[int], str, str]:
    """校验当前主备牌库存和赛事张数，返回目标主牌、建议及色源提示。"""
    if not m.initial_deck:
        raise ValueError("本局实际牌表未知，无法核验")
    add = _resolve(plan.sideboard_in, m.sideboard, db)
    cut = _resolve(plan.sideboard_out, m.initial_deck, db)
    if add & cut:
        raise ValueError("同一印次不能同时换入和换出")
    main = m.initial_deck - cut + add
    side = m.sideboard - add + cut
    limits = m.game_info.get("deckConstraintInfo") or {}
    limited = "Limited" in m.game_info.get("superFormat", "") or any(
        t in m.event_id.lower() for t in ("draft", "sealed")
    )
    low = limits.get("minDeckSize", 40 if limited else 60)
    high = limits.get("maxDeckSize", 250)
    cap = limits.get("maxSideboardSize", (main + side).total() if limited else 15)
    if not low <= main.total() <= high or side.total() > cap:
        raise ValueError(
            f"主牌 {main.total()}、备牌 {side.total()} 超限，要求主牌 {low}～{high}、备牌最多 {cap}"
        )
    before, a, u = _mana(m.initial_deck, db)
    after, b, v = _mana(main, db)
    changes = [f"{c} {a[c]}→{b[c]}" for c in "WUBRG" if a[c] != b[c]]
    detail = f"主牌 {main.total()} · 备牌 {side.total()} · 已知地 {before}→{after}"
    if changes:
        detail += " · 已知色源 " + "、".join(changes)
    if u or v:
        detail += " · 存在未知牌"
    if before != after or add or cut:
        detail += "，请复核调色与特殊产费"
    return main, f"换入 {cards_text(add, db)}\n换出 {cards_text(cut, db)}", detail


def swap_text(swap: Swap, db: CardDatabase) -> str:
    """区分实际提交、方案差异和缺失证据。"""
    if not swap.verified:
        return "换备未核实，当前牌表与抽牌概率未知"
    status = {True: "与建议一致", False: "与建议不同，已按实际提交更新", None: "未记录建议"}[
        swap.matched
    ]
    return f"换备已确认，{status}。换入 {cards_text(swap.added, db)}，换出 {cards_text(swap.removed, db)}"


def intel(m: MatchState, db: CardDatabase) -> str:
    """跨局按单局同时公开的最高数量统计，推测与事实分栏。"""
    known = Counter()
    lines = []
    # 跨局可能看到同名牌的不同印次，按规范英文名合并后再取各局最大值。
    canonical: dict[str, int] = {}
    for number, g in sorted({m.game_number: m.record(), **m.games}.items()):
        revealed = Counter()
        for gid, count in g.revealed.items():
            card = db.get_card(gid)
            key = card.name_en if card and card.name_en else str(gid)
            revealed[canonical.setdefault(key, gid)] += count
        new = Counter({k: v for k, v in revealed.items() if k not in known})
        if number > 1 and new:
            lines.append(f"G{number} 首次见到（不代表必为备牌） {cards_text(new, db)}")
        known |= revealed
    roles: dict[str, list[str]] = {}
    patterns = {
        "反击": r"counter target .{0,30}spell",
        "清场": r"(?:destroy|exile|return) (?:all|each)|damage to each creature|creatures? [^.]*get[s]? -\d+/-",
        "坟场针对": r"exile (?:all |target |up to )[^.]*?(?:from|in) [^.]*graveyard|would be put into [^.]*graveyard[^.]*exile",
        "限制效果": r"can't (?:cast|activate|enter|search)",
    }
    for gid in known:
        if card := db.get_card(gid):
            for role, pattern in patterns.items():
                if re.search(pattern, card.oracle_text_en, re.I):
                    roles.setdefault(role, []).append(card.name_zh or card.name_en)
    lines.insert(0, "对手已公开（各局取最大值） " + cards_text(known, db))
    if roles:
        lines.append("牌文可能涉及 " + "；".join(k + " " + "、".join(v) for k, v in roles.items()))
    seen_names = {
        name.casefold()
        for gid in known
        if (card := db.get_card(gid))
        for name in (card.name_en, card.name_zh)
        if name
    }
    predictions = [name for name in m.predictions if name.casefold() not in seen_names]
    lines.append(f"推测体系 {m.matchup or '未判断'} · 未证实 {'、'.join(predictions) or '无'}")
    return "\n".join(lines)


def report(m: MatchState, db: CardDatabase) -> str:
    """按局列出先后手、调度、实际换备、公开情报与末段战报。"""
    lines = [f"## {m.series_label} {m.match_result_text}", intel(m, db)]
    for n, g in sorted({m.game_number: m.record(), **m.games}.items()):
        order = ("先手" if g.started == m.local_seat_id else "后手") if g.started else "先后手未知"
        lines.append(
            f"### G{n} {m.results.get(n, '未结算')} · {order} · 调度 {g.mulligans} 次 · T{g.turn} · 主备 {g.main.total()}/{g.side.total()}"
            if g.main
            else f"### G{n} {m.results.get(n, '未结算')} · {order} · T{g.turn} · 牌表未知"
        )
        if n in m.swaps:
            lines.append(swap_text(m.swaps[n], db))
        lines.append("本局公开 " + cards_text(g.revealed, db))
        lines.extend(f"- T{h.turn} {h.summary}" for h in g.history[-5:])
    return "\n".join(lines)


def matchup_text(
    entry: Matchup, m: MatchState | None = None, db: CardDatabase | None = None
) -> str:
    """将以注册牌表为基准的先后手方案换算为本轮所需操作。"""
    lines = [
        f"{entry.matchup} {entry.format} BO{entry.best_of}（{entry.games_played} 局 {entry.games_won} 胜）{entry.notes}"
    ]

    def describe(plan: BoardPlan) -> str:
        """展示存档中的原始牌张数量。"""
        return f"换入 {plan.sideboard_in} 换出 {plan.sideboard_out}"

    def relative(base: BoardPlan, adjustment: BoardPlan | None = None) -> str:
        """以注册牌表重建基础和条件目标，避免重复换入已在主牌中的牌。"""
        if not m or not db or not m.registered_deck or not m.initial_deck:
            return describe(adjustment or base)
        try:
            target = m.registered_deck
            inventory = m.registered_deck + m.registered_sideboard
            for step in (base, adjustment):
                if step is None:
                    continue
                out = _resolve(step.sideboard_out, target, db)
                add = _resolve(step.sideboard_in, inventory - target, db)
                target = target - out + add
            if inventory != m.initial_deck + m.sideboard:
                raise ValueError("库存变化")
            diff = BoardPlan(
                sideboard_in={str(k): v for k, v in (target - m.initial_deck).items()},
                sideboard_out={str(k): v for k, v in (m.initial_deck - target).items()},
            )
            _, text, _ = validate(m, diff, db)
            return text
        except ValueError as exc:
            return f"原方案不适用（{exc}）"

    for order, plan in (("先手", entry.on_play), ("后手", entry.on_draw)):
        if plan is None:
            continue
        if plan.condition:
            order += f"（仅当{plan.condition}）"
        lines.append(f"{order} {relative(plan)}")
        if m and db:
            for adjustment in entry.adjustments:
                lines.append(
                    f"若满足「{adjustment.trigger}」，改用以下完整进出（不叠加） {relative(plan, adjustment)}"
                )
    if not m or not (entry.on_play or entry.on_draw):
        for a in entry.adjustments:
            lines.append(f"条件调整（相对基础方案，仅在满足时考虑） {a.trigger} → {describe(a)}")
    return "\n".join(lines)


def brief(m: MatchState, db: CardDatabase, store: PlaybookStore) -> str:
    """生成独立换备决策上下文，不混入上一局的盘面动作。"""
    lines = [f"## {m.series_label} · {m.event_id}"]
    if m.sideboard_request is not None:
        if m.pending_decision and m.pending_decision.msg_type == "GREMessageType_SubmitDeckReq":
            lines.append(
                f"局间换备 Token: M{m.token_index}-D{m.pending_decision.seq}，用 validate_sideboard_plan 校验并发布"
            )
        else:
            lines.append("已提交，等待确认")
        lines.append(
            {"负": "上一局失利，我方可选择先后手", "胜": "上一局获胜，对方选择先后手"}.get(
                m.results.get(m.game_number), "先后手未定"
            )
        )
    if m.game_number < max(m.swaps, default=1):
        lines.append("已确认换备阶段结束，等待下一局开始")
    lines.append(intel(m, db))
    for n, swap in m.swaps.items():
        lines.append(f"G{n} " + swap_text(swap, db))
    lines.extend(
        [
            f"主牌 {m.initial_deck.total()} · {cards_text(m.initial_deck, db, True)}",
            f"备牌 {m.sideboard.total()} · {cards_text(m.sideboard, db, True)}",
        ]
    )
    matched = store.find_matching(
        m.registered_deck or m.initial_deck, db, event_id=m.event_id, commanders=m.commanders
    )
    if matched:
        pb, _ = matched
        lines.append("笔记参考 " + pb.strategy_notes)
        for entry in pb.matchups:
            current_format = _format_key(m.event_id)
            if (
                current_format
                and entry.format
                and _format_key(entry.format)
                and _format_key(entry.format) != current_format
            ):
                continue
            if not m.matchup or entry.matchup == m.matchup:
                lines.append(matchup_text(entry, m, db))
    return "\n".join(lines)
