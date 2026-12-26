"""离线回放验证脚本：用本机真实 MTGA 日志端到端检验状态机、牌库守恒与紧凑快照质量。"""

from __future__ import annotations

import time
from collections import Counter

from mtga_coach.card_db import CardDatabase
from mtga_coach.config import discover_mtga_paths
from mtga_coach.formatter import StateFormatter
from mtga_coach.log_parser import iter_log_events
from mtga_coach.state_store import MatchStateStore


def main() -> None:
    """执行端到端离线回放并输出检验报告。"""
    t0 = time.perf_counter()
    paths = discover_mtga_paths()
    print("=== 1. 自动路径发现 ===")
    print(f"  安装目录  : {paths.install_dir}")
    print(f"  官方卡牌库: {paths.official_card_db}")
    print(f"  汉化扩展库: {paths.extras_card_db}")
    print(f"  活跃日志  : {paths.active_log_path}")

    if not paths.active_log_path:
        print("未发现可用日志文件，退出。")
        return

    card_db = CardDatabase(paths.official_card_db, paths.extras_card_db, paths.client_loc_db)
    print(f"  中文表探测: {card_db._zh_loc_table}")
    store = MatchStateStore(card_db)
    formatter = StateFormatter(card_db)

    decision_types = Counter()
    deck_drift_samples: list[tuple[int, int, int, int]] = []
    captured_snapshots: dict[str, tuple[str, float]] = {}

    last_decision_seq = 0
    for ev in iter_log_events(paths.active_log_path):
        store.ingest_event(ev.payload)
        m = store.current_match
        if m.pending_decision and m.pending_decision.seq != last_decision_seq:
            last_decision_seq = m.pending_decision.seq
            dtype = m.pending_decision.msg_type
            decision_types[dtype] += 1

            # 检验牌库守恒不变量
            rem, lib_cnt = m.get_remaining_deck()
            calc_cnt = sum(rem.values())
            if m.initial_deck and calc_cnt != lib_cnt:
                deck_drift_samples.append((m.match_index, m.decision_seq, calc_cnt, lib_cnt))

            # 抓取典型决策点快照作为样本
            if dtype == "GREMessageType_MulliganReq" and "mulligan" not in captured_snapshots:
                ts = time.perf_counter()
                snap = formatter.format_snapshot(m, verbosity="compact")
                captured_snapshots["mulligan"] = (snap, (time.perf_counter() - ts) * 1000)
            elif (
                dtype == "GREMessageType_ActionsAvailableReq"
                and m.turn_info.get("turnNumber", 0) >= 4
                and "midgame_action" not in captured_snapshots
            ):
                ts = time.perf_counter()
                snap = formatter.format_snapshot(m, verbosity="compact")
                captured_snapshots["midgame_action"] = (snap, (time.perf_counter() - ts) * 1000)
            elif (
                dtype in ("GREMessageType_DeclareBlockersReq", "GREMessageType_DeclareAttackersReq")
                and "combat" not in captured_snapshots
            ):
                ts = time.perf_counter()
                snap = formatter.format_snapshot(m, verbosity="compact")
                captured_snapshots["combat"] = (snap, (time.perf_counter() - ts) * 1000)

    elapsed = (time.perf_counter() - t0) * 1000
    print(f"\n=== 2. 全量回放统计 (耗时 {elapsed:.1f} ms) ===")
    print(f"  总事件数: {store.total_events_processed}")
    for ms in store.list_matches():
        print(
            f"  对局 #{ms.match_index} | 赛制:{ms.event_id} | 玩家:{ms.players} | "
            f"状态:{ms.status} | 决策点:{ms.decision_count} | 终局回合:{ms.final_turn}"
        )
    print(f"  决策类型分布: {dict(decision_types)}")
    print(
        f"  牌库守恒检查: 偏差采样点 {len(deck_drift_samples)} 个"
        + (f" (前5个: {deck_drift_samples[:5]})" if deck_drift_samples else " (100% 精确守恒!)")
    )

    print("\n=== 3. 典型决策点快照样本 ===")
    for label, (snap, ms_cost) in captured_snapshots.items():
        print(f"\n--- 样本 [{label}] | 字符数: {len(snap)} | 生成耗时: {ms_cost:.2f} ms ---")
        print(snap)

    print("\n=== 4. 终局牌库与对手曝光牌表 ===")
    print(formatter.format_deck_odds(store.current_match, draws=2))

    card_db.close()


if __name__ == "__main__":
    main()
