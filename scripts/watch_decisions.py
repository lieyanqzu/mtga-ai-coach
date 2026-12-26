"""实时对局决策监听器（内置决策去噪 + 预思考 + 开局全套牌 Oracle 落盘 + 官方关键字注解）。"""

from __future__ import annotations

import sys
import time
from pathlib import Path

from mtga_coach.card_db import CardDatabase
from mtga_coach.config import discover_mtga_paths
from mtga_coach.decision_filter import DecisionClassifier, PrethinkDetector
from mtga_coach.formatter import StateFormatter
from mtga_coach.log_parser import IncrementalLogTailer
from mtga_coach.state_store import MatchStateStore


def main() -> None:
    """持续监听 MTGA 实时日志，发射去噪后的关键 DECISION、DECK_READY 与 PRETHINK 事件。"""
    sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)
    paths = discover_mtga_paths()
    if not paths.active_log_path:
        print("ERROR|未找到 MTGA 日志文件", flush=True)
        sys.exit(1)

    snapshot_file = Path(__file__).resolve().parents[1] / ".live_snapshot.md"
    deck_file = Path(__file__).resolve().parents[1] / ".live_deck.md"
    card_db = CardDatabase(paths.official_card_db, paths.extras_card_db, paths.client_loc_db)
    store = MatchStateStore(card_db)
    formatter = StateFormatter(card_db)
    classifier = DecisionClassifier(card_db)
    prethink = PrethinkDetector()
    tailer = IncrementalLogTailer(paths.active_log_path)

    _, init_events = tailer.poll()
    for ev in init_events:
        store.ingest_event(ev.payload)

    last_match_id = store.current_match.session_key
    last_room_state = store.current_match.room_state
    last_decision_seq = store.current_match.decision_seq
    noise_skipped = 0

    print(
        f"READY|log={paths.active_log_path.name}|match={store.current_match.match_index}"
        f"|state={last_room_state}|decision={last_decision_seq}|glossary={card_db.glossary.size}",
        flush=True,
    )

    def _emit_deck_if_ready() -> None:
        m = store.current_match
        if m.initial_deck and not prethink.deck_brief_shown:
            brief, grps, kws = formatter.format_deck_brief(m, seen_keywords=prethink.seen_keywords)
            prethink.mark_oracles_shown(grps)
            prethink.mark_keywords_shown(kws)
            prethink.deck_brief_shown = True
            deck_file.write_text(brief, encoding="utf-8")
            print(
                f"DECK_READY|match={m.match_index}|cards={sum(m.initial_deck.values())}"
                f"|unique={len(m.initial_deck)}|keywords={len(kws)}",
                flush=True,
            )

    while True:
        try:
            was_reset, events = tailer.poll()
            if was_reset:
                store.reset()
                classifier.reset()
                prethink.reset()
                last_match_id = ""
                last_room_state = "Idle"
                last_decision_seq = 0
                noise_skipped = 0
                print("LOG_RESET|MTGA 日志已重置", flush=True)

            if events:
                for ev in events:
                    store.ingest_event(ev.payload)
                    m = store.current_match

                    if m.session_key and m.session_key != last_match_id:
                        last_match_id = m.session_key
                        last_decision_seq = 0
                        noise_skipped = 0
                        classifier.reset()
                        prethink.reset()
                        print(
                            f"MATCH_START|match={m.match_index}|event={m.event_id}"
                            f"|players={m.player_names}",
                            flush=True,
                        )

                    _emit_deck_if_ready()

                    if m.room_state != last_room_state:
                        last_room_state = m.room_state
                        if m.room_state == "Completed":
                            snap = formatter.format_snapshot(m, verbosity="compact")
                            snapshot_file.write_text(snap, encoding="utf-8")
                            print(
                                f"MATCH_END|match={m.match_index}|turn={m.turn_info.get('turnNumber', 0)}"
                                f"|noise_skipped={noise_skipped}",
                                flush=True,
                            )

                    if (
                        m.pending_decision is not None
                        and m.pending_decision.seq != last_decision_seq
                    ):
                        last_decision_seq = m.pending_decision.seq
                        d = m.pending_decision
                        verdict = classifier.classify(m, d)
                        if not verdict.keep:
                            noise_skipped += 1
                        else:
                            unseen = prethink.get_unseen_nonland_grps(m)
                            explained_kws: list[str] = []
                            snap = (
                                f"_[决策信号: {verdict.priority} | {verdict.reason}]_\n\n"
                                + formatter.format_snapshot(
                                    m,
                                    verbosity="compact",
                                    inline_oracle_grp_ids=unseen,
                                    seen_keywords=prethink.seen_keywords,
                                    out_explained_keywords=explained_kws,
                                )
                            )
                            prethink.mark_oracles_shown(unseen)
                            prethink.mark_keywords_shown(explained_kws)
                            snapshot_file.write_text(snap, encoding="utf-8")
                            print(
                                f"DECISION|match={m.match_index}|seq={d.seq}|turn={d.turn_number}"
                                f"|priority={verdict.priority}|type={d.msg_type}|reason={verdict.reason}",
                                flush=True,
                            )
                    else:
                        pre = prethink.check(m)
                        if pre is not None:
                            unseen = prethink.get_unseen_nonland_grps(m)
                            explained_kws = []
                            brief = formatter.format_prethink_brief(
                                m,
                                reason=pre.reason,
                                inline_oracle_grp_ids=unseen,
                                seen_keywords=prethink.seen_keywords,
                                out_explained_keywords=explained_kws,
                            )
                            prethink.mark_oracles_shown(unseen)
                            prethink.mark_keywords_shown(explained_kws)
                            snapshot_file.write_text(brief, encoding="utf-8")
                            print(
                                f"PRETHINK|match={m.match_index}|seq={pre.seq}|turn={pre.turn_number}"
                                f"|phase={pre.phase}|new_threats={list(pre.new_opp_grp_ids)}|reason={pre.reason}",
                                flush=True,
                            )
        except Exception as exc:
            print(f"ERROR|{type(exc).__name__}: {exc}", flush=True)

        time.sleep(0.2)


if __name__ == "__main__":
    main()
