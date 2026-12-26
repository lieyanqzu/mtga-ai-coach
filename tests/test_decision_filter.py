"""决策去噪分类器与预思考触发引擎的单元测试。"""

from __future__ import annotations

import unittest

from mtga_coach.card_db import CardDatabase, KeywordGlossary
from mtga_coach.config import discover_mtga_paths
from mtga_coach.decision_filter import DecisionClassifier, PrethinkDetector
from mtga_coach.state_store import MatchState, PendingDecision


class _StubCardDb(CardDatabase):
    """用于单元测试的轻量内存卡牌库桩对象。"""

    def __init__(self) -> None:
        self.official_db_path = None
        self.extras_db_path = None
        self.client_loc_db_path = None
        self._conn_en = None
        self._conn_zh = None
        self._zh_loc_table = None
        self.glossary = KeywordGlossary(None)
        self._enums = {}
        self._prompts = {
            100: "Pay 2 life?",
            200: "You may discard a card.",
        }


def _make_decision(
    seq: int,
    msg_type: str,
    raw_message: dict,
    turn: int = 2,
    phase: str = "Phase_Main1",
    step: str = "",
) -> PendingDecision:
    return PendingDecision(
        seq=seq,
        msg_id=seq,
        game_state_id=seq * 10,
        msg_type=msg_type,
        system_seat_ids=[1],
        raw_message=raw_message,
        turn_number=turn,
        phase=phase,
        step=step,
    )


class TestDecisionFilterAndPrethink(unittest.TestCase):
    """验证去噪规则不误杀关键决策且能精准过滤微交互噪音。"""

    def setUp(self) -> None:
        self.db = _StubCardDb()
        self.classifier = DecisionClassifier(self.db)
        self.prethink = PrethinkDetector()
        self.match = MatchState(
            match_index=1,
            match_id="test-match-1",
            room_state="Playing",
            local_seat_id=1,
            players={1: {"lifeTotal": 20}, 2: {"lifeTotal": 20}},
            turn_info={"turnNumber": 2, "activePlayer": 1, "phase": "Phase_Main1"},
        )

    def test_skip_pay_costs_and_shockland_prompt(self) -> None:
        # 常规施放付费 (AllowCancel_Abort) 仍过滤
        d_pay_abort = _make_decision(
            1, "GREMessageType_PayCostsReq", {"allowCancel": "AllowCancel_Abort"}
        )
        self.assertFalse(self.classifier.classify(self.match, d_pay_abort).keep)

        # 可选触发付费 (AllowCancel_Continue，如是否支付 {1} 发动异能) 必须放行！
        d_pay_opt = _make_decision(
            11, "GREMessageType_PayCostsReq", {"allowCancel": "AllowCancel_Continue"}
        )
        self.assertTrue(self.classifier.classify(self.match, d_pay_opt).keep)

        d_shock = _make_decision(
            2, "GREMessageType_OptionalActionMessage", {"prompt": {"promptId": 100}}
        )
        self.assertTrue(self.classifier.classify(self.match, d_shock).keep)
        self.assertFalse(self.classifier.classify(self.match, d_shock).keep)

        # 有策略价值的可选触发必须保留
        d_may = _make_decision(
            3, "GREMessageType_OptionalActionMessage", {"prompt": {"promptId": 200}}
        )
        self.assertTrue(self.classifier.classify(self.match, d_may).keep)

    def test_dedup_combat_and_submitted_targets(self) -> None:
        d_blk1 = _make_decision(
            1,
            "GREMessageType_DeclareBlockersReq",
            {},
            turn=5,
            phase="Phase_Combat",
            step="Step_DeclareBlock",
        )
        d_blk2 = _make_decision(
            2,
            "GREMessageType_DeclareBlockersReq",
            {},
            turn=5,
            phase="Phase_Combat",
            step="Step_DeclareBlock",
        )
        self.assertTrue(self.classifier.classify(self.match, d_blk1).keep)
        self.assertFalse(self.classifier.classify(self.match, d_blk2).keep)

        d_tgt1 = _make_decision(
            3,
            "GREMessageType_SelectTargetsReq",
            {
                "selectTargetsReq": {
                    "sourceId": 380,
                    "targets": [
                        {
                            "targetIdx": 1,
                            "minTargets": 1,
                            "maxTargets": 1,
                            "targets": [
                                {"targetInstanceId": 347, "legalAction": "SelectAction_Select"},
                                {"targetInstanceId": 354, "legalAction": "SelectAction_Select"},
                            ],
                        }
                    ],
                }
            },
            turn=8,
        )
        d_tgt2 = _make_decision(
            4,
            "GREMessageType_SelectTargetsReq",
            {
                "selectTargetsReq": {
                    "sourceId": 380,
                    "targets": [
                        {
                            "targetIdx": 1,
                            "minTargets": 1,
                            "maxTargets": 1,
                            "selectedTargets": 1,
                            "targets": [
                                {"targetInstanceId": 347, "legalAction": "SelectAction_Unselect"},
                            ],
                        }
                    ],
                }
            },
            turn=8,
        )
        self.assertTrue(self.classifier.classify(self.match, d_tgt1).keep)
        self.assertFalse(self.classifier.classify(self.match, d_tgt2).keep)

    def test_skip_pass_only_actions(self) -> None:
        d_pass = _make_decision(
            1,
            "GREMessageType_ActionsAvailableReq",
            {
                "actionsAvailableReq": {
                    "actions": [
                        {"actionType": "ActionType_Pass"},
                        {"actionType": "ActionType_Activate_Mana", "instanceId": 10},
                    ]
                }
            },
        )
        self.assertFalse(self.classifier.classify(self.match, d_pass).keep)

    def test_prethink_triggers_on_opponent_new_threat(self) -> None:
        self.match.turn_info = {
            "turnNumber": 5,
            "activePlayer": 2,
            "phase": "Phase_Combat",
            "step": "Step_DeclareAttack",
        }
        self.match.zones = {
            28: {"zoneId": 28, "type": "ZoneType_Battlefield", "objectInstanceIds": [354, 301]}
        }
        self.match.game_objects = {
            301: {
                "instanceId": 301,
                "grpId": 1001,
                "controllerSeatId": 2,
                "cardTypes": ["CardType_Land"],
                "isTapped": True,
            },
            354: {
                "instanceId": 354,
                "grpId": 87371,
                "controllerSeatId": 2,
                "cardTypes": ["CardType_Artifact"],
            },
        }
        pre = self.prethink.check(self.match)
        self.assertIsNotNone(pre)
        assert pre is not None
        self.assertEqual(pre.new_opp_grp_ids, (87371,))
        # 同一盘面不再重复触发
        self.assertIsNone(self.prethink.check(self.match))

    def test_costs_and_legal_choices_survive_preview_changes(self):
        action = {
            "actionType": "ActionType_Cast",
            "instanceId": 100,
            "autoTapSolution": {"manaId": 1},
            "manaCost": [{"count": 2}],
        }

        def window(n):
            return self.classifier.classify(
                self.match,
                _make_decision(
                    n,
                    "GREMessageType_ActionsAvailableReq",
                    {"actionsAvailableReq": {"actions": [action]}},
                ),
            ).keep

        self.assertTrue(window(1))
        action["autoTapSolution"] = {"manaId": 2}
        self.assertFalse(window(2))
        action["manaCost"] = [{"count": 1}]
        self.assertTrue(window(3))
        action["targets"] = [{"targetInstanceId": 222}]
        self.assertTrue(window(4))
        action = {"actionType": "ActionType_Activate_Mana", "isManaAbilityWithSideEffect": True}
        self.assertTrue(window(5))
        for resource in ("Sacrifice", "Discard", "PayLife", "Mill", "Exile"):
            req = _make_decision(
                6, "GREMessageType_PayCostsReq", {"payCostsReq": {"type": resource}}
            )
            self.assertTrue(self.classifier.classify(self.match, req).keep)

    def test_block_selection_echo_and_changed_choices(self):
        def blocks(n, **targets):
            self.match.game_state_id = n
            req = {"declareBlockersReq": {"blockers": [{"blockerInstanceId": 5, **targets}]}}
            return self.classifier.classify(
                self.match, _make_decision(n, "GREMessageType_DeclareBlockersReq", req)
            ).keep

        self.assertTrue(blocks(1, attackerInstanceIds=[1, 2]))
        self.assertFalse(blocks(2, attackerInstanceIds=[2], selectedAttackerInstanceIds=[1]))
        self.assertTrue(blocks(3, attackerInstanceIds=[2, 3]))

    def test_skip_pure_land_drop_continuation(self) -> None:
        from mtga_coach.card_db import CardInfo

        land_card = CardInfo(
            grp_id=79738,
            name_en="Swamp",
            name_zh="沼泽",
            mana_cost="",
            types=("Land",),
            subtypes=("Swamp",),
            supertypes=("Basic",),
            colors=(),
            power="",
            toughness="",
            is_token=False,
            expansion="FDN",
            abilities_en=(),
            ability_map_en={},
            linked_face_grp_ids=(),
        )
        # 桩方法返回地牌
        self.db.get_card = lambda gid: land_card if gid == 79738 else None  # type: ignore[method-assign]

        # 第一次 Main1：手牌有地 #100 和咒语 #101，战场 1 张地
        self.match.zones = {
            31: {
                "zoneId": 31,
                "type": "ZoneType_Hand",
                "ownerSeatId": 1,
                "objectInstanceIds": [100, 101],
            },
            28: {"zoneId": 28, "type": "ZoneType_Battlefield", "objectInstanceIds": [200]},
            35: {
                "zoneId": 35,
                "type": "ZoneType_Hand",
                "ownerSeatId": 2,
                "objectInstanceIds": [300],
            },
        }
        self.match.game_objects = {
            100: {
                "instanceId": 100,
                "grpId": 79738,
                "controllerSeatId": 1,
                "cardTypes": ["CardType_Land"],
            },
            101: {
                "instanceId": 101,
                "grpId": 98497,
                "controllerSeatId": 1,
                "cardTypes": ["CardType_Creature"],
            },
            200: {
                "instanceId": 200,
                "grpId": 79738,
                "controllerSeatId": 1,
                "cardTypes": ["CardType_Land"],
            },
        }
        self.match.instance_archive = dict(self.match.game_objects)

        d1 = _make_decision(
            1,
            "GREMessageType_ActionsAvailableReq",
            {
                "actionsAvailableReq": {
                    "actions": [
                        {"actionType": "ActionType_Play", "instanceId": 100, "grpId": 79738},
                        {"actionType": "ActionType_Cast", "instanceId": 101, "grpId": 98497},
                    ]
                }
            },
            turn=5,
            phase="Phase_Main1",
        )
        self.assertTrue(self.classifier.classify(self.match, d1).keep)

        # 紧接着玩家按建议下了地 #100 -> 战场多了 #201，手牌仅剩 #101，无其他变化 -> 应静默跳过
        self.match.zones[31]["objectInstanceIds"] = [101]
        self.match.zones[28]["objectInstanceIds"] = [200, 201]
        self.match.game_objects[201] = {
            "instanceId": 201,
            "grpId": 79738,
            "controllerSeatId": 1,
            "cardTypes": ["CardType_Land"],
        }
        d2 = _make_decision(
            2,
            "GREMessageType_ActionsAvailableReq",
            {
                "actionsAvailableReq": {
                    "actions": [
                        {"actionType": "ActionType_Cast", "instanceId": 101, "grpId": 98497},
                    ]
                }
            },
            turn=5,
            phase="Phase_Main1",
        )
        res2 = self.classifier.classify(self.match, d2)
        self.assertFalse(res2.keep)
        self.assertIn("纯下地", res2.reason)
        # 若下地是解锁该咒语的必要条件，必须再次通知。
        self.classifier.reset()
        self.match.zones[31]["objectInstanceIds"] = [100, 101]
        self.match.zones[28]["objectInstanceIds"] = [200]
        d1.raw_message["actionsAvailableReq"]["actions"].pop()
        self.classifier.classify(self.match, d1)
        self.match.zones[31]["objectInstanceIds"] = [101]
        self.match.zones[28]["objectInstanceIds"] = [200, 201]
        self.assertTrue(self.classifier.classify(self.match, d2).keep)

    def test_skip_repeated_activate_only_window_same_turn(self) -> None:
        self.match.turn_info = {"turnNumber": 18, "activePlayer": 2, "phase": "Phase_Main1"}
        self.match.zones = {
            28: {"zoneId": 28, "type": "ZoneType_Battlefield", "objectInstanceIds": [301]},
            31: {"zoneId": 31, "type": "ZoneType_Hand", "ownerSeatId": 1, "objectInstanceIds": []},
            35: {
                "zoneId": 35,
                "type": "ZoneType_Hand",
                "ownerSeatId": 2,
                "objectInstanceIds": [401],
            },
            27: {"zoneId": 27, "type": "ZoneType_Stack", "objectInstanceIds": []},
        }
        self.match.game_objects = {
            301: {
                "instanceId": 301,
                "grpId": 1001,
                "controllerSeatId": 2,
                "cardTypes": ["CardType_Creature"],
            },
        }
        act_msg = {
            "actionsAvailableReq": {
                "actions": [
                    {"actionType": "ActionType_Activate", "instanceId": 320, "abilityGrpId": 999},
                    {"actionType": "ActionType_Pass"},
                ]
            }
        }
        # 第 1 次在 T18 Main1 出现 -> 放行
        d1 = _make_decision(
            1, "GREMessageType_ActionsAvailableReq", act_msg, turn=18, phase="Phase_Main1"
        )
        self.assertTrue(self.classifier.classify(self.match, d1).keep)

        # 同回合进入 Combat/BeginCombat，盘面与堆叠毫无变化 -> 自动静默跳过防连环 Pass
        d2 = _make_decision(
            2,
            "GREMessageType_ActionsAvailableReq",
            act_msg,
            turn=18,
            phase="Phase_Combat",
            step="Step_BeginCombat",
        )
        r2 = self.classifier.classify(self.match, d2)
        self.assertFalse(r2.keep)
        self.assertIn("重复纯启动异能", r2.reason)

        # 一旦对手宣攻（attackState 改变）或有新咒语进堆叠 -> 立刻重新放行，零误杀！
        self.match.game_objects[301]["attackState"] = "AttackState_Declared"
        d3 = _make_decision(
            3,
            "GREMessageType_ActionsAvailableReq",
            act_msg,
            turn=18,
            phase="Phase_Combat",
            step="Step_DeclareAttack",
        )
        self.assertTrue(self.classifier.classify(self.match, d3).keep)

    def test_wait_does_not_swallow_gap_mulligan_when_after_seq_is_none(self) -> None:
        from mtga_coach import mcp_server as srv

        rt = srv.CoachRuntime.__new__(srv.CoachRuntime)
        rt._lock = srv.threading.RLock()
        rt.replay_mode = False
        rt.tailer = None
        rt.card_db = self.db
        rt.store = srv.MatchStateStore(self.db)
        rt.draft_store = srv.DraftStateStore(self.db, persist_path=None)
        rt.playbook_store = srv.PlaybookStore(path=srv.Path("nonexistent_test_pb.json"))
        rt.seventeen_lands = srv.SeventeenLandsClient(self.db)
        rt.formatter = srv.StateFormatter(self.db, playbook_store=rt.playbook_store)
        rt.draft_formatter = srv.DraftFormatter(self.db, rt.seventeen_lands)
        rt.classifier = DecisionClassifier(self.db)
        rt.prethink = PrethinkDetector()
        rt.delta_tracker = srv.SnapshotDeltaTracker()
        rt.overlay = srv.OverlayClient(port=19999)
        rt.overlay._last_fail_ts = 1e18  # 跳过真实端口探测
        rt.filtered_noise_count = 0
        rt.last_sent_deck_fingerprint = None
        rt.last_reported_completed_match_id = "old-match"
        rt.session_completed_matches = 0
        rt.loaded_primer_expansions = set()
        rt.loaded_draft_oracle_grps = set()
        rt.last_delivered_draft_pick = ("", 0)
        rt.last_reported_draft_completion = ("", 0)
        rt.last_delivered_decision = ("old-match", 56)
        rt._overlay_thinking_active = False

        # 模拟在两次 wait 间隙新对局已经到达了 Decision#1 (MulliganReq)
        new_match = MatchState(
            match_index=12,
            match_id="new-match-12",
            event_id="Ladder",
            room_state="Playing",
            local_seat_id=1,
            players={1: {"lifeTotal": 20}, 2: {"lifeTotal": 20}},
            gre_message_count=5,
            decision_seq=1,
            pending_decision=_make_decision(
                1,
                "GREMessageType_MulliganReq",
                {"mulliganReq": {"mulliganType": "MulliganType_London"}},
                turn=0,
            ),
        )
        rt.store.current_match = new_match

        # 传 after_decision_seq=None，必须 0ms 立刻交付 Decision#1，绝不可吞掉！
        out = srv._wait_for_next_event(rt, timeout_sec=1, after_decision_seq=None)
        self.assertIn("MulliganReq", out)
        self.assertEqual(rt.last_delivered_decision, ("new-match-12", 1))


class TestKeywordGlossary(unittest.TestCase):
    """验证官方 AbilityHanger 关键字词典加载与无噪音提取。"""

    def test_extract_official_keywords(self) -> None:
        paths = discover_mtga_paths()
        if not paths.client_loc_db:
            self.skipTest("未检测到本机 Raw_ClientLocalization 数据库")
        glossary = KeywordGlossary(paths.client_loc_db)
        self.assertGreater(glossary.size, 200)

        abilities = [
            "Impending 5—{1}{B}",
            "Evoke {U/B}{U/B}",
            "This creature enters with a number of stun counters on it equal to three minus X.",
            "Demons you control have menace, lifelink, and haste.",
            "Flying",
        ]
        extracted = glossary.extract_from_abilities(abilities)
        names = {name.lower() for name, _ in extracted}
        self.assertIn("impending", names)
        self.assertIn("evoke", names)
        self.assertIn("stun counter", names)
        self.assertIn("menace", names)
        # 极基础常识词默认跳过自动附注
        self.assertNotIn("flying", names)
        self.assertNotIn("haste", names)

        # 但主动查询依然可以查到基础词
        self.assertTrue(len(glossary.lookup("Flying")) >= 1)


if __name__ == "__main__":
    unittest.main()
