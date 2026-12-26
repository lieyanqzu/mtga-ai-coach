"""指示物实时账本、永久物喊种追踪、实时对手诡计雷达与同回合增量快照单元测试。"""

from __future__ import annotations

import unittest

from mtga_coach.card_db import CardDatabase
from mtga_coach.config import discover_mtga_paths
from mtga_coach.formatter import SnapshotDeltaTracker, StateFormatter
from mtga_coach.seventeen_lands import can_pay_mana_cost
from mtga_coach.state_store import MatchStateStore, PendingDecision


class TestLiveRadarCountersAndDelta(unittest.TestCase):
    """验证精确法术力支付判定、瞬时指示物账本、洞窟喊种追踪与同回合 Delta 压缩。"""

    def setUp(self) -> None:
        paths = discover_mtga_paths()
        if not paths.official_card_db:
            self.skipTest("未检测到本机官方卡牌库")
        self.db = CardDatabase(paths.official_card_db, paths.extras_card_db, paths.client_loc_db)

    def tearDown(self) -> None:
        if hasattr(self, "db"):
            self.db.close()

    def test_exact_mana_payment_matcher(self) -> None:
        # 1 平原 + 1 海岛 能付 {1}{W}，但不能付 {W}{W}，也不能付 {2}{W}
        opts = [{"W"}, {"U"}]
        self.assertTrue(can_pay_mana_cost("{1}{W}", opts))
        self.assertTrue(can_pay_mana_cost("{U}{W}", opts))
        self.assertTrue(can_pay_mana_cost("{U/B}{W}", opts))
        self.assertFalse(can_pay_mana_cost("{W}{W}", opts))
        self.assertFalse(can_pay_mana_cost("{2}{W}", opts))
        # {X}{R} 至少需要 2 费（含 1 红）才算实质威胁
        self.assertFalse(can_pay_mana_cost("{X}{R}", [{"R"}]))
        self.assertTrue(can_pay_mana_cost("{X}{R}", [{"R"}, {"U"}]))

    def test_transient_counters_and_cavern_choice_ledger(self) -> None:
        store = MatchStateStore(self.db)
        store.ingest_event(
            {
                "greToClientEvent": {
                    "greToClientMessages": [
                        {
                            "type": "GREMessageType_GameStateMessage",
                            "systemSeatIds": [1],
                            "gameStateMessage": {
                                "type": "GameStateType_Full",
                                "gameStateId": 10,
                                "players": [
                                    {"systemSeatNumber": 1, "lifeTotal": 20},
                                    {"systemSeatNumber": 2, "lifeTotal": 20},
                                ],
                                "turnInfo": {
                                    "turnNumber": 4,
                                    "activePlayer": 1,
                                    "phase": "Phase_Main1",
                                },
                                "zones": [
                                    {
                                        "zoneId": 28,
                                        "type": "ZoneType_Battlefield",
                                        "objectInstanceIds": [240, 419],
                                    },
                                ],
                                "gameObjects": [
                                    {
                                        "instanceId": 240,
                                        "grpId": 106660,  # Suurok-Class Science Vessel
                                        "type": "GameObjectType_Card",
                                        "ownerSeatId": 1,
                                        "controllerSeatId": 1,
                                        "cardTypes": ["CardType_Artifact"],
                                    },
                                    {
                                        "instanceId": 419,
                                        "grpId": 87435,  # Cavern of Souls
                                        "type": "GameObjectType_Card",
                                        "ownerSeatId": 1,
                                        "controllerSeatId": 1,
                                        "cardTypes": ["CardType_Land"],
                                    },
                                ],
                                "annotations": [
                                    {
                                        "id": 1,
                                        "affectedIds": [240],
                                        "type": ["AnnotationType_CounterAdded"],
                                        "details": [
                                            {"key": "counter_type", "valueInt32": [19]},  # Charge
                                            {"key": "transaction_amount", "valueInt32": [5]},
                                        ],
                                    },
                                    {
                                        "id": 2,
                                        "affectorId": 419,
                                        "affectedIds": [1],
                                        "type": ["AnnotationType_ChoiceResult"],
                                        "details": [
                                            {"key": "Choice_Value", "valueInt32": [39]},  # Human
                                            {"key": "Choice_Domain", "valueInt32": [5]},
                                        ],
                                    },
                                ],
                            },
                        }
                    ]
                }
            }
        )
        m = store.current_match
        self.assertEqual(m.get_object_counters(240), {19: 5})
        self.assertEqual(m.get_object_choice(419), "Human")

        formatter = StateFormatter(self.db)
        snap = formatter.format_snapshot(m, verbosity="compact")
        self.assertIn("指示物:Charge×5", snap)
        self.assertIn("[喊:Human]", snap)

        # 验证 CounterRemoved 精确扣减 + 同回合 Delta 快照压缩
        tracker = SnapshotDeltaTracker(max_consecutive_deltas=3)
        tracker.record_full_snapshot(m, formatter)

        store.ingest_event(
            {
                "greToClientEvent": {
                    "greToClientMessages": [
                        {
                            "type": "GREMessageType_GameStateMessage",
                            "systemSeatIds": [1],
                            "gameStateMessage": {
                                "type": "GameStateType_Diff",
                                "gameStateId": 11,
                                "players": [{"systemSeatNumber": 2, "lifeTotal": 17}],
                                "annotations": [
                                    {
                                        "id": 3,
                                        "affectedIds": [240],
                                        "type": ["AnnotationType_CounterRemoved"],
                                        "details": [
                                            {"key": "counter_type", "valueInt32": [19]},
                                            {"key": "transaction_amount", "valueInt32": [2]},
                                        ],
                                    }
                                ],
                            },
                        }
                    ]
                }
            }
        )
        self.assertEqual(m.get_object_counters(240), {19: 3})
        m.pending_decision = PendingDecision(
            seq=2,
            msg_id=2,
            game_state_id=11,
            msg_type="GREMessageType_DeclareAttackersReq",
            system_seat_ids=[1],
            raw_message={"declareAttackersReq": {"attackers": []}},
            turn_number=4,
            phase="Phase_Combat",
            step="Step_DeclareAttack",
        )
        delta = tracker.try_build_delta(m, formatter)
        self.assertIsNotNone(delta)
        assert delta is not None
        self.assertIn("MTGA 增量快照 (Delta", delta)
        self.assertIn("对手 20→**17**", delta)
        self.assertIn("指示物:Charge×3", delta)

    def test_stack_addition_never_swallowed_and_balanced_filter_level(self) -> None:
        from mtga_coach.decision_filter import DecisionClassifier
        from mtga_coach.state_store import MatchState

        clf = DecisionClassifier(self.db)
        m = MatchState(
            match_index=1,
            match_id="stack-test",
            room_state="Playing",
            local_seat_id=1,
            players={1: {"lifeTotal": 20}, 2: {"lifeTotal": 20}},
            turn_info={"turnNumber": 4, "activePlayer": 2, "phase": "Phase_Main1"},
            zones={
                27: {"zoneId": 27, "type": "ZoneType_Stack", "objectInstanceIds": [501]},
                31: {
                    "zoneId": 31,
                    "type": "ZoneType_Hand",
                    "ownerSeatId": 1,
                    "objectInstanceIds": [101],
                },
                28: {"zoneId": 28, "type": "ZoneType_Battlefield", "objectInstanceIds": []},
            },
            game_objects={
                101: {"instanceId": 101, "grpId": 98389, "ownerSeatId": 1, "controllerSeatId": 1},
                501: {"instanceId": 501, "grpId": 95693, "ownerSeatId": 2, "controllerSeatId": 2},
            },
        )
        act_msg = {
            "actionsAvailableReq": {
                "actions": [
                    {"actionType": "ActionType_Cast", "instanceId": 101, "grpId": 98389},
                    {"actionType": "ActionType_Pass"},
                ]
            }
        }
        d1 = PendingDecision(
            1, 1, 10, "GREMessageType_ActionsAvailableReq", [1], act_msg, 4, "Phase_Main1", ""
        )
        self.assertTrue(clf.classify(m, d1).keep)

        # 对手往堆叠上追加第二个咒语 #502，合法操作列表完全没变 -> 绝不能被判定为重复动作吞掉！
        m.zones[27]["objectInstanceIds"] = [501, 502]
        m.game_objects[502] = {
            "instanceId": 502,
            "grpId": 98398,
            "ownerSeatId": 2,
            "controllerSeatId": 2,
        }
        d2 = PendingDecision(
            2, 2, 11, "GREMessageType_ActionsAvailableReq", [1], act_msg, 4, "Phase_Main1", ""
        )
        self.assertTrue(clf.classify(m, d2).keep)

        # 两种模式都保留首次支付生命的决策。
        self.db._prompts[9991] = "Pay 2 life?"
        d_shock = PendingDecision(
            3,
            3,
            12,
            "GREMessageType_OptionalActionMessage",
            [1],
            {"prompt": {"promptId": 9991}},
            4,
            "Phase_Main1",
            "",
        )
        self.assertTrue(clf.classify(m, d_shock, filter_level="aggressive").keep)
        self.assertFalse(clf.classify(m, d_shock, filter_level="aggressive").keep)
        self.assertTrue(clf.classify(m, d_shock, filter_level="balanced").keep)

    def test_consecutive_drafts_wakeup_and_stale_push_guard(self) -> None:
        from mtga_coach import mcp_server as srv
        from mtga_coach.decision_filter import DecisionClassifier, PrethinkDetector
        from mtga_coach.state_store import MatchState

        rt = srv.CoachRuntime.__new__(srv.CoachRuntime)
        rt._lock = srv.threading.RLock()
        rt.replay_mode = False
        rt.tailer = None
        rt.card_db = self.db
        rt.store = MatchStateStore(self.db)
        rt.draft_store = srv.DraftStateStore(self.db, persist_path=None)
        rt.playbook_store = srv.PlaybookStore(path=srv.Path("nonexistent_test_pb2.json"))
        rt.seventeen_lands = srv.SeventeenLandsClient(self.db)
        rt.formatter = StateFormatter(
            self.db, playbook_store=rt.playbook_store, seventeen_lands=rt.seventeen_lands
        )
        rt.draft_formatter = srv.DraftFormatter(self.db, rt.seventeen_lands)
        rt.classifier = DecisionClassifier(self.db)
        rt.prethink = PrethinkDetector()
        rt.delta_tracker = SnapshotDeltaTracker()
        rt.overlay = srv.OverlayClient(port=19999)
        rt.overlay._last_fail_ts = 1e18
        rt.filtered_noise_count = 0
        rt.last_sent_deck_fingerprint = None
        rt.last_reported_completed_match_id = ""
        rt.session_completed_matches = 0
        rt.loaded_primer_expansions = set()
        rt.loaded_draft_oracle_grps = set()
        # 模拟第一场轮抓已经交付到了第 42 抓
        rt.last_delivered_draft_pick = ("draft-001", 42)
        rt.last_reported_draft_completion = ("draft-001", 1)
        rt.last_delivered_decision = ("", 0)
        rt._overlay_thinking_active = False

        # 开启第二场全新轮抓 (draft-002)，pick_seq 重置为 1 -> 必须正常唤醒！
        rt.draft_store.ingest_event(
            {
                "draftId": "draft-002",
                "EventName": "PremierDraft_TRK_20261110",
                "SelfPack": 1,
                "SelfPick": 1,
                "PackCards": "106578,106579",
            }
        )
        self.assertTrue(rt._is_new_draft_pick())

        # 验证 Stale Push 防护：玩家已推进到 Decision#38，而 AI 推的是针对 Decision#35 的建议
        rt.draft_store.reset()
        m = MatchState(
            match_index=1,
            match_id="m-stale",
            room_state="Playing",
            local_seat_id=1,
            players={1: {"lifeTotal": 18}, 2: {"lifeTotal": 15}},
            turn_info={"turnNumber": 5, "activePlayer": 1, "phase": "Phase_Main1"},
            gre_message_count=20,
            decision_seq=38,
            pending_decision=PendingDecision(
                38,
                38,
                120,
                "GREMessageType_DeclareAttackersReq",
                [1],
                {"declareAttackersReq": {"attackers": []}},
                5,
                "Phase_Combat",
                "Step_DeclareAttack",
            ),
        )
        rt.store.current_match = m
        orig_runtime = srv._runtime
        srv._runtime = rt
        try:
            res = srv.push_and_wait(
                action="过期旧建议",
                after_decision_seq=35,
                timeout_sec=1,
            )
            self.assertIn("[STALE_DECISION]", res)
            self.assertIn("Decision#38", res)
        finally:
            srv._runtime = orig_runtime

    def test_delta_tracks_graveyard_and_live_combat_solver(self) -> None:
        from mtga_coach.live_combat import analyze_declare_attackers, analyze_declare_blockers
        from mtga_coach.state_store import MatchState

        # 验证实战 Combat Solver：我方 5/5 + 1/1 面对对手未横置 3/3 -> 绝不白送 1/1，只派 5/5！
        m = MatchState(
            match_index=1,
            match_id="cmb-live",
            room_state="Playing",
            local_seat_id=1,
            players={1: {"lifeTotal": 15}, 2: {"lifeTotal": 14}},
            turn_info={
                "turnNumber": 6,
                "activePlayer": 1,
                "phase": "Phase_Combat",
                "step": "Step_DeclareAttack",
            },
            zones={
                28: {
                    "zoneId": 28,
                    "type": "ZoneType_Battlefield",
                    "objectInstanceIds": [101, 102, 201],
                },
                33: {
                    "zoneId": 33,
                    "type": "ZoneType_Graveyard",
                    "ownerSeatId": 1,
                    "objectInstanceIds": [],
                },
                31: {
                    "zoneId": 31,
                    "type": "ZoneType_Hand",
                    "ownerSeatId": 1,
                    "objectInstanceIds": [],
                },
            },
            game_objects={
                101: {
                    "instanceId": 101,
                    "grpId": 98534,
                    "controllerSeatId": 1,
                    "ownerSeatId": 1,
                    "cardTypes": ["CardType_Creature"],
                    "power": {"value": 5},
                    "toughness": {"value": 5},
                },
                102: {
                    "instanceId": 102,
                    "grpId": 96077,
                    "controllerSeatId": 1,
                    "ownerSeatId": 1,
                    "cardTypes": ["CardType_Creature"],
                    "power": {"value": 1},
                    "toughness": {"value": 1},
                },
                201: {
                    "instanceId": 201,
                    "grpId": 106658,
                    "controllerSeatId": 2,
                    "ownerSeatId": 2,
                    "cardTypes": ["CardType_Creature"],
                    "power": {"value": 3},
                    "toughness": {"value": 3},
                },
            },
        )
        atk_md = analyze_declare_attackers(m, self.db, qualified_attacker_iids=[101, 102])
        # Deceit / Town Greeter 带有非战斗规则文本，白名单可信度诚实标为 CONDITIONAL
        self.assertIn("[CONDITIONAL]", atk_md)
        # 稳健价值线应只派 #101，绝不连带白送 #102！
        best_line = next(line for line in atk_md.splitlines() if "稳健价值线" in line)
        self.assertIn("#101", best_line)
        self.assertNotIn("#102", best_line)

        # 验证 Delta 精确追踪我方坟场新增卡牌名称（如终礼使者进坟）
        formatter = StateFormatter(self.db)
        tracker = SnapshotDeltaTracker(max_consecutive_deltas=3)
        tracker.record_full_snapshot(m, formatter)
        m.zones[33]["objectInstanceIds"] = [301]
        m.game_objects[301] = {
            "instanceId": 301,
            "grpId": 87238,
            "ownerSeatId": 1,
            "controllerSeatId": 1,
            "cardTypes": ["CardType_Creature"],
        }
        delta = tracker.try_build_delta(m, formatter)
        self.assertIsNotNone(delta)
        assert delta is not None
        self.assertIn("我方坟场新增", delta)
        self.assertIn("Bringer of the Last Gift", delta)

        # 验证残血宣阻精算不让地面挡飞行
        m.game_objects[201]["attackState"] = "AttackState_Declared"
        blk_md = analyze_declare_blockers(m, self.db)
        self.assertIn("确定性宣阻精算", blk_md)


if __name__ == "__main__":
    unittest.main()
