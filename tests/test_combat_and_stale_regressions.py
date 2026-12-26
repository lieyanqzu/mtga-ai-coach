"""完全离线（零 MTGA 本地数据库依赖）的战斗求解器、关键字提取与跨局过期防护回归测试。

完整覆盖 最初审查发现的 6 个高危反例：
1. 5v4 (1/1 + 4x3/3 vs 4x1/1, 对手 2 血) 绝不因 400 状态截断误报假必杀；
2. 7 血面对 1/1 进攻，2/2 阻挡绝不因生命效用不连续而选择不挡掉到 6 血；
3. GRE 明确传入空合法攻击者列表 `[]` 时绝不误当无限制报必杀；
4. GRE 传入权威 `legal_blocks`（如反色保护/不可阻挡）时严格服从 GRE 约束；
5. "Other creatures you control have flying." 绝不被误提取为自身飞行并报假必杀；
6. 跨局过期建议（旧局 M1-D35 -> 新局 M2-D1）100% 拦截不覆写悬浮窗且不污染新局序号。
"""

from __future__ import annotations

import unittest
from typing import Any

from mtga_coach import mcp_server as srv
from mtga_coach.card_db import CardDatabase, CardInfo, KeywordGlossary
from mtga_coach.decision_filter import DecisionClassifier, PrethinkDetector
from mtga_coach.engine.combat import CombatConstraints, Creature, life_utility
from mtga_coach.formatter import SnapshotDeltaTracker, StateFormatter
from mtga_coach.live_combat import (
    analyze_declare_attackers,
    analyze_declare_blockers,
    check_guaranteed_lethal,
    compute_declare_attackers_analysis,
    compute_declare_blockers_analysis,
    parse_standalone_keywords,
)
from mtga_coach.state_store import MatchState, MatchStateStore, PendingDecision


class _InMemoryCardDb(CardDatabase):
    """纯内存轻量卡牌库（无需本地 MTGA 安装，任何环境 100% 可运行）。"""

    def __init__(self, cards: dict[int, CardInfo] | None = None) -> None:
        self.official_db_path = None
        self.extras_db_path = None
        self.client_loc_db_path = None
        self._conn_en = None
        self._conn_zh = None
        self._zh_loc_table = None
        self.glossary = KeywordGlossary(None)
        self._enums = {}
        self._prompts = {}
        self._cards = cards or {}

    def get_card(self, grp_id: int) -> CardInfo | None:  # type: ignore[override]
        return self._cards.get(int(grp_id))

    def get_ability_text(self, ability_id: int, card_name: str = "") -> str:  # type: ignore[override]
        return ""


def _card(grp_id: int, name: str, abilities: tuple[str, ...] = ()) -> CardInfo:
    return CardInfo(
        grp_id=grp_id,
        name_en=name,
        name_zh=name,
        mana_cost="{2}",
        types=("Creature",),
        subtypes=("Soldier",),
        supertypes=(),
        colors=("White",),
        power="3",
        toughness="3",
        is_token=False,
        expansion="TST",
        abilities_en=abilities,
        ability_map_en={},
        linked_face_grp_ids=(),
    )


class TestCombatAndStaleRegressions(unittest.TestCase):
    """逐项回归 复现的全部 P0 反例。"""

    def test_1_5v4_no_false_lethal_truncation(self) -> None:
        """反例 1：1/1 + 4x3/3 攻 2 血对手的 4x1/1 -> 对手 4 只 1/1 挡 4 只 3/3 仅受 1 伤，绝不能报必杀！"""
        atks = [
            Creature("#101", "A", 1, 1),
            Creature("#102", "B", 3, 3),
            Creature("#103", "C", 3, 3),
            Creature("#104", "D", 3, 3),
            Creature("#105", "E", 3, 3),
        ]
        blks = [Creature(f"#20{i}", f"Token{i}", 1, 1) for i in range(1, 5)]
        is_lethal, complete, min_dmg = check_guaranteed_lethal(atks, blks, def_hp=2)
        self.assertTrue(complete)
        self.assertFalse(is_lethal)
        self.assertLessEqual(min_dmg, 1)

        # 通过实战入口再次验证不会输出任何必杀字样
        db = _InMemoryCardDb({1: _card(1, "Vanilla")})
        m = MatchState(
            match_index=1,
            match_id="m-5v4",
            room_state="Playing",
            local_seat_id=1,
            players={1: {"lifeTotal": 20}, 2: {"lifeTotal": 2}},
            turn_info={"turnNumber": 6, "activePlayer": 1, "phase": "Phase_Combat"},
            zones={
                28: {
                    "zoneId": 28,
                    "type": "ZoneType_Battlefield",
                    "objectInstanceIds": [101, 102, 103, 104, 105, 201, 202, 203, 204],
                }
            },
            game_objects={
                101: {
                    "instanceId": 101,
                    "grpId": 1,
                    "controllerSeatId": 1,
                    "cardTypes": ["CardType_Creature"],
                    "power": {"value": 1},
                    "toughness": {"value": 1},
                },
                102: {
                    "instanceId": 102,
                    "grpId": 1,
                    "controllerSeatId": 1,
                    "cardTypes": ["CardType_Creature"],
                    "power": {"value": 3},
                    "toughness": {"value": 3},
                },
                103: {
                    "instanceId": 103,
                    "grpId": 1,
                    "controllerSeatId": 1,
                    "cardTypes": ["CardType_Creature"],
                    "power": {"value": 3},
                    "toughness": {"value": 3},
                },
                104: {
                    "instanceId": 104,
                    "grpId": 1,
                    "controllerSeatId": 1,
                    "cardTypes": ["CardType_Creature"],
                    "power": {"value": 3},
                    "toughness": {"value": 3},
                },
                105: {
                    "instanceId": 105,
                    "grpId": 1,
                    "controllerSeatId": 1,
                    "cardTypes": ["CardType_Creature"],
                    "power": {"value": 3},
                    "toughness": {"value": 3},
                },
                201: {
                    "instanceId": 201,
                    "grpId": 1,
                    "controllerSeatId": 2,
                    "cardTypes": ["CardType_Creature"],
                    "power": {"value": 1},
                    "toughness": {"value": 1},
                },
                202: {
                    "instanceId": 202,
                    "grpId": 1,
                    "controllerSeatId": 2,
                    "cardTypes": ["CardType_Creature"],
                    "power": {"value": 1},
                    "toughness": {"value": 1},
                },
                203: {
                    "instanceId": 203,
                    "grpId": 1,
                    "controllerSeatId": 2,
                    "cardTypes": ["CardType_Creature"],
                    "power": {"value": 1},
                    "toughness": {"value": 1},
                },
                204: {
                    "instanceId": 204,
                    "grpId": 1,
                    "controllerSeatId": 2,
                    "cardTypes": ["CardType_Creature"],
                    "power": {"value": 1},
                    "toughness": {"value": 1},
                },
            },
        )
        out = analyze_declare_attackers(
            m,
            db,
            constraints=CombatConstraints(legal_attackers=frozenset({101, 102, 103, 104, 105})),
        )
        self.assertNotIn("必杀", out)
        self.assertIn("[EXACT]", out)

    def test_2_life_utility_monotonic_and_7hp_blocks_1_1(self) -> None:
        """反例 2：生命效用严格单调递增；7 血 2/2 面对 1/1 进攻必须阻挡吃掉 1/1，绝不能为了 6 血故意放行！"""
        for hp in range(1, 20):
            self.assertGreater(life_utility(hp + 1), life_utility(hp))

        db = _InMemoryCardDb({1: _card(1, "Bear")})
        m = MatchState(
            match_index=1,
            match_id="m-7hp",
            room_state="Playing",
            local_seat_id=1,
            players={1: {"lifeTotal": 7}, 2: {"lifeTotal": 20}},
            turn_info={"turnNumber": 4, "activePlayer": 2, "phase": "Phase_Combat"},
            zones={
                28: {"zoneId": 28, "type": "ZoneType_Battlefield", "objectInstanceIds": [101, 201]}
            },
            game_objects={
                101: {
                    "instanceId": 101,
                    "grpId": 1,
                    "controllerSeatId": 1,
                    "cardTypes": ["CardType_Creature"],
                    "power": {"value": 2},
                    "toughness": {"value": 2},
                },
                201: {
                    "instanceId": 201,
                    "grpId": 1,
                    "controllerSeatId": 2,
                    "cardTypes": ["CardType_Creature"],
                    "power": {"value": 1},
                    "toughness": {"value": 1},
                    "attackState": "AttackState_Declared",
                },
            },
        )
        out = analyze_declare_blockers(
            m, db, constraints=CombatConstraints(legal_blocks={101: frozenset({201})})
        )
        self.assertIn("Bear(2/2)[#101] 挡 Bear(1/1)[#201]", out)
        self.assertIn("我方剩 **7** 血", out)

    def test_3_empty_qualified_attackers_and_gre_legal_blocks(self) -> None:
        """反例 3 & 4：空合法攻击者 [] 返回空；GRE 宣阻约束禁止阻挡（如保护/不能被阻挡）严格生效！"""
        db = _InMemoryCardDb({1: _card(1, "Knight")})
        m = MatchState(
            match_index=1,
            match_id="m-gre",
            room_state="Playing",
            local_seat_id=1,
            players={1: {"lifeTotal": 10}, 2: {"lifeTotal": 3}},
            turn_info={"turnNumber": 4, "activePlayer": 1, "phase": "Phase_Combat"},
            zones={
                28: {"zoneId": 28, "type": "ZoneType_Battlefield", "objectInstanceIds": [101, 201]}
            },
            game_objects={
                101: {
                    "instanceId": 101,
                    "grpId": 1,
                    "controllerSeatId": 1,
                    "cardTypes": ["CardType_Creature"],
                    "power": {"value": 3},
                    "toughness": {"value": 3},
                },
                201: {
                    "instanceId": 201,
                    "grpId": 1,
                    "controllerSeatId": 2,
                    "cardTypes": ["CardType_Creature"],
                    "power": {"value": 3},
                    "toughness": {"value": 3},
                    "attackState": "AttackState_Declared",
                },
            },
        )
        # GRE 明确传入 [] -> 绝不报必杀！
        self.assertEqual(analyze_declare_attackers(m, db, qualified_attacker_iids=[]), "")
        self.assertEqual(
            analyze_declare_attackers(
                m, db, constraints=CombatConstraints(legal_attackers=frozenset())
            ),
            "",
        )

        # GRE 明确表示 #101 不能阻挡 #201（例如 #201 有反色保护/不能被阻挡）
        blk_out = analyze_declare_blockers(
            m, db, constraints=CombatConstraints(legal_blocks={101: frozenset()})
        )
        self.assertEqual(blk_out, "")

    def test_4_keyword_extraction_does_not_misattribute_lord_text(self) -> None:
        """反例 5：'Other creatures you control have flying.' 绝不能把自身误判为飞行生物！"""
        kws1, has_def1, ok1 = parse_standalone_keywords(
            ["Other creatures you control have flying."]
        )
        self.assertNotIn("flying", kws1)
        self.assertFalse(has_def1)
        self.assertFalse(ok1)

        kws2, _, ok2 = parse_standalone_keywords(["Destroy target creature with flying."])
        self.assertNotIn("flying", kws2)
        self.assertFalse(ok2)

        kws3, _, ok3 = parse_standalone_keywords(["Flying, vigilance", "First strike"])
        self.assertEqual(kws3, frozenset({"flying", "vigilance", "first_strike"}))
        self.assertTrue(ok3)

        # Skulk / Bushido 等影响战斗的未建模关键字绝不允许标 rules_complete=True！
        _, _, ok_skulk = parse_standalone_keywords(["Skulk"])
        self.assertFalse(ok_skulk)

        # Defender 被精确识别为 has_defender=True
        _, has_def, _ = parse_standalone_keywords(["Defender"])
        self.assertTrue(has_def)

        # 端到端检验：3/3 "Other creatures you control have flying." 面对 3 血对手的 3/3 绝不报必杀！
        db = _InMemoryCardDb(
            {
                10: _card(10, "Sky Lord", ("Other creatures you control have flying.",)),
                11: _card(11, "Vanilla 3/3"),
            }
        )
        m = MatchState(
            match_index=1,
            match_id="m-lord",
            room_state="Playing",
            local_seat_id=1,
            players={1: {"lifeTotal": 20}, 2: {"lifeTotal": 3}},
            turn_info={"turnNumber": 4, "activePlayer": 1, "phase": "Phase_Combat"},
            zones={
                28: {"zoneId": 28, "type": "ZoneType_Battlefield", "objectInstanceIds": [101, 201]}
            },
            game_objects={
                101: {
                    "instanceId": 101,
                    "grpId": 10,
                    "controllerSeatId": 1,
                    "cardTypes": ["CardType_Creature"],
                    "power": {"value": 3},
                    "toughness": {"value": 3},
                },
                201: {
                    "instanceId": 201,
                    "grpId": 11,
                    "controllerSeatId": 2,
                    "cardTypes": ["CardType_Creature"],
                    "power": {"value": 3},
                    "toughness": {"value": 3},
                },
            },
        )
        out = analyze_declare_attackers(
            m, db, constraints=CombatConstraints(legal_attackers=frozenset({101}))
        )
        self.assertNotIn("必杀", out)
        self.assertIn("[CONDITIONAL]", out)

    def test_5_cross_match_stale_push_blocked_even_when_new_seq_is_1(self) -> None:
        """反例 6：上一局 M1-D35 结束并切入新局 M2-D1 时，必须拦截跨局过期建议且绝不把 35 带入新局！"""
        db = _InMemoryCardDb()
        rt = srv.CoachRuntime.__new__(srv.CoachRuntime)
        rt._lock = srv.threading.RLock()
        rt.replay_mode = False
        rt.tailer = None
        rt.card_db = db
        rt.store = MatchStateStore(db)
        rt.draft_store = srv.DraftStateStore(db, persist_path=None)
        rt.playbook_store = srv.PlaybookStore(path=srv.Path("nonexistent_test_pb3.json"))
        rt.seventeen_lands = srv.SeventeenLandsClient(db)
        rt.formatter = StateFormatter(
            db, playbook_store=rt.playbook_store, seventeen_lands=rt.seventeen_lands
        )
        rt.draft_formatter = srv.DraftFormatter(db, rt.seventeen_lands)
        rt.classifier = DecisionClassifier(db)
        rt.prethink = PrethinkDetector()
        rt.delta_tracker = SnapshotDeltaTracker()
        rt.overlay = srv.OverlayClient(port=19999)
        rt.overlay._last_fail_ts = 1e18
        rt.filtered_noise_count = 0
        rt.last_sent_deck_fingerprint = None
        rt.last_reported_completed_match_id = "match-01"
        rt.session_completed_matches = 1
        rt.loaded_primer_expansions = set()
        rt.loaded_draft_oracle_grps = set()
        rt.last_delivered_draft_pick = ("", 0)
        rt.last_reported_draft_completion = ("", 0)
        # 上一次交付给 AI 的是第 1 局的 Decision#35
        rt.last_delivered_decision = ("match-01", 35)
        rt._overlay_thinking_active = False

        # 客户端现已切入全新第 2 局的 Decision#1 (MulliganReq)
        rt.store.current_match = MatchState(
            match_index=2,
            match_id="match-02",
            room_state="Playing",
            local_seat_id=1,
            players={1: {"lifeTotal": 20}, 2: {"lifeTotal": 20}},
            gre_message_count=4,
            decision_seq=1,
            pending_decision=PendingDecision(
                1,
                1,
                3,
                "GREMessageType_MulliganReq",
                [1],
                {"mulliganReq": {"mulliganType": "MulliganType_London"}},
                0,
                "",
                "",
            ),
        )

        orig_rt = srv._runtime
        srv._runtime = rt
        try:
            # 1) 即使模型只传了 after_decision_seq=35（未传 decision_token），也能靠跨局键拦截！
            res1 = srv.push_and_wait(action="旧局35拍建议", after_decision_seq=35, timeout_sec=1)
            self.assertIn("[STALE_DECISION]", res1)
            self.assertIn("跨局过期建议已拦截", res1)
            self.assertIn("MulliganReq", res1)
            self.assertEqual(rt.last_delivered_decision, ("match-02", 1))

            # 2) 显式传旧局短令牌 decision_token="M1-D35" 同样 100% 精准拦截！
            res2 = srv.push_and_wait(action="旧局令牌建议", decision_token="M1-D35", timeout_sec=1)
            self.assertIn("[STALE_DECISION]", res2)
            self.assertIn("对局 #1", res2)
        finally:
            srv._runtime = orig_rt

    def test_6_guaranteed_lethal_never_suggests_hold(self) -> None:
        """新反例 1：两只 1/1 攻 1 血对手的 2/2 -> 确定必杀，绝不能同时输出「全员留守不攻」！"""
        db = _InMemoryCardDb({1: _card(1, "Vanilla")})
        m = MatchState(
            match_index=1,
            match_id="m-lethal-hold",
            room_state="Playing",
            local_seat_id=1,
            players={1: {"lifeTotal": 10}, 2: {"lifeTotal": 1}},
            turn_info={"turnNumber": 4, "activePlayer": 1, "phase": "Phase_Combat"},
            zones={
                28: {
                    "zoneId": 28,
                    "type": "ZoneType_Battlefield",
                    "objectInstanceIds": [101, 102, 201],
                }
            },
            game_objects={
                101: {
                    "instanceId": 101,
                    "grpId": 1,
                    "controllerSeatId": 1,
                    "cardTypes": ["CardType_Creature"],
                    "power": {"value": 1},
                    "toughness": {"value": 1},
                },
                102: {
                    "instanceId": 102,
                    "grpId": 1,
                    "controllerSeatId": 1,
                    "cardTypes": ["CardType_Creature"],
                    "power": {"value": 1},
                    "toughness": {"value": 1},
                },
                201: {
                    "instanceId": 201,
                    "grpId": 1,
                    "controllerSeatId": 2,
                    "cardTypes": ["CardType_Creature"],
                    "power": {"value": 2},
                    "toughness": {"value": 2},
                },
            },
        )
        out = analyze_declare_attackers(
            m, db, constraints=CombatConstraints(legal_attackers=frozenset({101, 102}))
        )
        self.assertIn("确定必杀", out)
        self.assertNotIn("留守不攻", out)

    def test_7_global_first_strike_kills_before_normal_lifelink_step(self) -> None:
        """新反例 2（CR 510.4 & 704.5a）：两只 3/3 先攻 攻 3 血对手的 2/4 系命 -> 先攻步直接归零判负，普通步系命不发生！"""
        db = _InMemoryCardDb(
            {
                10: _card(10, "First Striker", ("First strike",)),
                20: _card(20, "Lifelink Guard", ("Lifelink",)),
            }
        )
        m = MatchState(
            match_index=1,
            match_id="m-fs-ll",
            room_state="Playing",
            local_seat_id=1,
            players={1: {"lifeTotal": 15}, 2: {"lifeTotal": 3}},
            turn_info={"turnNumber": 5, "activePlayer": 1, "phase": "Phase_Combat"},
            zones={
                28: {
                    "zoneId": 28,
                    "type": "ZoneType_Battlefield",
                    "objectInstanceIds": [101, 102, 201],
                }
            },
            game_objects={
                101: {
                    "instanceId": 101,
                    "grpId": 10,
                    "controllerSeatId": 1,
                    "cardTypes": ["CardType_Creature"],
                    "power": {"value": 3},
                    "toughness": {"value": 3},
                },
                102: {
                    "instanceId": 102,
                    "grpId": 10,
                    "controllerSeatId": 1,
                    "cardTypes": ["CardType_Creature"],
                    "power": {"value": 3},
                    "toughness": {"value": 3},
                },
                201: {
                    "instanceId": 201,
                    "grpId": 20,
                    "controllerSeatId": 2,
                    "cardTypes": ["CardType_Creature"],
                    "power": {"value": 2},
                    "toughness": {"value": 4},
                },
            },
        )
        out = analyze_declare_attackers(
            m,
            db,
            constraints=CombatConstraints(
                legal_attackers=frozenset({101, 102}),
                legal_player_targets={101: frozenset({2}), 102: frozenset({2})},
            ),
        )
        self.assertIn("[EXACT]", out)
        self.assertIn("确定必杀", out)

    def test_8_planeswalker_only_target_defender_and_empty_qualified_entry(self) -> None:
        """新反例 3/4/5：仅能攻鹏洛客不计玩家必杀；3/3 Defender 主阶段不攻；format_decision 入口空 qualifiedAttackers 不被覆盖！"""
        db = _InMemoryCardDb(
            {
                1: _card(1, "Knight"),
                2: _card(2, "Wall", ("Defender",)),
            }
        )
        m = MatchState(
            match_index=1,
            match_id="m-pw-def",
            room_state="Playing",
            local_seat_id=1,
            players={1: {"lifeTotal": 15}, 2: {"lifeTotal": 3}},
            turn_info={"turnNumber": 4, "activePlayer": 1, "phase": "Phase_Main1"},
            zones={
                28: {"zoneId": 28, "type": "ZoneType_Battlefield", "objectInstanceIds": [101, 102]}
            },
            game_objects={
                101: {
                    "instanceId": 101,
                    "grpId": 1,
                    "controllerSeatId": 1,
                    "cardTypes": ["CardType_Creature"],
                    "power": {"value": 3},
                    "toughness": {"value": 3},
                },
                102: {
                    "instanceId": 102,
                    "grpId": 2,
                    "controllerSeatId": 1,
                    "cardTypes": ["CardType_Creature"],
                    "power": {"value": 3},
                    "toughness": {"value": 3},
                },
            },
        )
        formatter = StateFormatter(db)

        # (a) 唯一合法攻击目标仅为鹏洛客 #99（无 playerSystemSeatId）-> 绝不报对玩家必杀！
        dec_pw = PendingDecision(
            1,
            1,
            10,
            "GREMessageType_DeclareAttackersReq",
            [1],
            {
                "type": "GREMessageType_DeclareAttackersReq",
                "declareAttackersReq": {
                    "qualifiedAttackers": [
                        {
                            "attackerInstanceId": 101,
                            "legalDamageRecipients": [{"planeswalkerInstanceId": 99}],
                        }
                    ]
                },
            },
            4,
            "Phase_Combat",
            "Step_DeclareAttack",
        )
        pw_text = "\n".join(formatter.format_decision(m, dec_pw))
        self.assertNotIn("必杀", pw_text)

        # (b) format_decision 完整入口传入 qualifiedAttackers=[] + attackers=[101] -> 绝不回退到 attackers 报必杀！
        dec_empty = PendingDecision(
            2,
            2,
            11,
            "GREMessageType_DeclareAttackersReq",
            [1],
            {
                "type": "GREMessageType_DeclareAttackersReq",
                "declareAttackersReq": {
                    "qualifiedAttackers": [],
                    "attackers": [
                        {
                            "attackerInstanceId": 101,
                            "legalDamageRecipients": [{"playerSystemSeatId": 2}],
                        }
                    ],
                },
            },
            4,
            "Phase_Combat",
            "Step_DeclareAttack",
        )
        empty_text = "\n".join(formatter.format_decision(m, dec_empty))
        self.assertNotIn("必杀", empty_text)
        self.assertIn("可宣攻生物 (0 个)", empty_text)

        # (c) 仅剩 #102 (3/3 Defender) 在主阶段无 GRE 约束预测 -> 不得作为攻击者报必杀！
        m.zones[28]["objectInstanceIds"] = [102]
        self.assertEqual(analyze_declare_attackers(m, db), "")

    def test_9_completed_decision_and_draft_token_stale_guard(self) -> None:
        """新反例 6：玩家已自行操作完毕 (pending_decision=None) 或轮抓已进下一抓，均丢弃过期推送！"""
        db = _InMemoryCardDb()
        rt = srv.CoachRuntime.__new__(srv.CoachRuntime)
        rt._lock = srv.threading.RLock()
        rt.replay_mode = False
        rt.tailer = None
        rt.card_db = db
        rt.store = MatchStateStore(db)
        rt.draft_store = srv.DraftStateStore(db, persist_path=None)
        rt.playbook_store = srv.PlaybookStore(path=srv.Path("nonexistent_test_pb4.json"))
        rt.seventeen_lands = srv.SeventeenLandsClient(db)
        rt.formatter = StateFormatter(
            db, playbook_store=rt.playbook_store, seventeen_lands=rt.seventeen_lands
        )
        rt.draft_formatter = srv.DraftFormatter(db, rt.seventeen_lands)
        rt.classifier = DecisionClassifier(db)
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
        rt.last_delivered_draft_pick = ("", 0)
        rt.last_reported_draft_completion = ("", 0)
        rt.last_delivered_decision = ("m-done", 1)
        rt._overlay_thinking_active = False

        # (a) 玩家已操作完毕，pending_decision=None，当前 decision_seq=2，AI 仍推 M1-D1
        rt.store.current_match = MatchState(
            match_index=1,
            match_id="m-done",
            room_state="Playing",
            local_seat_id=1,
            players={1: {"lifeTotal": 20}, 2: {"lifeTotal": 20}},
            gre_message_count=10,
            decision_seq=2,
            pending_decision=None,
        )
        orig_rt = srv._runtime
        srv._runtime = rt
        try:
            res_done = srv.push_and_wait(action="旧操作", decision_token="M1-D1", timeout_sec=1)
            self.assertIn("已自动丢弃过期建议", res_done)
            self.assertNotIn("已同步至置顶悬浮窗", res_done)

            # (b) 轮抓已推进至 P1P9 (pick_seq=9)，AI 推 P1-N8-S8 -> 立刻拦截并返回 P1P9！
            rt.draft_store.state.active = True
            rt.draft_store.state.draft_id = "d-tok"
            rt.draft_store.state.pack_number = 1
            rt.draft_store.state.pick_number = 9
            rt.draft_store.state.pick_seq = 9
            rt.draft_store.state.pack_cards = [106578, 106579]
            res_draft = srv.push_and_wait(
                action="过期P1P8抓牌",
                badge="DRAFT",
                decision_token="P1-N8-S8",
                timeout_sec=1,
            )
            self.assertIn("[STALE_DRAFT_PICK]", res_draft)
            self.assertIn("Pack 1 Pick 9", res_draft)
        finally:
            srv._runtime = orig_rt

    def test_10_multi_block_permutation_invariance_and_missing_stats_unknown(self) -> None:
        """新反例 7 & 8：多重阻挡完整伤害分配（含不灭+系命双挡必死场景！）排列不变；缺失攻防报 UNKNOWN；无法解析动态异能降级 CONDITIONAL！"""
        db = _InMemoryCardDb(
            {
                1: _card(1, "Wall 0/4"),
                2: _card(2, "Lifelinker 1/1", ("Lifelink",)),
                3: _card(3, "Menace FirstStriker 3/3", ("Menace, First strike",)),
                4: _card(4, "Flyer 1/1", ("Flying",)),
                5: _card(5, "Vanilla"),
                6: _card(6, "Indestructible Lifelinker 1/1", ("Indestructible, Lifelink",)),
                7: _card(7, "Lifelinker 2/2", ("Lifelink",)),
                8: _card(8, "Menace FirstStriker 2/3", ("Menace, First strike",)),
                9: _card(9, "Flyer 2/2", ("Flying",)),
                10: _card(10, "Flyer 3/3", ("Flying",)),
            }
        )

        # (a) 反例：0/4 + 1/1系命 挡 3/3威慑先攻 + 1/1飞（我方1血）-> 排列不变且结构化断言 defender_hp <= 0！
        def _eval_perm(bf_order: list[int]):
            m = MatchState(
                match_index=1,
                match_id="m-perm",
                room_state="Playing",
                local_seat_id=1,
                players={1: {"lifeTotal": 1}, 2: {"lifeTotal": 20}},
                turn_info={"turnNumber": 5, "activePlayer": 2, "phase": "Phase_Combat"},
                zones={
                    28: {
                        "zoneId": 28,
                        "type": "ZoneType_Battlefield",
                        "objectInstanceIds": bf_order,
                    }
                },
                game_objects={
                    101: {
                        "instanceId": 101,
                        "grpId": 1,
                        "controllerSeatId": 1,
                        "cardTypes": ["CardType_Creature"],
                        "power": {"value": 0},
                        "toughness": {"value": 4},
                    },
                    102: {
                        "instanceId": 102,
                        "grpId": 2,
                        "controllerSeatId": 1,
                        "cardTypes": ["CardType_Creature"],
                        "power": {"value": 1},
                        "toughness": {"value": 1},
                    },
                    103: {
                        "instanceId": 103,
                        "grpId": 3,
                        "controllerSeatId": 2,
                        "cardTypes": ["CardType_Creature"],
                        "power": {"value": 3},
                        "toughness": {"value": 3},
                        "attackState": "AttackState_Declared",
                    },
                    104: {
                        "instanceId": 104,
                        "grpId": 4,
                        "controllerSeatId": 2,
                        "cardTypes": ["CardType_Creature"],
                        "power": {"value": 1},
                        "toughness": {"value": 1},
                        "attackState": "AttackState_Declared",
                    },
                },
            )
            return compute_declare_blockers_analysis(
                m,
                db,
                constraints=CombatConstraints(
                    legal_blocks={101: frozenset({103}), 102: frozenset({103})}
                ),
            )

        res_a = _eval_perm([101, 102, 103, 104])
        res_b = _eval_perm([102, 101, 104, 103])
        assert res_a is not None and res_b is not None
        self.assertEqual(res_a.best_defender_hp, res_b.best_defender_hp)
        self.assertLessEqual(res_a.best_defender_hp, 0)

        # (b) 新反例：1血，我方 A(1/1 不灭系命) + B(2/2 系命) 双挡 C(2/3 威慑先攻) + D(2/2 飞)
        #     对手先攻步把全部 2 点伤害打给 B(2/2 系命) 杀掉 B -> 普通步飞打 2、A 回 1 -> 1 - 2 + 1 = 0 血必死！
        m_ind = MatchState(
            match_index=1,
            match_id="m-ind-ll",
            room_state="Playing",
            local_seat_id=1,
            players={1: {"lifeTotal": 1}, 2: {"lifeTotal": 20}},
            turn_info={"turnNumber": 6, "activePlayer": 2, "phase": "Phase_Combat"},
            zones={
                28: {
                    "zoneId": 28,
                    "type": "ZoneType_Battlefield",
                    "objectInstanceIds": [101, 102, 103, 104],
                }
            },
            game_objects={
                101: {
                    "instanceId": 101,
                    "grpId": 6,
                    "controllerSeatId": 1,
                    "cardTypes": ["CardType_Creature"],
                    "power": {"value": 1},
                    "toughness": {"value": 1},
                },
                102: {
                    "instanceId": 102,
                    "grpId": 7,
                    "controllerSeatId": 1,
                    "cardTypes": ["CardType_Creature"],
                    "power": {"value": 2},
                    "toughness": {"value": 2},
                },
                103: {
                    "instanceId": 103,
                    "grpId": 8,
                    "controllerSeatId": 2,
                    "cardTypes": ["CardType_Creature"],
                    "power": {"value": 2},
                    "toughness": {"value": 3},
                    "attackState": "AttackState_Declared",
                },
                104: {
                    "instanceId": 104,
                    "grpId": 9,
                    "controllerSeatId": 2,
                    "cardTypes": ["CardType_Creature"],
                    "power": {"value": 2},
                    "toughness": {"value": 2},
                    "attackState": "AttackState_Declared",
                },
            },
        )
        res_ind = compute_declare_blockers_analysis(
            m_ind,
            db,
            constraints=CombatConstraints(
                legal_blocks={101: frozenset({103}), 102: frozenset({103})}
            ),
        )
        assert res_ind is not None
        self.assertLessEqual(res_ind.best_defender_hp, 0)

        # (c) 缺失攻防数据 -> 精确结构化断言 confidence == UNKNOWN 且 guaranteed_lethal == False
        m_miss = MatchState(
            match_index=1,
            match_id="m-miss",
            room_state="Playing",
            local_seat_id=1,
            players={1: {"lifeTotal": 20}, 2: {"lifeTotal": 3}},
            turn_info={"turnNumber": 4, "activePlayer": 1, "phase": "Phase_Combat"},
            zones={
                28: {"zoneId": 28, "type": "ZoneType_Battlefield", "objectInstanceIds": [101, 201]}
            },
            game_objects={
                101: {
                    "instanceId": 101,
                    "grpId": 5,
                    "controllerSeatId": 1,
                    "cardTypes": ["CardType_Creature"],
                    "power": {"value": 3},
                    "toughness": {"value": 3},
                },
                201: {
                    "instanceId": 201,
                    "grpId": 5,
                    "controllerSeatId": 2,
                    "cardTypes": ["CardType_Creature"],
                    "toughness": {"value": 4},
                },
            },
        )
        res_miss = compute_declare_attackers_analysis(
            m_miss, db, constraints=CombatConstraints(legal_attackers=frozenset({101}))
        )
        assert res_miss is not None
        self.assertEqual(res_miss.confidence, "UNKNOWN")
        self.assertFalse(res_miss.guaranteed_lethal)
        self.assertIn(201, res_miss.missing_stats)

        # (d) 新反例：对手 1/4 存在无法解析的动态异能 ID 999 -> 绝不能报 EXACT 必杀！
        m_ua = MatchState(
            match_index=1,
            match_id="m-ua",
            room_state="Playing",
            local_seat_id=1,
            players={1: {"lifeTotal": 20}, 2: {"lifeTotal": 3}},
            turn_info={"turnNumber": 4, "activePlayer": 1, "phase": "Phase_Combat"},
            zones={
                28: {"zoneId": 28, "type": "ZoneType_Battlefield", "objectInstanceIds": [101, 201]}
            },
            game_objects={
                101: {
                    "instanceId": 101,
                    "grpId": 10,
                    "controllerSeatId": 1,
                    "cardTypes": ["CardType_Creature"],
                    "power": {"value": 3},
                    "toughness": {"value": 3},
                },
                201: {
                    "instanceId": 201,
                    "grpId": 5,
                    "controllerSeatId": 2,
                    "cardTypes": ["CardType_Creature"],
                    "power": {"value": 1},
                    "toughness": {"value": 4},
                    "uniqueAbilities": [{"id": 1, "grpId": 999}],
                },
            },
        )
        res_ua = compute_declare_attackers_analysis(
            m_ua, db, constraints=CombatConstraints(legal_attackers=frozenset({101}))
        )
        assert res_ua is not None
        self.assertEqual(res_ua.confidence, "CONDITIONAL")
        self.assertFalse(res_ua.guaranteed_lethal)
        self.assertIn(999, res_ua.unresolved_abilities)

    def test_11_stale_decoupled_from_noise_and_draft_token_lifecycle(self) -> None:
        """新反例 9 & 10：过期噪音丢弃；已提交 P1P1 绝不再返回旧卡包且下一包正常唤醒；旧格式/超前序号/reset后旧令牌全部拦截！"""
        db = _InMemoryCardDb()
        rt = srv.CoachRuntime.__new__(srv.CoachRuntime)
        rt._lock = srv.threading.RLock()
        rt.replay_mode = False
        rt.tailer = None
        rt.card_db = db
        rt.store = MatchStateStore(db)
        rt.draft_store = srv.DraftStateStore(db, persist_path=None)
        rt.playbook_store = srv.PlaybookStore(path=srv.Path("nonexistent_test_pb5.json"))
        rt.seventeen_lands = srv.SeventeenLandsClient(db)
        rt.formatter = StateFormatter(
            db, playbook_store=rt.playbook_store, seventeen_lands=rt.seventeen_lands
        )
        rt.draft_formatter = srv.DraftFormatter(db, rt.seventeen_lands)
        rt.classifier = DecisionClassifier(db)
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
        rt.last_delivered_draft_pick = ("", 0)
        rt.last_reported_draft_completion = ("", 0)
        rt.last_delivered_decision = ("m-noise", 1)
        rt._overlay_thinking_active = False

        rt.store.current_match = MatchState(
            match_index=1,
            match_id="m-noise",
            room_state="Playing",
            local_seat_id=1,
            players={1: {"lifeTotal": 20}, 2: {"lifeTotal": 20}},
            gre_message_count=10,
            decision_seq=2,
            pending_decision=PendingDecision(
                2,
                2,
                15,
                "GREMessageType_ActionsAvailableReq",
                [1],
                {"actionsAvailableReq": {"actions": [{"actionType": "ActionType_Pass"}]}},
                3,
                "Phase_Main1",
                "",
            ),
        )
        orig_rt = srv._runtime
        srv._runtime = rt
        try:
            res_n = srv.push_and_wait(action="过期施放建议", decision_token="M1-D1", timeout_sec=1)
            self.assertIn("已丢弃旧建议并继续监听", res_n)
            self.assertNotIn("已同步至置顶悬浮窗", res_n)

            # (a) 轮抓已提交 P1P1 但下一包未到 -> 丢弃旧建议且【绝不再返回旧卡包 R1-P1-N1-S1】！
            rt.draft_store.ingest_event(
                {"draftId": "draft-A", "SelfPack": 1, "SelfPick": 1, "PackCards": "101,102"}
            )
            rt.draft_store.ingest_event({"Pack": 1, "Pick": 1, "GrpIds": [101]})
            res_picked = srv.push_and_wait(
                action="过期P1P1抓101", badge="DRAFT", decision_token="R1-P1-N1-S1", timeout_sec=1
            )
            self.assertIn("已自行提交选牌", res_picked)
            self.assertNotIn("已同步至置顶悬浮窗", res_picked)
            self.assertNotIn("DraftToken: R1-P1-N1-S1", res_picked)

            # (b) 正常下一包 P1P2 到达 -> 必须正常唤醒！
            rt.draft_store.ingest_event(
                {"draftId": "draft-A", "SelfPack": 1, "SelfPick": 2, "PackCards": "103,104"}
            )
            self.assertTrue(rt._is_new_draft_pick())

            # (c) 开启第二场独立轮抓 draft-B -> 令牌升级为 R2-P1-N1-S1；
            #     旧会话令牌 R1-P1-N1-S1、无会话号旧格式 P1-N1-S1、以及超前伪造序号 R2-P1-N1-S20 必须全部被拦截！
            rt.draft_store.ingest_event(
                {"draftId": "draft-B", "SelfPack": 1, "SelfPick": 1, "PackCards": "201,202"}
            )
            self.assertEqual(rt.draft_store.state.draft_session_id, 2)
            for bad_tok in ("R1-P1-N1-S1", "P1-N1-S1", "R2-P1-N1-S20"):
                res_bad = srv.push_and_wait(
                    action=f"非法令牌测试 {bad_tok}",
                    badge="DRAFT",
                    decision_token=bad_tok,
                    timeout_sec=1,
                )
                self.assertIn("[STALE_DRAFT_PICK]", res_bad, f"Token {bad_tok} should be rejected!")
                self.assertNotIn("已同步至置顶悬浮窗", res_bad)

            # (d) 状态机默认 reset() 后会话号必须自增，旧令牌 R2-P1-N1-S1 自动作废！
            rt.draft_store.reset()
            self.assertEqual(rt.draft_store.state.draft_session_id, 3)
        finally:
            srv._runtime = orig_rt

    def test_12_unknown_attack_recipient_consistency(self) -> None:
        """新反例 11：缺失 legalDamageRecipients 时 formatter 与 combat solver 保持一致且降级 [CONDITIONAL]！"""
        db = _InMemoryCardDb({1: _card(1, "Knight")})

        m_unk = MatchState(
            match_index=1,
            match_id="m-unk-rec",
            room_state="Playing",
            local_seat_id=1,
            players={1: {"lifeTotal": 20}, 2: {"lifeTotal": 3}},
            turn_info={"turnNumber": 4, "activePlayer": 1, "phase": "Phase_Combat"},
            zones={28: {"zoneId": 28, "type": "ZoneType_Battlefield", "objectInstanceIds": [101]}},
            game_objects={
                101: {
                    "instanceId": 101,
                    "grpId": 1,
                    "controllerSeatId": 1,
                    "cardTypes": ["CardType_Creature"],
                    "power": {"value": 3},
                    "toughness": {"value": 3},
                },
            },
        )
        dec_unk = PendingDecision(
            1,
            1,
            10,
            "GREMessageType_DeclareAttackersReq",
            [1],
            {
                "type": "GREMessageType_DeclareAttackersReq",
                "declareAttackersReq": {"qualifiedAttackers": [{"attackerInstanceId": 101}]},
            },
            4,
            "Phase_Combat",
            "Step_DeclareAttack",
        )
        unk_txt = "\n".join(StateFormatter(db).format_decision(m_unk, dec_unk))
        self.assertIn("未知目标", unk_txt)
        self.assertIn("[CONDITIONAL]", unk_txt)

    def test_13_double_strike_trample_all_cases_and_blocker_unknown_target(self) -> None:
        """第六轮反例 1 & 6：CR 702.19d 连击+践踏全 6 组精准矩阵（含宣攻+宣阻）；宣阻缺失 attackInfo.targetId 降级 CONDITIONAL！"""
        from mtga_coach.engine.combat import resolve_global_combat

        ds_only = Creature("#1", "DS", 3, 3, frozenset({"double_strike"}))
        ds_tr = Creature("#2", "DS_TR", 3, 3, frozenset({"double_strike", "trample"}))

        # 完整覆盖 建议的全部 6 组连击/连击践踏矩阵
        matrix = [
            (ds_only, [Creature("#10", "B1", 1, 1)], 0),
            (ds_tr, [Creature("#11", "B1", 1, 1)], 5),
            (ds_tr, [Creature("#12", "B2", 2, 2)], 4),
            (ds_tr, [Creature("#13", "B3", 3, 3)], 3),
            (ds_tr, [Creature("#14", "B4", 4, 4)], 2),
            (ds_tr, [Creature("#15", "B1a", 1, 1), Creature("#16", "B1b", 1, 1)], 4),
        ]
        for atk, blks, expected_dmg in matrix:
            ok, new_hp, *_ = resolve_global_combat([atk], blks, tuple(0 for _ in blks), def_hp=10)
            self.assertTrue(ok)
            self.assertEqual(
                10 - new_hp, expected_dmg, f"Failed for {atk.name} vs {[b.name for b in blks]}"
            )

        # 端到端检验 3/3 连击践踏 vs 5 血对手 1/1（宣攻必杀 + 宣阻剩 0 血！）
        db = _InMemoryCardDb(
            {
                1: _card(1, "DS Trample", ("Double strike, Trample",)),
                2: _card(2, "Token 1/1"),
            }
        )
        m_atk = MatchState(
            match_index=1,
            match_id="m-dstr-atk",
            room_state="Playing",
            local_seat_id=1,
            players={1: {"lifeTotal": 20}, 2: {"lifeTotal": 5}},
            turn_info={"turnNumber": 4, "activePlayer": 1, "phase": "Phase_Combat"},
            zones={
                28: {"zoneId": 28, "type": "ZoneType_Battlefield", "objectInstanceIds": [101, 201]}
            },
            game_objects={
                101: {
                    "instanceId": 101,
                    "grpId": 1,
                    "controllerSeatId": 1,
                    "cardTypes": ["CardType_Creature"],
                    "power": {"value": 3},
                    "toughness": {"value": 3},
                },
                201: {
                    "instanceId": 201,
                    "grpId": 2,
                    "controllerSeatId": 2,
                    "cardTypes": ["CardType_Creature"],
                    "power": {"value": 1},
                    "toughness": {"value": 1},
                },
            },
        )
        res_atk = compute_declare_attackers_analysis(
            m_atk,
            db,
            constraints=CombatConstraints(
                legal_attackers=frozenset({101}), legal_player_targets={101: frozenset({2})}
            ),
        )
        assert res_atk is not None
        self.assertEqual(res_atk.confidence, "EXACT")
        self.assertTrue(res_atk.guaranteed_lethal)
        self.assertEqual(res_atk.lethal_min_damage, 5)

        # 防守方视角 + 宣阻缺失 attackInfo.targetId 降级 CONDITIONAL
        m_blk = MatchState(
            match_index=1,
            match_id="m-dstr-blk",
            room_state="Playing",
            local_seat_id=2,
            players={1: {"lifeTotal": 20}, 2: {"lifeTotal": 5}},
            turn_info={"turnNumber": 4, "activePlayer": 1, "phase": "Phase_Combat"},
            zones={
                28: {"zoneId": 28, "type": "ZoneType_Battlefield", "objectInstanceIds": [101, 201]}
            },
            game_objects={
                101: {
                    "instanceId": 101,
                    "grpId": 1,
                    "controllerSeatId": 1,
                    "cardTypes": ["CardType_Creature"],
                    "power": {"value": 3},
                    "toughness": {"value": 3},
                    "attackState": "AttackState_Declared",
                },
                201: {
                    "instanceId": 201,
                    "grpId": 2,
                    "controllerSeatId": 2,
                    "cardTypes": ["CardType_Creature"],
                    "power": {"value": 1},
                    "toughness": {"value": 1},
                },
            },
        )
        res_blk = compute_declare_blockers_analysis(
            m_blk, db, constraints=CombatConstraints(legal_blocks={201: frozenset({101})})
        )
        assert res_blk is not None
        # 缺失 targetId -> 必须降级为 CONDITIONAL（绝不标 EXACT），且连击践踏阻挡后承伤 5 -> 剩 0 血！
        self.assertEqual(res_blk.confidence, "CONDITIONAL")
        self.assertFalse(res_blk.rules_complete)
        self.assertLessEqual(res_blk.best_defender_hp, 0)

    def test_14_draft_timing_all_three_cases_reset_and_invalid_token(self) -> None:
        """第六轮反例 2/3/4/5：覆盖全部轮抓时序（已选P1P1且P1P2已到绝不吞P1P2！/ 主动查询不回旧包 / reset后旧令牌拦截 / 非法令牌bad拦截）。"""
        db = _InMemoryCardDb()
        rt = srv.CoachRuntime.__new__(srv.CoachRuntime)
        rt._lock = srv.threading.RLock()
        rt.replay_mode = False
        rt.tailer = None
        rt.card_db = db
        rt.store = MatchStateStore(db)
        rt.draft_store = srv.DraftStateStore(db, persist_path=None)
        rt.playbook_store = srv.PlaybookStore(path=srv.Path("nonexistent_test_pb6.json"))
        rt.seventeen_lands = srv.SeventeenLandsClient(db)
        rt.formatter = StateFormatter(
            db, playbook_store=rt.playbook_store, seventeen_lands=rt.seventeen_lands
        )
        rt.draft_formatter = srv.DraftFormatter(db, rt.seventeen_lands)
        rt.classifier = DecisionClassifier(db)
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
        rt.last_delivered_draft_pick = ("", 0)
        rt.last_reported_draft_completion = ("", 0)
        rt.last_delivered_decision = ("", 0)
        rt._overlay_thinking_active = False

        orig_rt = srv._runtime
        srv._runtime = rt
        try:
            # 1) 玩家收到 P1P1 -> 自行提交 P1P1 -> 此时主动调用 get_draft_state() 绝不能再返回 P1P1 选牌！
            rt.draft_store.ingest_event(
                {"draftId": "d-timing", "SelfPack": 1, "SelfPick": 1, "PackCards": "101,102"}
            )
            rt.draft_store.ingest_event({"Pack": 1, "Pick": 1, "GrpIds": [101]})
            self.assertFalse(rt.draft_store.state.has_pending_pick())
            state_after_pick = srv.get_draft_state()
            self.assertIn("已提交选牌", state_after_pick)
            self.assertNotIn("DraftToken: R1-P1-N1-S1", state_after_pick)

            # 2) 核心时序：紧接着 P1P2 新卡包已经到达！此时 AI 姗姗来迟推送针对 P1P1 的 R1-P1-N1-S1 ->
            #    必须拦截旧建议并【立即返回 P1P2 新卡包】，绝不可吞掉 P1P2！
            rt.draft_store.ingest_event(
                {"draftId": "d-timing", "SelfPack": 1, "SelfPick": 2, "PackCards": "201,202"}
            )
            self.assertTrue(rt.draft_store.state.has_pending_pick())
            res_p2 = srv.push_and_wait(
                action="过期P1P1建议", badge="DRAFT", decision_token="R1-P1-N1-S1", timeout_sec=1
            )
            self.assertIn("[STALE_DRAFT_PICK]", res_p2)
            self.assertIn("Pack 1 Pick 2", res_p2)
            self.assertIn("DraftToken: R1-P1-N2-S2", res_p2)
            self.assertNotIn("已同步至置顶悬浮窗", res_p2)

            # 3) Reset 后无活跃轮抓，拿旧令牌 R1-P1-N2-S2 推送 -> 必须拒绝拦截！
            rt.draft_store.reset()
            res_after_reset = srv.push_and_wait(
                action="reset后旧建议", badge="DRAFT", decision_token="R1-P1-N2-S2", timeout_sec=1
            )
            self.assertIn("[STALE_DRAFT_PICK]", res_after_reset)
            self.assertNotIn("已同步至置顶悬浮窗", res_after_reset)

            # 4) 传入完全无法解析的非法令牌 "bad" -> 必须明确拒绝拦截！
            res_bad = srv.push_and_wait(
                action="乱写令牌建议", badge="SUGGEST", decision_token="bad", timeout_sec=1
            )
            self.assertIn("[INVALID_TOKEN]", res_bad)
            self.assertNotIn("已同步至置顶悬浮窗", res_bad)
        finally:
            srv._runtime = orig_rt

    def test_15_marked_damage_trample_indestructible_and_isolated_lethal_proof(self) -> None:
        """第七轮反例 1 & 5：CR 702.19b 已有标记伤害的不灭生物践踏全 6 组矩阵 + 单独飞行必杀不被无关截断降级！"""
        from mtga_coach.engine.combat import resolve_global_combat

        tr3 = Creature("#1", "Trampler", 3, 3, frozenset({"trample"}))
        no_tr3 = Creature("#2", "Vanilla", 3, 3)

        # 给出的完整 6 组已标记伤害矩阵
        matrix = [
            (
                tr3,
                Creature("#10", "Ind2/2", 2, 2, frozenset({"indestructible"}), marked_damage=0),
                1,
            ),
            (
                tr3,
                Creature("#11", "Ind2/2", 2, 2, frozenset({"indestructible"}), marked_damage=1),
                2,
            ),
            (
                tr3,
                Creature("#12", "Ind2/2", 2, 2, frozenset({"indestructible"}), marked_damage=2),
                3,
            ),
            (
                tr3,
                Creature("#13", "Ind2/2", 2, 2, frozenset({"indestructible"}), marked_damage=5),
                3,
            ),
            (tr3, Creature("#14", "Ord4/4", 4, 4, marked_damage=2), 1),
            (
                no_tr3,
                Creature("#15", "Ind2/2", 2, 2, frozenset({"indestructible"}), marked_damage=2),
                0,
            ),
        ]
        for atk, blk, expected_dmg in matrix:
            ok, new_hp, *_ = resolve_global_combat([atk], [blk], (0,), def_hp=10)
            self.assertTrue(ok)
            self.assertEqual(
                10 - new_hp,
                expected_dmg,
                f"Failed for {atk.name} vs {blk.name} (dmg={blk.marked_damage})",
            )

        # 端到端检验：3/3 践踏 vs 3 血对手 2/2 不灭(已标记2伤) -> EXACT 确定必杀（穿透 3 血）！
        db = _InMemoryCardDb(
            {
                1: _card(1, "Trampler 3/3", ("Trample",)),
                2: _card(2, "Indestructible 2/2", ("Indestructible",)),
            }
        )
        m = MatchState(
            match_index=1,
            match_id="m-marked",
            room_state="Playing",
            local_seat_id=1,
            players={1: {"lifeTotal": 20}, 2: {"lifeTotal": 3}},
            turn_info={"turnNumber": 4, "activePlayer": 1, "phase": "Phase_Combat"},
            zones={
                28: {"zoneId": 28, "type": "ZoneType_Battlefield", "objectInstanceIds": [101, 201]}
            },
            game_objects={
                101: {
                    "instanceId": 101,
                    "grpId": 1,
                    "controllerSeatId": 1,
                    "cardTypes": ["CardType_Creature"],
                    "power": {"value": 3},
                    "toughness": {"value": 3},
                },
                201: {
                    "instanceId": 201,
                    "grpId": 2,
                    "controllerSeatId": 2,
                    "cardTypes": ["CardType_Creature"],
                    "power": {"value": 2},
                    "toughness": {"value": 2},
                    "damage": 2,
                },
            },
        )
        res = compute_declare_attackers_analysis(
            m,
            db,
            constraints=CombatConstraints(
                legal_attackers=frozenset({101}), legal_player_targets={101: frozenset({2})}
            ),
        )
        assert res is not None
        self.assertEqual(res.confidence, "EXACT")
        self.assertTrue(res.guaranteed_lethal)
        self.assertEqual(res.lethal_min_damage, 3)

        # 真实构造独立必杀证毕场景：我方 3/3 飞行 + 9/9 地面，对手 3 血有两只 2/2 地面；
        # 9/9 被两只 2/2 多重阻挡超过精确枚举上限(power=9>8)，但单派 3/3 飞行完整证毕必杀 -> 仍须返回 EXACT！
        db_iso = _InMemoryCardDb(
            {
                1: _card(1, "Flyer 3/3", ("Flying",)),
                2: _card(2, "Giant 9/9"),
                3: _card(3, "Bear 2/2"),
            }
        )
        m_iso = MatchState(
            match_index=1,
            match_id="m-iso",
            room_state="Playing",
            local_seat_id=1,
            players={1: {"lifeTotal": 20}, 2: {"lifeTotal": 3}},
            turn_info={"turnNumber": 6, "activePlayer": 1, "phase": "Phase_Combat"},
            zones={
                28: {
                    "zoneId": 28,
                    "type": "ZoneType_Battlefield",
                    "objectInstanceIds": [101, 102, 201, 202],
                }
            },
            game_objects={
                101: {
                    "instanceId": 101,
                    "grpId": 1,
                    "controllerSeatId": 1,
                    "cardTypes": ["CardType_Creature"],
                    "power": {"value": 3},
                    "toughness": {"value": 3},
                },
                102: {
                    "instanceId": 102,
                    "grpId": 2,
                    "controllerSeatId": 1,
                    "cardTypes": ["CardType_Creature"],
                    "power": {"value": 9},
                    "toughness": {"value": 9},
                },
                201: {
                    "instanceId": 201,
                    "grpId": 3,
                    "controllerSeatId": 2,
                    "cardTypes": ["CardType_Creature"],
                    "power": {"value": 2},
                    "toughness": {"value": 2},
                },
                202: {
                    "instanceId": 202,
                    "grpId": 3,
                    "controllerSeatId": 2,
                    "cardTypes": ["CardType_Creature"],
                    "power": {"value": 2},
                    "toughness": {"value": 2},
                },
            },
        )
        res_iso = compute_declare_attackers_analysis(
            m_iso,
            db_iso,
            constraints=CombatConstraints(
                legal_attackers=frozenset({101, 102}),
                legal_player_targets={101: frozenset({2}), 102: frozenset({2})},
            ),
        )
        assert res_iso is not None
        self.assertEqual(res_iso.confidence, "EXACT")
        self.assertTrue(res_iso.guaranteed_lethal)
        self.assertEqual(res_iso.lethal_attackers, ("#101",))

    def test_16_future_match_token_malformed_badge_mismatch_and_15_card_pack(self) -> None:
        """第七/八轮反例：M1-D1bad/M1-D99 拒绝且后续 Decision#2 正常唤醒；中英文 Badge 与 Token 交叉校验；15张包重复回执不丢最后一张牌！"""
        db = _InMemoryCardDb()
        rt = srv.CoachRuntime.__new__(srv.CoachRuntime)
        rt._lock = srv.threading.RLock()
        rt.replay_mode = False
        rt.tailer = None
        rt.card_db = db
        rt.store = MatchStateStore(db)
        rt.draft_store = srv.DraftStateStore(db, persist_path=None)
        rt.playbook_store = srv.PlaybookStore(path=srv.Path("nonexistent_test_pb7.json"))
        rt.seventeen_lands = srv.SeventeenLandsClient(db)
        rt.formatter = StateFormatter(
            db, playbook_store=rt.playbook_store, seventeen_lands=rt.seventeen_lands
        )
        rt.draft_formatter = srv.DraftFormatter(db, rt.seventeen_lands)
        rt.classifier = DecisionClassifier(db)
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
        rt.last_delivered_draft_pick = ("", 0)
        rt.last_reported_draft_completion = ("", 0)
        rt.last_delivered_decision = ("m-tok", 1)
        rt._overlay_thinking_active = False

        rt.store.current_match = MatchState(
            match_index=1,
            match_id="m-tok",
            room_state="Playing",
            local_seat_id=1,
            players={1: {"lifeTotal": 20}, 2: {"lifeTotal": 20}},
            gre_message_count=5,
            decision_seq=1,
            pending_decision=PendingDecision(
                1,
                1,
                5,
                "GREMessageType_MulliganReq",
                [1],
                {"mulliganReq": {"mulliganType": "MulliganType_London"}},
                0,
                "",
                "",
            ),
        )
        orig_rt = srv._runtime
        srv._runtime = rt
        try:
            # (a) 畸形后缀 M1-D1bad -> 拒绝
            r_bad = srv.push_and_wait(action="Keep", decision_token="M1-D1bad", timeout_sec=1)
            self.assertIn("[INVALID_TOKEN]", r_bad)
            self.assertNotIn("已同步至置顶悬浮窗", r_bad)

            # (b) 未来序号 M1-D99 -> 拒绝，且随后 Decision#2 到达时必须立刻正常唤醒！
            r_fut = srv.push_and_wait(action="Keep", decision_token="M1-D99", timeout_sec=1)
            self.assertIn("[INVALID_TOKEN]", r_fut)
            self.assertNotIn("已同步至置顶悬浮窗", r_fut)

            rt.store.current_match.decision_seq = 2
            rt.store.current_match.pending_decision = PendingDecision(
                2, 2, 8, "GREMessageType_ChooseStartingPlayerReq", [1], {}, 0, "", ""
            )
            r_d2 = srv._wait_for_next_event(rt, timeout_sec=1, after_decision_seq=None)
            self.assertIn("ChooseStartingPlayerReq", r_d2)
            self.assertEqual(rt.last_delivered_decision, ("m-tok", 2))

            # (c) 中英文 Token 与 Badge 交叉冲突全部拒绝（含中文“轮抓”“调度”“选牌”）
            for tok, bdg in (
                ("M1-D2", "DRAFT"),
                ("M1-D2", "轮抓"),
                ("M1-D2", "P1P1 选牌"),
                ("R1-P1-N1-S1", "SUGGEST"),
                ("R1-P1-N1-S1", "调度"),
            ):
                r_mix = srv.push_and_wait(
                    action="混搭", badge=bdg, decision_token=tok, timeout_sec=1
                )
                self.assertIn("[INVALID_TOKEN]", r_mix, f"Expected reject for {tok} + {bdg}")

            # (d) 15 张卡包 + 重复 P3P14 回执在 P3P15 到达后乱序抵达 -> 绝不提前完结、绝不丢失最后一张牌 102！
            ds_store = srv.DraftStateStore(db, persist_path=None)
            ds_store.ingest_event(
                {"draftId": "d-15", "SelfPack": 3, "SelfPick": 14, "PackCards": "101,102"}
            )
            ds_store.ingest_event({"Pack": 3, "Pick": 14, "GrpIds": [101]})
            self.assertFalse(ds_store.state.completed)
            self.assertEqual(ds_store.state.completion_seq, 0)

            ds_store.ingest_event(
                {"draftId": "d-15", "SelfPack": 3, "SelfPick": 15, "PackCards": "102"}
            )
            # P3P14 的重复回执此时才迟到！
            ds_store.ingest_event({"Pack": 3, "Pick": 14, "GrpIds": [101]})
            self.assertFalse(ds_store.state.completed)
            self.assertTrue(ds_store.state.has_pending_pick())
            self.assertEqual(ds_store.state.completion_seq, 0)

            # P3P15 真正提交后才完结，且完整保留 [101, 102]
            ds_store.ingest_event({"Pack": 3, "Pick": 15, "GrpIds": [102]})
            self.assertTrue(ds_store.state.completed)
            self.assertEqual(ds_store.state.completion_seq, 1)
            self.assertEqual(ds_store.state.picked_cards, [101, 102])
        finally:
            srv._runtime = orig_rt

    def test_17_double_strike_deathtouch_trample_vs_indestructible_matrix(self) -> None:
        """第八轮反例（CR 702.2c & 702.19b）：3/3 连击死触践踏 vs 1/1~4/4 不灭，死触分配门槛不跨伤害步骤沿用！"""
        from mtga_coach.engine.combat import resolve_global_combat, simulate_combat_exchange

        atk = Creature(
            "#1", "DS_DT_TR", 3, 3, frozenset({"double_strike", "deathtouch", "trample"})
        )
        # 1/1 不灭：先攻步打 1 穿透 2，普通步 rem_t=0 穿透 3 -> 共 5；
        # 2/2、3/3、4/4 不灭：先攻步打 1 穿透 2，普通步 rem_t>0 仍须用死触再打 1 穿透 2 -> 共 4！
        for tough, expected_dmg in ((1, 5), (2, 4), (3, 4), (4, 4)):
            blk = Creature("#2", f"Ind{tough}", tough, tough, frozenset({"indestructible"}))
            ok, new_hp, *_ = resolve_global_combat([atk], [blk], (0,), def_hp=10)
            self.assertTrue(ok)
            self.assertEqual(
                10 - new_hp, expected_dmg, f"resolve_global_combat failed for {tough}/{tough} ind"
            )
            dmg_legacy, *_ = simulate_combat_exchange(atk, [blk])
            self.assertEqual(
                dmg_legacy, expected_dmg, f"simulate_combat_exchange failed for {tough}/{tough} ind"
            )

        # 端到端校验：3/3 连击死触践踏 vs 5 血对手 2/2 不灭 -> 只能打 4 血，绝不能报确定必杀！
        db = _InMemoryCardDb(
            {
                1: _card(1, "Venom Knight", ("Double strike, Deathtouch, Trample",)),
                2: _card(2, "Indestructible 2/2", ("Indestructible",)),
            }
        )
        m = MatchState(
            match_index=1,
            match_id="m-dsdt",
            room_state="Playing",
            local_seat_id=1,
            players={1: {"lifeTotal": 20}, 2: {"lifeTotal": 5}},
            turn_info={"turnNumber": 4, "activePlayer": 1, "phase": "Phase_Combat"},
            zones={
                28: {"zoneId": 28, "type": "ZoneType_Battlefield", "objectInstanceIds": [101, 201]}
            },
            game_objects={
                101: {
                    "instanceId": 101,
                    "grpId": 1,
                    "controllerSeatId": 1,
                    "cardTypes": ["CardType_Creature"],
                    "power": {"value": 3},
                    "toughness": {"value": 3},
                },
                201: {
                    "instanceId": 201,
                    "grpId": 2,
                    "controllerSeatId": 2,
                    "cardTypes": ["CardType_Creature"],
                    "power": {"value": 2},
                    "toughness": {"value": 2},
                },
            },
        )
        res = compute_declare_attackers_analysis(
            m,
            db,
            constraints=CombatConstraints(
                legal_attackers=frozenset({101}), legal_player_targets={101: frozenset({2})}
            ),
        )
        assert res is not None
        self.assertEqual(res.confidence, "EXACT")
        self.assertFalse(res.guaranteed_lethal)
        self.assertEqual(res.best_value_damage, 4)

    def test_18_chinese_card_names_shorthand_guard_microstep_filter_and_decide_now(self) -> None:
        """第九轮改进：战斗精算优先输出完整中文牌名；悬浮窗编号自检提醒；我方零变化过渡微步骤去噪；⚡ 立刻决策一键绕过降噪！"""
        from mtga_coach.state_store import PendingDecision

        # 1. 战斗精算优先展示完整中文牌名+攻防，避免裸 #204 诱导 AI 照抄
        def _zh_card(gid: int, en: str, zh: str, p: str, t: str) -> CardInfo:
            return CardInfo(
                grp_id=gid,
                name_en=en,
                name_zh=zh,
                mana_cost="{2}",
                types=("Creature",),
                subtypes=("Human",),
                supertypes=(),
                colors=("Red",),
                power=p,
                toughness=t,
                is_token=False,
                expansion="TRK",
                abilities_en=(),
                ability_map_en={},
                linked_face_grp_ids=(),
            )

        db = _InMemoryCardDb(
            {
                10: _zh_card(10, "Munitions Enthusiast", "军火爱好者", "3", "2"),
                11: _zh_card(11, "Horta", "霍塔", "7", "6"),
                12: _zh_card(12, "Silicon Prospector", "硅基勘探员", "4", "4"),
            }
        )
        m_blk = MatchState(
            match_index=1,
            match_id="m-zh",
            room_state="Playing",
            local_seat_id=1,
            players={1: {"lifeTotal": 5}, 2: {"lifeTotal": 20}},
            turn_info={"turnNumber": 5, "activePlayer": 2, "phase": "Phase_Combat"},
            zones={
                28: {
                    "zoneId": 28,
                    "type": "ZoneType_Battlefield",
                    "objectInstanceIds": [204, 229, 239],
                }
            },
            game_objects={
                229: {
                    "instanceId": 229,
                    "grpId": 12,
                    "controllerSeatId": 1,
                    "cardTypes": ["CardType_Creature"],
                    "power": {"value": 4},
                    "toughness": {"value": 4},
                },
                239: {
                    "instanceId": 239,
                    "grpId": 11,
                    "controllerSeatId": 2,
                    "cardTypes": ["CardType_Creature"],
                    "power": {"value": 7},
                    "toughness": {"value": 6},
                    "attackState": "AttackState_Declared",
                },
            },
        )
        blk_md = analyze_declare_blockers(
            m_blk, db, constraints=CombatConstraints(legal_blocks={229: frozenset({239})})
        )
        self.assertIn("硅基勘探员(4/4)[#229] 挡 霍塔(7/6)[#239]", blk_md)

        # 2. 悬浮窗编号违规自检提醒：抓出 #204 与 [A4]，不误伤正常中文全名
        self.assertEqual(
            srv._check_overlay_shorthand_warning("用 硅基勘探员(4/4) 挡 霍塔(7/6)", "", "保血"), ""
        )
        w1 = srv._check_overlay_shorthand_warning("用 #204 挡 #239", "", "")
        self.assertIn("#204", w1)
        w2 = srv._check_overlay_shorthand_warning("[A4] 施放 军火爱好者", "", "")
        self.assertIn("[A4]", w2)

        # 3. 我方回合零变化过渡微步骤去噪：
        #    Main1 已决策留瞬间 -> 切到 BeginCombat / Ending(End) 盘面零变化且动作是子集 -> aggressive 跳过，balanced 保留；
        #    但对手回合 Ending(End) 绝不跳过！
        clf = DecisionClassifier(db)
        instant_action = {"actionType": "ActionType_Cast", "instanceId": 301, "grpId": 10}
        m_flow = MatchState(
            match_index=1,
            match_id="m-micro",
            room_state="Playing",
            local_seat_id=1,
            players={1: {"lifeTotal": 20}, 2: {"lifeTotal": 20}},
            turn_info={"turnNumber": 3, "activePlayer": 1, "phase": "Phase_Main1", "step": ""},
            zones={
                31: {
                    "zoneId": 31,
                    "type": "ZoneType_Hand",
                    "ownerSeatId": 1,
                    "objectInstanceIds": [301],
                },
                28: {"zoneId": 28, "type": "ZoneType_Battlefield", "objectInstanceIds": []},
            },
            game_objects={301: {"instanceId": 301, "grpId": 10, "controllerSeatId": 1}},
        )
        d_main1 = PendingDecision(
            seq=1,
            msg_type="GREMessageType_ActionsAvailableReq",
            msg_id=1,
            game_state_id=10,
            system_seat_ids=[1],
            turn_number=3,
            phase="Phase_Main1",
            step="",
            raw_message={
                "actionsAvailableReq": {
                    "actions": [
                        instant_action,
                        {"actionType": "ActionType_Cast", "instanceId": 302, "grpId": 12},
                    ]
                }
            },
        )
        self.assertTrue(clf.classify(m_flow, d_main1, filter_level="aggressive").keep)

        d_begin_cbt = PendingDecision(
            seq=2,
            msg_type="GREMessageType_ActionsAvailableReq",
            msg_id=2,
            game_state_id=11,
            system_seat_ids=[1],
            turn_number=3,
            phase="Phase_Combat",
            step="Step_BeginCombat",
            raw_message={"actionsAvailableReq": {"actions": [instant_action]}},
        )
        self.assertFalse(clf.classify(m_flow, d_begin_cbt, filter_level="aggressive").keep)
        # balanced 模式必须保留
        clf_bal = DecisionClassifier(db)
        clf_bal.classify(m_flow, d_main1, filter_level="balanced")
        self.assertTrue(clf_bal.classify(m_flow, d_begin_cbt, filter_level="balanced").keep)

        # 对手回合 Ending/End（留费打瞬间）绝不能被跳过！
        m_flow.turn_info = {
            "turnNumber": 4,
            "activePlayer": 2,
            "phase": "Phase_Ending",
            "step": "Step_End",
        }
        d_opp_main = PendingDecision(
            seq=3,
            msg_type="GREMessageType_ActionsAvailableReq",
            msg_id=3,
            game_state_id=12,
            system_seat_ids=[1],
            turn_number=4,
            phase="Phase_Main1",
            step="",
            raw_message={"actionsAvailableReq": {"actions": [instant_action]}},
        )
        d_opp_end = PendingDecision(
            seq=4,
            msg_type="GREMessageType_ActionsAvailableReq",
            msg_id=4,
            game_state_id=13,
            system_seat_ids=[1],
            turn_number=4,
            phase="Phase_Ending",
            step="Step_End",
            raw_message={"actionsAvailableReq": {"actions": [instant_action]}},
        )
        self.assertTrue(clf.classify(m_flow, d_opp_main, filter_level="aggressive").keep)
        self.assertTrue(clf.classify(m_flow, d_opp_end, filter_level="aggressive").keep)

        # 4. 「⚡ 立刻决策」按钮信号：绕过降噪 & Delta，分别测试有待决决策与无待决决策（对手回合）两种场景！
        class _FakeOverlay:
            def __init__(self, msgs: list[dict[str, Any]]) -> None:
                self._msgs = list(msgs)

            def pop_user_messages(self, backoff_sec: float = 0.0) -> list[dict[str, Any]]:
                out = list(self._msgs)
                self._msgs.clear()
                return out

            def is_running(self) -> bool:
                return False

            def set_status(self, *a: Any, **kw: Any) -> bool:
                return False

        rt = srv.CoachRuntime.__new__(srv.CoachRuntime)
        rt._lock = srv.threading.RLock()
        rt.replay_mode = False
        rt.tailer = None
        rt.card_db = db
        rt.store = MatchStateStore(db)
        rt.draft_store = srv.DraftStateStore(db, persist_path=None)
        rt.playbook_store = srv.PlaybookStore(path=srv.Path("nonexistent_test_pb9.json"))
        rt.seventeen_lands = srv.SeventeenLandsClient(db)
        rt.formatter = StateFormatter(
            db, playbook_store=rt.playbook_store, seventeen_lands=rt.seventeen_lands
        )
        rt.draft_formatter = srv.DraftFormatter(db, rt.seventeen_lands)
        rt.classifier = DecisionClassifier(db)
        rt.prethink = PrethinkDetector()
        rt.delta_tracker = SnapshotDeltaTracker()
        rt.filtered_noise_count = 0
        rt.last_sent_deck_fingerprint = None
        rt.last_reported_completed_match_id = ""
        rt.session_completed_matches = 0
        rt.loaded_primer_expansions = set()
        rt.loaded_draft_oracle_grps = set()
        rt.last_delivered_draft_pick = ("", 0)
        rt.last_reported_draft_completion = ("", 0)
        rt._overlay_thinking_active = False

        # 场景 A：当前 Decision#2 已被降噪跳过且 last_delivered_decision 已推进到 2，
        #         玩家点击「⚡ 决策」-> 仍立即唤醒并返回完整盘面 + M1-D2 Token！
        rt.store.current_match = MatchState(
            match_index=1,
            match_id="m-force",
            room_state="Playing",
            local_seat_id=1,
            players={1: {"lifeTotal": 20}, 2: {"lifeTotal": 20}},
            turn_info={
                "turnNumber": 3,
                "activePlayer": 1,
                "phase": "Phase_Combat",
                "step": "Step_BeginCombat",
            },
            gre_message_count=10,
            decision_seq=2,
            pending_decision=d_begin_cbt,
        )
        rt.last_delivered_decision = ("m-force", 2)
        rt.overlay = _FakeOverlay(
            [{"id": 1, "kind": "decide_now", "text": "立刻决策", "timestamp": "12:00:00"}]
        )
        out_a = srv._wait_for_next_event(rt, timeout_sec=1)
        self.assertIn("玩家手动点击「立刻决策」", out_a)
        self.assertIn("Token: M1-D2", out_a)
        self.assertIn("badge='SUGGEST'", out_a)

        # 场景 B：当前无挂起我方 GRE 决策（例如对手回合中），点击「⚡ 决策」-> 提示不传 decision_token、改用 PRETHINK
        rt.store.current_match.pending_decision = None
        rt.overlay = _FakeOverlay(
            [{"id": 2, "kind": "decide_now", "text": "立刻决策", "timestamp": "12:00:05"}]
        )
        out_b = srv._wait_for_next_event(rt, timeout_sec=1)
        self.assertIn("玩家手动点击「立刻决策」", out_b)
        self.assertIn("不要传 `decision_token`", out_b)
        self.assertIn("badge='PRETHINK'", out_b)

    def test_19_microstep_fp_draft_invariants_decide_routing_and_cn_regex(self) -> None:
        """第九轮 审查全部 7 项回归：
        1. 过渡微步骤战场指纹包含攻防/动态异能/grpId，绝不误杀战斗前增益/变身；
        2. activePlayer=None 未知时保守放行，不走激进跳过；
        3. 跨轮抓迟到回执（有 draftId 与无 draftId 卡包归属）绝不污染下一场牌池；
        4. 已完成轮抓重复收到最后卡包与回执绝不重新激活，同场迟到旧包绝不倒退抓位；
        5. 「⚡ 立刻决策」严格状态路由：轮抓等待间隙与已结束对局绝不泄露上一局残留 M1-D1；
        6. 轮抓实际卡包提示词统一为完整中文牌名，无 `[D编号] 牌名` 冲突；
        7. 中文相邻编号 `用#204挡#239保血` 准确触发自检警告。
        """
        from mtga_coach.state_store import PendingDecision

        db = _InMemoryCardDb(
            {
                10: _card(10, "Instant Bolt"),
                11: _card(11, "Opp Creature"),
                12: _card(12, "Transformed Creature"),
                101: _card(101, "DraftA Card"),
                201: _card(201, "DraftB Card 1"),
                202: _card(202, "DraftB Card 2"),
            }
        )

        # --- 1 & 2. 过渡微步骤指纹：生物变大 / 获得新异能 / grpId 变化 / activePlayer=None 均必须唤醒 ---
        instant_act = {"actionType": "ActionType_Cast", "instanceId": 301, "grpId": 10}
        main1_dec = PendingDecision(
            seq=1,
            msg_type="GREMessageType_ActionsAvailableReq",
            msg_id=1,
            game_state_id=10,
            system_seat_ids=[1],
            turn_number=3,
            phase="Phase_Main1",
            step="",
            raw_message={"actionsAvailableReq": {"actions": [instant_act]}},
        )
        begin_cbt_dec = PendingDecision(
            seq=2,
            msg_type="GREMessageType_ActionsAvailableReq",
            msg_id=2,
            game_state_id=11,
            system_seat_ids=[1],
            turn_number=3,
            phase="Phase_Combat",
            step="Step_BeginCombat",
            raw_message={"actionsAvailableReq": {"actions": [instant_act]}},
        )

        def _make_match(opp_obj: dict[str, Any], active_player: int | None = 1) -> MatchState:
            ti: dict[str, Any] = {"turnNumber": 3, "phase": "Phase_Main1", "step": ""}
            if active_player is not None:
                ti["activePlayer"] = active_player
            return MatchState(
                match_index=1,
                match_id="m-fp",
                room_state="Playing",
                local_seat_id=1,
                players={1: {"lifeTotal": 20}, 2: {"lifeTotal": 20}},
                turn_info=ti,
                zones={
                    31: {
                        "zoneId": 31,
                        "type": "ZoneType_Hand",
                        "ownerSeatId": 1,
                        "objectInstanceIds": [301],
                    },
                    28: {"zoneId": 28, "type": "ZoneType_Battlefield", "objectInstanceIds": [401]},
                },
                game_objects={
                    301: {"instanceId": 301, "grpId": 10, "controllerSeatId": 1},
                    401: opp_obj,
                },
            )

        base_opp = {
            "instanceId": 401,
            "grpId": 11,
            "controllerSeatId": 2,
            "cardTypes": ["CardType_Creature"],
            "power": {"value": 2},
            "toughness": {"value": 2},
            "abilities": [1001],
            "uniqueAbilities": [],
        }

        # (a) 对手生物从 2/2 变成 6/6 -> 必须唤醒
        clf_pt = DecisionClassifier(db)
        m_pt = _make_match(dict(base_opp))
        self.assertTrue(clf_pt.classify(m_pt, main1_dec, filter_level="aggressive").keep)
        m_pt.game_objects[401] = {**base_opp, "power": {"value": 6}, "toughness": {"value": 6}}
        self.assertTrue(clf_pt.classify(m_pt, begin_cbt_dec, filter_level="aggressive").keep)

        # (b) 对手生物获得新异能（abilities 与 uniqueAbilities 均测）-> 必须唤醒
        for ab_field, ab_val in (("abilities", [1001, 2002]), ("uniqueAbilities", [9001])):
            clf_ab = DecisionClassifier(db)
            m_ab = _make_match(dict(base_opp))
            self.assertTrue(clf_ab.classify(m_ab, main1_dec, filter_level="aggressive").keep)
            m_ab.game_objects[401] = {**base_opp, ab_field: ab_val}
            self.assertTrue(clf_ab.classify(m_ab, begin_cbt_dec, filter_level="aggressive").keep)

        # (c) 相同实例 grpId 变化（如变身/复制）-> 必须唤醒
        clf_gid = DecisionClassifier(db)
        m_gid = _make_match(dict(base_opp))
        self.assertTrue(clf_gid.classify(m_gid, main1_dec, filter_level="aggressive").keep)
        m_gid.game_objects[401] = {**base_opp, "grpId": 12}
        self.assertTrue(clf_gid.classify(m_gid, begin_cbt_dec, filter_level="aggressive").keep)

        # (d) activePlayer 未知 -> 保守放行
        clf_unk = DecisionClassifier(db)
        m_unk = _make_match(dict(base_opp), active_player=None)
        self.assertTrue(clf_unk.classify(m_unk, main1_dec, filter_level="aggressive").keep)
        self.assertTrue(clf_unk.classify(m_unk, begin_cbt_dec, filter_level="aggressive").keep)

        # --- 3. 跨轮抓迟到回执（带旧 draftId 与无 draftId 卡包归属）绝不污染新场牌池 ---
        for receipt_with_id in (True, False):
            ds_store = srv.DraftStateStore(db, persist_path=None)
            ds_store.ingest_event(
                {"draftId": "draft-A", "SelfPack": 1, "SelfPick": 1, "PackCards": "101,102"}
            )
            ds_store.ingest_event({"draftId": "draft-A", "Pack": 1, "Pick": 1, "GrpIds": [101]})
            self.assertEqual(ds_store.state.picked_cards, [101])

            # 切到轮抓 B，候选 [201, 202]
            ds_store.ingest_event(
                {"draftId": "draft-B", "SelfPack": 1, "SelfPick": 1, "PackCards": "201,202"}
            )
            self.assertEqual(ds_store.state.picked_cards, [])
            self.assertTrue(ds_store.state.has_pending_pick())

            # 轮抓 A 的选择 101 回执迟到（分别测试带 draftId="draft-A" 和无 draftId）
            late_receipt: dict[str, Any] = {"Pack": 1, "Pick": 1, "GrpIds": [101]}
            if receipt_with_id:
                late_receipt["draftId"] = "draft-A"
            ds_store.ingest_event(late_receipt)
            self.assertEqual(ds_store.state.picked_cards, [])
            self.assertTrue(ds_store.state.has_pending_pick())

            # 轮抓 B 真实选择 202 -> 正常记录
            ds_store.ingest_event({"draftId": "draft-B", "Pack": 1, "Pick": 1, "GrpIds": [202]})
            self.assertEqual(ds_store.state.picked_cards, [202])
            self.assertFalse(ds_store.state.has_pending_pick())

        # --- 4. 轮抓结束后重复收到最后卡包与回执绝不重新激活；同场旧包绝不倒退 ---
        ds_fin = srv.DraftStateStore(db, persist_path=None)
        ds_fin.ingest_event(
            {"draftId": "draft-Z", "SelfPack": 3, "SelfPick": 14, "PackCards": "101,201"}
        )
        ds_fin.ingest_event({"draftId": "draft-Z", "Pack": 3, "Pick": 14, "GrpIds": [101]})
        ds_fin.ingest_event(
            {"draftId": "draft-Z", "SelfPack": 3, "SelfPick": 15, "PackCards": "202"}
        )
        # 迟到旧包 P3P14 到达 -> 绝不倒退当前抓位
        ds_fin.ingest_event(
            {"draftId": "draft-Z", "SelfPack": 3, "SelfPick": 14, "PackCards": "101,201"}
        )
        self.assertEqual((ds_fin.state.pack_number, ds_fin.state.pick_number), (3, 15))
        # 提交最后一张 P3P15 -> 正常完结
        ds_fin.ingest_event({"draftId": "draft-Z", "Pack": 3, "Pick": 15, "GrpIds": [202]})
        self.assertFalse(ds_fin.state.active)
        self.assertTrue(ds_fin.state.completed)
        self.assertEqual(ds_fin.state.completion_seq, 1)
        # 重复收到同场 P3P15 卡包通知 + 重复回执 -> 绝不能重新激活！
        ds_fin.ingest_event(
            {"draftId": "draft-Z", "SelfPack": 3, "SelfPick": 15, "PackCards": "202"}
        )
        ds_fin.ingest_event({"draftId": "draft-Z", "Pack": 3, "Pick": 15, "GrpIds": [202]})
        self.assertFalse(ds_fin.state.active)
        self.assertTrue(ds_fin.state.completed)
        self.assertEqual(ds_fin.state.completion_seq, 1)
        self.assertEqual(ds_fin.state.picked_cards, [101, 202])

        # --- 5. 「⚡ 立刻决策」严格状态路由：轮抓等待间隙 & 上局已结束均绝不泄露旧局 M1-D1 ---
        class _FakeOverlay:
            def __init__(self, msgs: list[dict[str, Any]]) -> None:
                self._msgs = list(msgs)

            def pop_user_messages(self, backoff_sec: float = 0.0) -> list[dict[str, Any]]:
                out = list(self._msgs)
                self._msgs.clear()
                return out

            def is_running(self) -> bool:
                return False

            def set_status(self, *a: Any, **kw: Any) -> bool:
                return False

        rt = srv.CoachRuntime.__new__(srv.CoachRuntime)
        rt._lock = srv.threading.RLock()
        rt.replay_mode = False
        rt.tailer = None
        rt.card_db = db
        rt.store = MatchStateStore(db)
        rt.draft_store = srv.DraftStateStore(db, persist_path=None)
        rt.playbook_store = srv.PlaybookStore(path=srv.Path("nonexistent_test_pb19.json"))
        rt.seventeen_lands = srv.SeventeenLandsClient(db)
        rt.formatter = StateFormatter(
            db, playbook_store=rt.playbook_store, seventeen_lands=rt.seventeen_lands
        )
        rt.draft_formatter = srv.DraftFormatter(db, rt.seventeen_lands)
        rt.classifier = DecisionClassifier(db)
        rt.prethink = PrethinkDetector()
        rt.delta_tracker = SnapshotDeltaTracker()
        rt.filtered_noise_count = 0
        rt.last_sent_deck_fingerprint = None
        rt.last_reported_completed_match_id = "m-old"
        rt.session_completed_matches = 1
        rt.loaded_primer_expansions = set()
        rt.loaded_draft_oracle_grps = set()
        rt.last_delivered_draft_pick = ("", 0)
        rt.last_reported_draft_completion = ("", 0)
        rt.last_delivered_decision = ("m-old", 1)
        rt._overlay_thinking_active = False

        # 模拟：上一局已完成但残留旧 pending_decision；当前正在轮抓且刚提交 P1P1、等待 P1P2
        rt.store.current_match = MatchState(
            match_index=1,
            match_id="m-old",
            room_state="Completed",
            local_seat_id=1,
            match_result_text="胜利",
            gre_message_count=50,
            decision_seq=1,
            pending_decision=main1_dec,
        )
        rt.draft_store.ingest_event(
            {"draftId": "draft-wait", "SelfPack": 1, "SelfPick": 1, "PackCards": "201,202"}
        )
        rt.draft_store.ingest_event(
            {"draftId": "draft-wait", "Pack": 1, "Pick": 1, "GrpIds": [201]}
        )
        self.assertTrue(rt.draft_store.state.active)
        self.assertFalse(rt.draft_store.state.has_pending_pick())

        rt.overlay = _FakeOverlay(
            [{"id": 1, "kind": "decide_now", "text": "立刻决策", "timestamp": "12:01:00"}]
        )
        out_gap = srv._wait_for_next_event(rt, timeout_sec=1)
        self.assertIn("轮抓等待下一包间隙", out_gap)
        self.assertNotIn("M1-D1", out_gap)

        # 模拟：无活跃轮抓且上一局已结束（残留旧 pending_decision）点击「⚡ 决策」-> 绝不返回 M1-D1
        rt.draft_store.reset()
        rt.overlay = _FakeOverlay(
            [{"id": 2, "kind": "decide_now", "text": "立刻决策", "timestamp": "12:02:00"}]
        )
        out_idle = srv._wait_for_next_event(rt, timeout_sec=1)
        self.assertIn("当前无进行中的对局或待选卡包", out_idle)
        self.assertNotIn("M1-D1", out_idle)

        # --- 6. 轮抓卡包快照提示词统一要求完整中文牌名，无 `[D编号] 牌名` 冲突 ---
        ds_fmt = srv.DraftStateStore(db, persist_path=None)
        ds_fmt.ingest_event(
            {"draftId": "draft-fmt", "SelfPack": 1, "SelfPick": 1, "PackCards": "201,202"}
        )
        pick_md = rt.draft_formatter.format_draft_pick(ds_fmt.state)
        self.assertNotIn("[D编号] 牌名", pick_md)
        self.assertIn("完整中文牌名", pick_md)

        # --- 7. 中文紧邻编号正则不再漏检 ---
        w_cn = srv._check_overlay_shorthand_warning("用#204挡#239保血", "", "")
        self.assertIn("#204", w_cn)
        self.assertIn("#239", w_cn)
        w_low = srv._check_overlay_shorthand_warning("[d1] 军火爱好者", "", "")
        self.assertIn("[d1]", w_low)

    def test_20_ability_formats_my_bf_activate_draft_identity_and_completion_dedup(self) -> None:
        """第十轮 审查全部 8 项回归：
        1. uniqueAbilities 三种格式 ([9001] / [{'grpId':9001}] / [{'value':9001}]) 降噪器与战斗求解器全部兼容；
        2. 纯启动异能过滤纳入己方战场（我方生物 2/2->6/6 在 aggressive & balanced 下均唤醒）；
        3. 迟到旧场 A 卡包通知绝不清空新场 B 牌池（retired_draft_ids）；
        4. 迟到旧场 A 快抓完成通知绝不覆盖/终结新场 B；
        5. 无 draftId 未来抓位回执绝不提前占坑吞掉真实 P1P2 卡包；
        6. 连续两场无真实 DraftId 的同系列快抓正常开启第二场并唤醒；
        7. 手动「⚡ 决策」返回 40 张组牌视图后，下次 wait 绝不重复自动触发组牌；
        8. 磁盘恢复的历史牌池在上局结束后点击「⚡ 决策」绝不误判为刚完结待组牌。
        """
        import tempfile
        from pathlib import Path

        from mtga_coach.state_store import PendingDecision

        class _AbilityDb(_InMemoryCardDb):
            def get_ability_text(self, ability_id: int, card_name: str = "") -> str:
                if ability_id == 9002:
                    return "Flying"
                return ""

        db = _AbilityDb(
            {
                10: _card(10, "Instant Bolt"),
                11: _card(11, "Creature A"),
                101: _card(101, "Card 101"),
                103: _card(103, "Card 103"),
                201: _card(201, "Card 201"),
                202: _card(202, "Card 202"),
                203: _card(203, "Card 203"),
                204: _card(204, "Card 204"),
            }
        )

        # --- 1. uniqueAbilities 三种格式交叉验证（降噪器 + 战斗求解器） ---
        instant_act = {"actionType": "ActionType_Cast", "instanceId": 301, "grpId": 10}
        main1_dec = PendingDecision(
            seq=1,
            msg_type="GREMessageType_ActionsAvailableReq",
            msg_id=1,
            game_state_id=10,
            system_seat_ids=[1],
            turn_number=3,
            phase="Phase_Main1",
            step="",
            raw_message={"actionsAvailableReq": {"actions": [instant_act]}},
        )
        begin_cbt_dec = PendingDecision(
            seq=2,
            msg_type="GREMessageType_ActionsAvailableReq",
            msg_id=2,
            game_state_id=11,
            system_seat_ids=[1],
            turn_number=3,
            phase="Phase_Combat",
            step="Step_BeginCombat",
            raw_message={"actionsAvailableReq": {"actions": [instant_act]}},
        )
        for ua_payload in ([9001], [{"grpId": 9001}], [{"value": 9001}]):
            # 1a. 降噪器必须全部识别变化并唤醒
            clf = DecisionClassifier(db)
            m = MatchState(
                match_index=1,
                match_id="m-ua",
                room_state="Playing",
                local_seat_id=1,
                players={1: {"lifeTotal": 20}, 2: {"lifeTotal": 3}},
                turn_info={"turnNumber": 3, "activePlayer": 1, "phase": "Phase_Main1", "step": ""},
                zones={
                    31: {
                        "zoneId": 31,
                        "type": "ZoneType_Hand",
                        "ownerSeatId": 1,
                        "objectInstanceIds": [301],
                    },
                    28: {"zoneId": 28, "type": "ZoneType_Battlefield", "objectInstanceIds": [401]},
                },
                game_objects={
                    301: {"instanceId": 301, "grpId": 10, "controllerSeatId": 1},
                    401: {
                        "instanceId": 401,
                        "grpId": 11,
                        "controllerSeatId": 2,
                        "cardTypes": ["CardType_Creature"],
                        "power": {"value": 2},
                        "toughness": {"value": 2},
                        "uniqueAbilities": [],
                    },
                },
            )
            self.assertTrue(clf.classify(m, main1_dec, filter_level="aggressive").keep)
            m.game_objects[401] = {**m.game_objects[401], "uniqueAbilities": ua_payload}
            self.assertTrue(
                clf.classify(m, begin_cbt_dec, filter_level="aggressive").keep,
                f"filter missed {ua_payload}",
            )

            # 1b. 战斗求解器绝不抛 AttributeError，且正确记录未解析异能并降级 CONDITIONAL
            m_cbt = MatchState(
                match_index=1,
                match_id="m-ua-cbt",
                room_state="Playing",
                local_seat_id=1,
                players={1: {"lifeTotal": 20}, 2: {"lifeTotal": 3}},
                turn_info={"turnNumber": 3, "activePlayer": 1, "phase": "Phase_Combat"},
                zones={
                    28: {"zoneId": 28, "type": "ZoneType_Battlefield", "objectInstanceIds": [401]}
                },
                game_objects={
                    401: {
                        "instanceId": 401,
                        "grpId": 11,
                        "controllerSeatId": 1,
                        "cardTypes": ["CardType_Creature"],
                        "power": {"value": 3},
                        "toughness": {"value": 3},
                        "uniqueAbilities": ua_payload,
                    },
                },
            )
            res = compute_declare_attackers_analysis(
                m_cbt,
                db,
                constraints=CombatConstraints(
                    legal_attackers=frozenset({401}), legal_player_targets={401: frozenset({2})}
                ),
            )
            assert res is not None
            self.assertEqual(res.confidence, "CONDITIONAL", f"solver failed for {ua_payload}")
            self.assertEqual(res.unresolved_abilities, (9001,))

        # 已知异能 ID (9002 -> Flying) 在三种格式下均能正常解析为 EXACT
        for ua_known in ([9002], [{"grpId": 9002}], [{"value": 9002}]):
            m_fly = MatchState(
                match_index=1,
                match_id="m-ua-fly",
                room_state="Playing",
                local_seat_id=1,
                players={1: {"lifeTotal": 20}, 2: {"lifeTotal": 3}},
                turn_info={"turnNumber": 3, "activePlayer": 1, "phase": "Phase_Combat"},
                zones={
                    28: {
                        "zoneId": 28,
                        "type": "ZoneType_Battlefield",
                        "objectInstanceIds": [401, 402],
                    }
                },
                game_objects={
                    401: {
                        "instanceId": 401,
                        "grpId": 11,
                        "controllerSeatId": 1,
                        "cardTypes": ["CardType_Creature"],
                        "power": {"value": 3},
                        "toughness": {"value": 3},
                        "uniqueAbilities": ua_known,
                    },
                    402: {
                        "instanceId": 402,
                        "grpId": 11,
                        "controllerSeatId": 2,
                        "cardTypes": ["CardType_Creature"],
                        "power": {"value": 5},
                        "toughness": {"value": 5},
                    },
                },
            )
            res_fly = compute_declare_attackers_analysis(
                m_fly,
                db,
                constraints=CombatConstraints(
                    legal_attackers=frozenset({401}), legal_player_targets={401: frozenset({2})}
                ),
            )
            assert res_fly is not None
            self.assertEqual(res_fly.confidence, "EXACT")
            self.assertTrue(res_fly.guaranteed_lethal)

        # --- 2. 纯启动异能过滤纳入己方战场（我方生物 2/2 -> 6/6，aggressive 与 balanced 均唤醒） ---
        act_only = {"actionType": "ActionType_Activate", "instanceId": 501, "abilityGrpId": 777}
        d_act1 = PendingDecision(
            seq=1,
            msg_type="GREMessageType_ActionsAvailableReq",
            msg_id=1,
            game_state_id=20,
            system_seat_ids=[1],
            turn_number=4,
            phase="Phase_Main1",
            step="",
            raw_message={"actionsAvailableReq": {"actions": [act_only]}},
        )
        d_act2 = PendingDecision(
            seq=2,
            msg_type="GREMessageType_ActionsAvailableReq",
            msg_id=2,
            game_state_id=21,
            system_seat_ids=[1],
            turn_number=4,
            phase="Phase_Combat",
            step="Step_DeclareBlock",
            raw_message={"actionsAvailableReq": {"actions": [act_only]}},
        )
        for fl in ("aggressive", "balanced"):
            clf_act = DecisionClassifier(db)
            m_act = MatchState(
                match_index=1,
                match_id="m-act",
                room_state="Playing",
                local_seat_id=1,
                players={1: {"lifeTotal": 20}, 2: {"lifeTotal": 20}},
                turn_info={"turnNumber": 4, "activePlayer": 1, "phase": "Phase_Main1"},
                zones={
                    28: {"zoneId": 28, "type": "ZoneType_Battlefield", "objectInstanceIds": [501]}
                },
                game_objects={
                    501: {
                        "instanceId": 501,
                        "grpId": 11,
                        "controllerSeatId": 1,
                        "cardTypes": ["CardType_Creature"],
                        "power": {"value": 2},
                        "toughness": {"value": 2},
                    },
                },
            )
            self.assertTrue(clf_act.classify(m_act, d_act1, filter_level=fl).keep)
            m_act.game_objects[501] = {
                **m_act.game_objects[501],
                "power": {"value": 6},
                "toughness": {"value": 6},
            }
            self.assertTrue(
                clf_act.classify(m_act, d_act2, filter_level=fl).keep,
                f"activate_only missed my bf change in {fl}",
            )

        # --- 3. 迟到旧场 A 卡包通知绝不清空新场 B 牌池 ---
        ds = srv.DraftStateStore(db, persist_path=None)
        ds.ingest_event(
            {"draftId": "draft-A", "SelfPack": 1, "SelfPick": 1, "PackCards": "101,103"}
        )
        ds.ingest_event(
            {"draftId": "draft-B", "SelfPack": 1, "SelfPick": 1, "PackCards": "201,202"}
        )
        self.assertEqual(ds.state.draft_session_id, 2)
        ds.ingest_event({"draftId": "draft-B", "Pack": 1, "Pick": 1, "GrpIds": [202]})
        self.assertEqual(ds.state.picked_cards, [202])
        # 轮抓 A 旧卡包迟到 -> 必须忽略，绝不切回 A 或清空 B 牌池！
        ds.ingest_event({"draftId": "draft-A", "SelfPack": 1, "SelfPick": 2, "PackCards": "101"})
        self.assertEqual(ds.state.draft_id, "draft-B")
        self.assertEqual(ds.state.draft_session_id, 2)
        self.assertEqual(ds.state.picked_cards, [202])

        # --- 4. 迟到旧场 A 快抓完成通知绝不终结/覆盖新场 B ---
        ds_bot = srv.DraftStateStore(db, persist_path=None)
        ds_bot.ingest_event(
            {
                "DraftId": "bot-A",
                "EventName": "QuickDraft_TRK",
                "DraftStatus": "PickNext",
                "PackNumber": 0,
                "PickNumber": 0,
                "DraftPack": [101],
                "PickedCards": [],
            }
        )
        ds_bot.ingest_event(
            {
                "DraftId": "bot-B",
                "EventName": "QuickDraft_TRK",
                "DraftStatus": "PickNext",
                "PackNumber": 0,
                "PickNumber": 0,
                "DraftPack": [201, 202],
                "PickedCards": [203],
            }
        )
        ds_bot.ingest_event(
            {
                "DraftId": "bot-A",
                "EventName": "QuickDraft_TRK",
                "DraftStatus": "Complete",
                "PickedCards": [101],
            }
        )
        self.assertTrue(ds_bot.state.active)
        self.assertFalse(ds_bot.state.completed)
        self.assertEqual(ds_bot.state.draft_id, "bot-B")
        self.assertEqual(ds_bot.state.picked_cards, [203])

        # --- 5. 无 draftId 的未来抓位回执绝不提前占坑吞掉真实 P1P2 ---
        ds_fut = srv.DraftStateStore(db, persist_path=None)
        ds_fut.ingest_event(
            {"draftId": "draft-B2", "SelfPack": 1, "SelfPick": 1, "PackCards": "201,202"}
        )
        # 收到无 draftId 的旧场 P1P2 回执（103）-> 此时 P1P2 卡包尚未见过，必须拒绝！
        ds_fut.ingest_event({"Pack": 1, "Pick": 2, "GrpIds": [103]})
        self.assertEqual(ds_fut.state.picked_cards, [])
        self.assertNotIn((1, 2), ds_fut.state.my_picks_by_slot)
        # 随后轮抓 B2 正常收到 P1P2 卡包 [203, 204] -> 正常接收并待选！
        ds_fut.ingest_event(
            {"draftId": "draft-B2", "SelfPack": 1, "SelfPick": 2, "PackCards": "203,204"}
        )
        self.assertEqual((ds_fut.state.pack_number, ds_fut.state.pick_number), (1, 2))
        self.assertEqual(ds_fut.state.pack_cards, [203, 204])
        self.assertTrue(ds_fut.state.has_pending_pick())

        # --- 6. 连续两场无真实 DraftId 的同系列快抓正常开启第二场 ---
        ds_consec = srv.DraftStateStore(db, persist_path=None)
        ds_consec.ingest_event(
            {
                "EventName": "QuickDraft_TRK_20261201",
                "DraftStatus": "PickNext",
                "PackNumber": 0,
                "PickNumber": 0,
                "DraftPack": [101],
                "PickedCards": [],
            }
        )
        ds_consec.ingest_event(
            {
                "EventName": "QuickDraft_TRK_20261201",
                "DraftStatus": "Complete",
                "PickedCards": [101],
            }
        )
        self.assertFalse(ds_consec.state.active)
        self.assertTrue(ds_consec.state.completed)
        # 第二场同系列无 DraftId 快抓 P1P1 到达 -> 必须重置并激活！
        ds_consec.ingest_event(
            {
                "EventName": "QuickDraft_TRK_20261201",
                "DraftStatus": "PickNext",
                "PackNumber": 0,
                "PickNumber": 0,
                "DraftPack": [201, 202],
                "PickedCards": [],
            }
        )
        self.assertTrue(ds_consec.state.active)
        self.assertFalse(ds_consec.state.completed)
        self.assertEqual(ds_consec.state.draft_session_id, 2)
        self.assertEqual(ds_consec.state.picked_cards, [])
        self.assertTrue(ds_consec.state.has_pending_pick())

        # --- 7 & 8. 手动组牌后绝不重复自动触发；磁盘恢复历史牌池绝不误判为刚完结待组牌 ---
        class _FakeOverlay:
            def __init__(self, msgs: list[dict[str, Any]]) -> None:
                self._msgs = list(msgs)

            def pop_user_messages(self, backoff_sec: float = 0.0) -> list[dict[str, Any]]:
                out = list(self._msgs)
                self._msgs.clear()
                return out

            def is_running(self) -> bool:
                return False

            def set_status(self, *a: Any, **kw: Any) -> bool:
                return False

        rt = srv.CoachRuntime.__new__(srv.CoachRuntime)
        rt._lock = srv.threading.RLock()
        rt.replay_mode = False
        rt.tailer = None
        rt.card_db = db
        rt.store = MatchStateStore(db)
        rt.draft_store = srv.DraftStateStore(db, persist_path=None)
        rt.playbook_store = srv.PlaybookStore(path=srv.Path("nonexistent_test_pb20.json"))
        rt.seventeen_lands = srv.SeventeenLandsClient(db)
        rt.formatter = StateFormatter(
            db, playbook_store=rt.playbook_store, seventeen_lands=rt.seventeen_lands
        )
        rt.draft_formatter = srv.DraftFormatter(db, rt.seventeen_lands)
        rt.classifier = DecisionClassifier(db)
        rt.prethink = PrethinkDetector()
        rt.delta_tracker = SnapshotDeltaTracker()
        rt.filtered_noise_count = 0
        rt.last_sent_deck_fingerprint = None
        rt.last_reported_completed_match_id = ""
        rt.session_completed_matches = 0
        rt.loaded_primer_expansions = set()
        rt.loaded_draft_oracle_grps = set()
        rt.last_delivered_draft_pick = ("", 0)
        rt.last_reported_draft_completion = ("", 0)
        rt.last_delivered_decision = ("", 0)
        rt._overlay_thinking_active = False

        # 7. 最后一抓完结后立刻点击「⚡ 决策」-> 首次返回 40 张组牌，第二次 wait 不再重复触发自动组牌！
        rt.draft_store.ingest_event(
            {"draftId": "draft-comp", "SelfPack": 3, "SelfPick": 15, "PackCards": "201"}
        )
        rt.draft_store.ingest_event(
            {"draftId": "draft-comp", "Pack": 3, "Pick": 15, "GrpIds": [201]}
        )
        self.assertTrue(rt._is_new_draft_completion())
        rt.overlay = _FakeOverlay(
            [{"id": 1, "kind": "decide_now", "text": "立刻决策", "timestamp": "12:10:00"}]
        )
        out_first = srv._wait_for_next_event(rt, timeout_sec=1)
        self.assertIn("40 张组牌阶段", out_first)
        self.assertFalse(rt._is_new_draft_completion())

        # 8. 磁盘恢复的历史牌池 + 上局对局已结束 -> 点击「⚡ 决策」返回空闲/结束提示，绝不误报 40 张组牌！
        with tempfile.TemporaryDirectory() as td:
            pfile = Path(td) / "last_draft.json"
            pfile.write_text(
                '{"draft_id": "old-disk-draft", "expansion": "TRK", "completed": true, "picked_cards": [201, 202]}',
                encoding="utf-8",
            )
            rt.draft_store = srv.DraftStateStore(db, persist_path=pfile)
            self.assertTrue(rt.draft_store.load_persisted_if_empty())
            self.assertTrue(rt.draft_store.state.restored_from_disk)
            rt.store.current_match = MatchState(
                match_index=1,
                match_id="m-done",
                room_state="Completed",
                match_result_text="胜利",
            )
            rt.last_reported_completed_match_id = "m-done"
            rt.overlay = _FakeOverlay(
                [{"id": 2, "kind": "decide_now", "text": "立刻决策", "timestamp": "12:11:00"}]
            )
            out_disk = srv._wait_for_next_event(rt, timeout_sec=1)
            self.assertIn("当前无进行中的对局或待选卡包", out_disk)
            self.assertNotIn("40 张组牌阶段", out_disk)

    def test_21_resume_draft_log_truncation_cross_mode_and_ability_sources(self) -> None:
        """第十一轮 审查全部 6 项回归：
        1. 真实磁盘持久化 -> 模拟 MCP 重启恢复 -> 同一轮抓 A 收到 P1P2 / 提交 / P1P3 全链路正常，绝不退役自身 ID 且保留已抓牌池与抓位去重；
        2. 真实 IncrementalLogTailer + CoachRuntime.sync_live() 模拟 Player.log 截断重建 -> 同场轮抓 A 保留 [101] 无缝接续 P1P2；
        3. 无 DraftId 快抓结束后切换至有 DraftId 人抓 B -> 正常开启新场；已完成牌池绝不被孤立回执修改；
        4. 无 DraftId 快抓完成事件到达正在进行的人抓 A -> 跨模式冲突直接拦截，人抓 A 毫发无损；
        5. 动态异能来源统一：Reach(9002) 放在 uniqueAbilities / abilities / abilityIds 任意字段，战斗求解器均准确识别无法斩杀！
        """
        import json
        import tempfile
        from pathlib import Path

        class _ReachDb(_InMemoryCardDb):
            def get_ability_text(self, ability_id: int, card_name: str = "") -> str:
                if ability_id == 9002:
                    return "Reach"
                return ""

        db = _ReachDb(
            {
                1: _card(1, "Flyer 3/3", ("Flying",)),
                2: _card(2, "Guard 4/4"),
                101: _card(101, "Pick 101"),
                102: _card(102, "Pick 102"),
                103: _card(103, "Pick 103"),
                201: _card(201, "Pick 201"),
                202: _card(202, "Pick 202"),
                901: _card(901, "OldBot 901"),
                902: _card(902, "OldBot 902"),
            }
        )

        # --- 1. 真实临时磁盘文件：中途持久化 -> 模拟 MCP 重启恢复 -> 同场轮抓 A 收到 P1P2/提交/P1P3 ---
        with tempfile.TemporaryDirectory() as td:
            pfile = Path(td) / "last_draft.json"
            ds1 = srv.DraftStateStore(db, persist_path=pfile)
            ds1.ingest_event(
                {"draftId": "draft-A", "SelfPack": 1, "SelfPick": 1, "PackCards": "101,102"}
            )
            ds1.ingest_event({"draftId": "draft-A", "Pack": 1, "Pick": 1, "GrpIds": [101]})
            self.assertEqual(ds1.state.picked_cards, [101])
            self.assertTrue(pfile.is_file())

            # 模拟重启 MCP：新实例化 DraftStateStore 并从磁盘恢复
            ds2 = srv.DraftStateStore(db, persist_path=pfile)
            self.assertTrue(ds2.load_persisted_if_empty())
            self.assertEqual(ds2.state.draft_id, "draft-A")
            self.assertEqual(ds2.state.picked_cards, [101])
            self.assertIn((1, 1), ds2.state.my_picks_by_slot)
            self.assertIn((1, 1), ds2.state.seen_packs)

            # 若重启后重放旧的已提交 P1P1 -> 已被去重忽略，绝不重复记账
            ds2.ingest_event(
                {"draftId": "draft-A", "SelfPack": 1, "SelfPick": 1, "PackCards": "101,102"}
            )
            ds2.ingest_event({"draftId": "draft-A", "Pack": 1, "Pick": 1, "GrpIds": [101]})
            self.assertEqual(ds2.state.picked_cards, [101])

            # 收到同场轮抓 A 的 P1P2 -> 绝不把自己加入 retired_draft_ids，且保留 [101]！
            ds2.ingest_event(
                {"draftId": "draft-A", "SelfPack": 1, "SelfPick": 2, "PackCards": "102,103"}
            )
            self.assertNotIn("draft-A", ds2.retired_draft_ids)
            self.assertEqual(ds2.state.draft_id, "draft-A")
            self.assertEqual(ds2.state.draft_session_id, 2)
            self.assertEqual(ds2.state.picked_cards, [101])
            self.assertTrue(ds2.state.has_pending_pick())

            # 提交 P1P2 -> 牌池变为 [101, 102]，再收到 P1P3 正常前进！
            ds2.ingest_event({"draftId": "draft-A", "Pack": 1, "Pick": 2, "GrpIds": [102]})
            self.assertEqual(ds2.state.picked_cards, [101, 102])
            ds2.ingest_event(
                {"draftId": "draft-A", "SelfPack": 1, "SelfPick": 3, "PackCards": "103,201"}
            )
            self.assertEqual((ds2.state.pack_number, ds2.state.pick_number), (1, 3))
            self.assertTrue(ds2.state.has_pending_pick())

        # --- 2. 真实 IncrementalLogTailer + CoachRuntime.sync_live() 模拟 Player.log 截断重建 ---
        with tempfile.TemporaryDirectory() as td:
            log_file = Path(td) / "Player.log"
            pfile2 = Path(td) / "last_draft.json"
            ev1 = json.dumps(
                {"draftId": "draft-log-A", "SelfPack": 1, "SelfPick": 1, "PackCards": "101,102"}
            )
            ev2 = json.dumps({"draftId": "draft-log-A", "Pack": 1, "Pick": 1, "GrpIds": [101]})
            log_file.write_text(
                f"[UnityCrossThreadLogger]Draft.Notify {ev1}\n"
                f"[UnityCrossThreadLogger]==> EventPlayerDraftMakePick {ev2}\n",
                encoding="utf-8",
            )

            rt = srv.CoachRuntime.__new__(srv.CoachRuntime)
            rt._lock = srv.threading.RLock()
            rt.replay_mode = False
            rt.tailer = srv.IncrementalLogTailer(log_file)
            rt.card_db = db
            rt.store = MatchStateStore(db)
            rt.draft_store = srv.DraftStateStore(db, persist_path=pfile2)
            rt.classifier = DecisionClassifier(db)
            rt.prethink = PrethinkDetector()
            rt.delta_tracker = SnapshotDeltaTracker()
            rt.filtered_noise_count = 0
            rt.last_delivered_draft_pick = ("", 0)
            rt.last_reported_draft_completion = ("", 0)

            self.assertEqual(rt.sync_live(), 2)
            self.assertEqual(rt.draft_store.state.draft_id, "draft-log-A")
            self.assertEqual(rt.draft_store.state.picked_cards, [101])

            # 截断重写一个更短的 Player.log（只包含同场轮抓 A 的 P1P2！）
            ev3 = json.dumps(
                {"draftId": "draft-log-A", "SelfPack": 1, "SelfPick": 2, "PackCards": "102,103"}
            )
            log_file.write_text(f"[UnityCrossThreadLogger]Draft.Notify {ev3}\n", encoding="utf-8")
            self.assertEqual(rt.sync_live(), 1)
            self.assertEqual(rt.draft_store.state.draft_id, "draft-log-A")
            self.assertNotIn("draft-log-A", rt.draft_store.retired_draft_ids)
            self.assertEqual(rt.draft_store.state.picked_cards, [101])
            self.assertEqual(
                (rt.draft_store.state.pack_number, rt.draft_store.state.pick_number), (1, 2)
            )
            self.assertTrue(rt.draft_store.state.has_pending_pick())

        # --- 3. 无 ID 快抓完成后切入有 ID 人抓 B；且已完成牌池绝不被孤立回执修改 ---
        ds_sw = srv.DraftStateStore(db, persist_path=None)
        ds_sw.ingest_event(
            {
                "EventName": "QuickDraft_TRK",
                "DraftStatus": "PickNext",
                "PackNumber": 0,
                "PickNumber": 0,
                "DraftPack": [101],
                "PickedCards": [],
            }
        )
        ds_sw.ingest_event(
            {"EventName": "QuickDraft_TRK", "DraftStatus": "Complete", "PickedCards": [101]}
        )
        self.assertTrue(ds_sw.state.completed)
        self.assertEqual(ds_sw.state.picked_cards, [101])
        # 孤立选牌回执绝不能修改已完成牌池！
        ds_sw.ingest_event({"draftId": "draft-B", "Pack": 1, "Pick": 1, "GrpIds": [101]})
        self.assertEqual(ds_sw.state.picked_cards, [101])
        # 收到有真实 ID 的新人抓 B 卡包 -> 必须立刻开启新场！
        ds_sw.ingest_event(
            {"draftId": "draft-B", "SelfPack": 1, "SelfPick": 1, "PackCards": "201,202"}
        )
        self.assertTrue(ds_sw.state.active)
        self.assertFalse(ds_sw.state.completed)
        self.assertEqual(ds_sw.state.draft_id, "draft-B")
        self.assertEqual(ds_sw.state.picked_cards, [])
        ds_sw.ingest_event({"draftId": "draft-B", "Pack": 1, "Pick": 1, "GrpIds": [201]})
        self.assertEqual(ds_sw.state.picked_cards, [201])

        # --- 4. 无 ID 快抓完成事件到达正在进行的人抓 A -> 必须拦截 ---
        ds_guard = srv.DraftStateStore(db, persist_path=None)
        ds_guard.ingest_event(
            {"draftId": "draft-human-A", "SelfPack": 1, "SelfPick": 1, "PackCards": "101,102"}
        )
        ds_guard.ingest_event({"draftId": "draft-human-A", "Pack": 1, "Pick": 1, "GrpIds": [101]})
        ds_guard.ingest_event(
            {"draftId": "draft-human-A", "SelfPack": 1, "SelfPick": 2, "PackCards": "102,103"}
        )
        ds_guard.ingest_event(
            {"DraftStatus": "Complete", "EventName": "QuickDraft_TRK", "PickedCards": [901, 902]}
        )
        self.assertTrue(ds_guard.state.active)
        self.assertFalse(ds_guard.state.completed)
        self.assertEqual(ds_guard.state.draft_id, "draft-human-A")
        self.assertEqual(ds_guard.state.picked_cards, [101])

        # --- 5. 动态异能来源统一：Reach(9002) 放在 uniqueAbilities / abilities / abilityIds 任意字段，战斗求解器均识别无法必杀！ ---
        for field_name, payload in (
            ("uniqueAbilities", [{"grpId": 9002}]),
            ("abilities", [9002]),
            ("abilityIds", [9002]),
        ):
            m_reach = MatchState(
                match_index=1,
                match_id=f"m-reach-{field_name}",
                room_state="Playing",
                local_seat_id=1,
                players={1: {"lifeTotal": 20}, 2: {"lifeTotal": 3}},
                turn_info={"turnNumber": 4, "activePlayer": 1, "phase": "Phase_Combat"},
                zones={
                    28: {
                        "zoneId": 28,
                        "type": "ZoneType_Battlefield",
                        "objectInstanceIds": [101, 201],
                    }
                },
                game_objects={
                    101: {
                        "instanceId": 101,
                        "grpId": 1,
                        "controllerSeatId": 1,
                        "cardTypes": ["CardType_Creature"],
                        "power": {"value": 3},
                        "toughness": {"value": 3},
                    },
                    201: {
                        "instanceId": 201,
                        "grpId": 2,
                        "controllerSeatId": 2,
                        "cardTypes": ["CardType_Creature"],
                        "power": {"value": 4},
                        "toughness": {"value": 4},
                        field_name: payload,
                    },
                },
            )
            res_r = compute_declare_attackers_analysis(
                m_reach,
                db,
                constraints=CombatConstraints(
                    legal_attackers=frozenset({101}), legal_player_targets={101: frozenset({2})}
                ),
            )
            assert res_r is not None
            self.assertEqual(res_r.confidence, "EXACT", f"failed for {field_name}")
            self.assertFalse(res_r.guaranteed_lethal, f"false lethal for {field_name}")

    def test_22_runtime_init_order_replay_isolation_final_pick_resume_and_idless_p1p1(self) -> None:
        """第十二轮 审查全部 4 项集成回归：
        1. 真实 CoachRuntime.__init__() 重启顺序：旧存档含 P1P1([101])、新日志从 P1P2 开始 -> 内存与磁盘均完整保留 [101] 且正常推进 P1P2！
        2. 离线回放 load_replay() 彻底隔离实时轮抓存档（persist_path=None），回放历史 OLD 轮抓后磁盘仍保持 A，switch_to_live() 无损切回实时状态！
        3. 磁盘恢复与日志截断挂起后直接收到第 3 包最后一抓回执（含带 draftId 与无 draftId 两种）-> 均正确入池且 completed=True, completion_seq=1！
        4. 活跃且拥有真实 draft_id 的轮抓 A 在 P1P2 时收到无 draftId 的重复 P1P1 -> 绝不退役 A 或清空牌池，后续 P1P3 正常前进！
        """
        import json
        import tempfile
        from pathlib import Path

        from mtga_coach.config import MtgaPaths

        db = _InMemoryCardDb(
            {
                101: _card(101, "Card 101"),
                102: _card(102, "Card 102"),
                103: _card(103, "Card 103"),
                201: _card(201, "Card 201"),
                202: _card(202, "Card 202"),
                901: _card(901, "Old Card 901"),
            }
        )

        # --- 1 & 2. 真实 CoachRuntime.__init__() 重启恢复 + load_replay() 存档隔离 + switch_to_live() ---
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            live_log = td_path / "Player.log"
            old_replay_log = td_path / "old_replay.log"
            persist_file = td_path / "last_draft.json"

            # 重启前：通过前一个真实 CoachRuntime 完成 P1P1 选择 101 并持久化到磁盘
            p1p1_notify = json.dumps(
                {"draftId": "draft-A", "SelfPack": 1, "SelfPick": 1, "PackCards": "101,102"}
            )
            p1p1_pick = json.dumps({"draftId": "draft-A", "Pack": 1, "Pick": 1, "GrpIds": [101]})
            live_log.write_text(
                f"[UnityCrossThreadLogger]Draft.Notify {p1p1_notify}\n"
                f"[UnityCrossThreadLogger]==> EventPlayerDraftMakePick {p1p1_pick}\n",
                encoding="utf-8",
            )
            fake_paths = MtgaPaths(
                install_dir=td_path,
                official_card_db=None,
                client_loc_db=None,
                extras_card_db=None,
                active_log_path=live_log,
                available_logs=(live_log,),
            )
            rt1 = srv.CoachRuntime(paths=fake_paths, draft_persist_path=persist_file)
            self.assertEqual(rt1.draft_store.state.draft_id, "draft-A")
            self.assertEqual(rt1.draft_store.state.picked_cards, [101])

            # 模拟游戏重启：新日志仅从 P1P2 开始；紧接着重启 MCP（构造全新真实 CoachRuntime！）
            p1p2_notify = json.dumps(
                {"draftId": "draft-A", "SelfPack": 1, "SelfPick": 2, "PackCards": "102,103"}
            )
            live_log.write_text(
                f"[UnityCrossThreadLogger]Draft.Notify {p1p2_notify}\n", encoding="utf-8"
            )

            rt2 = srv.CoachRuntime(paths=fake_paths, draft_persist_path=persist_file)
            # 内存与磁盘均必须完整保留 [101]，绝不能被空牌池覆盖！
            self.assertEqual(rt2.draft_store.state.draft_id, "draft-A")
            self.assertEqual(rt2.draft_store.state.picked_cards, [101])
            self.assertEqual(
                (rt2.draft_store.state.pack_number, rt2.draft_store.state.pick_number), (1, 2)
            )
            self.assertTrue(rt2.draft_store.state.has_pending_pick())
            disk_after_restart = json.loads(persist_file.read_text(encoding="utf-8"))
            self.assertEqual(disk_after_restart["draft_id"], "draft-A")
            self.assertEqual(disk_after_restart["picked_cards"], [101])

            # 2. 离线回放包含历史轮抓 OLD 的旧日志 -> 绝不能覆盖磁盘上的 draft-A 存档！
            old_notify = json.dumps(
                {"draftId": "draft-OLD", "SelfPack": 1, "SelfPick": 1, "PackCards": "901,902"}
            )
            old_pick = json.dumps({"draftId": "draft-OLD", "Pack": 1, "Pick": 1, "GrpIds": [901]})
            old_replay_log.write_text(
                f"[UnityCrossThreadLogger]Draft.Notify {old_notify}\n"
                f"[UnityCrossThreadLogger]==> EventPlayerDraftMakePick {old_pick}\n",
                encoding="utf-8",
            )
            rt2.load_replay(log_path=str(old_replay_log))
            self.assertTrue(rt2.replay_mode)
            self.assertEqual(rt2.draft_store.state.draft_id, "draft-OLD")
            # 验证磁盘存档毫发无损，仍是 draft-A 与 [101]！
            disk_after_replay = json.loads(persist_file.read_text(encoding="utf-8"))
            self.assertEqual(disk_after_replay["draft_id"], "draft-A")
            self.assertEqual(disk_after_replay["picked_cards"], [101])

            # 切回实时模式 -> 恢复 draft-A 的 [101] 并同步 live_log 的 P1P2！
            rt2.switch_to_live(log_path=str(live_log))
            self.assertFalse(rt2.replay_mode)
            self.assertEqual(rt2.draft_store.state.draft_id, "draft-A")
            self.assertEqual(rt2.draft_store.state.picked_cards, [101])
            self.assertEqual(
                (rt2.draft_store.state.pack_number, rt2.draft_store.state.pick_number), (1, 2)
            )
            self.assertTrue(rt2.draft_store.state.has_pending_pick())

        # --- 3. 磁盘恢复与日志截断后直接收到第 3 包最后一抓回执（有 ID & 无 ID），均正确完结 ---
        for mode_case in ("disk_with_id", "disk_no_id", "trunc_with_id", "trunc_no_id"):
            with tempfile.TemporaryDirectory() as td:
                pf = Path(td) / "last_draft.json"
                ds_init = srv.DraftStateStore(db, persist_path=pf)
                ds_init.ingest_event(
                    {"draftId": "draft-fin", "SelfPack": 3, "SelfPick": 14, "PackCards": "101,102"}
                )
                ds_init.ingest_event(
                    {"draftId": "draft-fin", "Pack": 3, "Pick": 14, "GrpIds": [101]}
                )
                ds_init.ingest_event(
                    {"draftId": "draft-fin", "SelfPack": 3, "SelfPick": 15, "PackCards": "202"}
                )
                self.assertFalse(ds_init.state.completed)

                if mode_case.startswith("disk"):
                    ds_target = srv.DraftStateStore(db, persist_path=pf)
                    self.assertTrue(ds_target.load_persisted_if_empty())
                else:
                    ds_target = ds_init
                    ds_target.suspend_for_log_truncation()

                receipt: dict[str, Any] = {"Pack": 3, "Pick": 15, "GrpIds": [202]}
                if mode_case.endswith("with_id"):
                    receipt["draftId"] = "draft-fin"
                ds_target.ingest_event(receipt)
                self.assertEqual(
                    ds_target.state.picked_cards, [101, 202], f"picked mismatch in {mode_case}"
                )
                self.assertTrue(ds_target.state.completed, f"not completed in {mode_case}")
                self.assertEqual(
                    ds_target.state.completion_seq, 1, f"completion_seq wrong in {mode_case}"
                )
                self.assertFalse(ds_target.state.active, f"still active in {mode_case}")

        # --- 4. 活跃且拥有真实 draft_id 的轮抓 A 在 P1P2 收到无 draftId 重复 P1P1 -> 绝不摧毁或退役 A ---
        ds_dup = srv.DraftStateStore(db, persist_path=None)
        ds_dup.ingest_event(
            {"draftId": "draft-A", "SelfPack": 1, "SelfPick": 1, "PackCards": "101,102"}
        )
        ds_dup.ingest_event({"draftId": "draft-A", "Pack": 1, "Pick": 1, "GrpIds": [101]})
        ds_dup.ingest_event(
            {"draftId": "draft-A", "SelfPack": 1, "SelfPick": 2, "PackCards": "102,103"}
        )
        # 收到缺少 draftId 的重复 P1P1 -> 必须安全忽略！
        ds_dup.ingest_event({"SelfPack": 1, "SelfPick": 1, "PackCards": "101,102"})
        self.assertEqual(ds_dup.state.draft_id, "draft-A")
        self.assertEqual(ds_dup.state.picked_cards, [101])
        self.assertNotIn("draft-A", ds_dup.retired_draft_ids)
        self.assertEqual((ds_dup.state.pack_number, ds_dup.state.pick_number), (1, 2))
        # 后续正常的 A 场 P1P3 照常前进！
        ds_dup.ingest_event(
            {"draftId": "draft-A", "SelfPack": 1, "SelfPick": 3, "PackCards": "201,202"}
        )
        self.assertEqual((ds_dup.state.pack_number, ds_dup.state.pick_number), (1, 3))
        self.assertEqual(ds_dup.state.picked_cards, [101])
        self.assertTrue(ds_dup.state.has_pending_pick())

    def test_23_multi_draft_log_restart_and_global_monotonic_session_tokens(self) -> None:
        """第十三轮 审查全部 2 项集成回归：
        1. 单份 Player.log 含多场轮抽（A 完成 [101] -> B 抓 [201] -> B 进入 P1P2）：
           - 保持 Player.log 不变重启真实 CoachRuntime -> 恢复到 B（绝不回退到 A 或退役 B），且可继续提交 B 的 P1P2；
           - load_replay() 后 switch_to_live() 同样完整恢复 B 与 [201]！
        2. 全局单调 DraftToken 会话号：实时 A -> 回放 X -> 回放 Y -> 切回实时，会话号严格递增永不复用；
           用实时 A 的旧令牌在回放 X 调用 push_and_wait() 必须触发 [STALE_DRAFT_PICK]，悬浮窗 push_message() 0 次调用！
        """
        import json
        import tempfile
        from pathlib import Path

        from mtga_coach.config import MtgaPaths

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            live_log = td_path / "Player.log"
            replay_x = td_path / "replay_x.log"
            replay_y = td_path / "replay_y.log"
            persist_file = td_path / "last_draft.json"

            # 构造含多场轮抽（A 完结 -> B P1P1 -> B P1P2）的完整 Player.log
            lines_ab = [
                f"[UnityCrossThreadLogger]Draft.Notify {json.dumps({'draftId': 'draft-A', 'SelfPack': 3, 'SelfPick': 15, 'PackCards': '101'})}",
                f"[UnityCrossThreadLogger]==> EventPlayerDraftMakePick {json.dumps({'draftId': 'draft-A', 'Pack': 3, 'Pick': 15, 'GrpIds': [101]})}",
                f"[UnityCrossThreadLogger]Draft.Notify {json.dumps({'draftId': 'draft-B', 'SelfPack': 1, 'SelfPick': 1, 'PackCards': '201,202'})}",
                f"[UnityCrossThreadLogger]==> EventPlayerDraftMakePick {json.dumps({'draftId': 'draft-B', 'Pack': 1, 'Pick': 1, 'GrpIds': [201]})}",
                f"[UnityCrossThreadLogger]Draft.Notify {json.dumps({'draftId': 'draft-B', 'SelfPack': 1, 'SelfPick': 2, 'PackCards': '202,203'})}",
            ]
            live_log.write_text("\n".join(lines_ab) + "\n", encoding="utf-8")

            fake_paths = MtgaPaths(
                install_dir=td_path,
                official_card_db=None,
                client_loc_db=None,
                extras_card_db=None,
                active_log_path=live_log,
                available_logs=(live_log,),
            )

            # 首次启动：应准确处于轮抽 B (P1P2)，牌池 [201]，退役场次 {"draft-A"}
            rt1 = srv.CoachRuntime(paths=fake_paths, draft_persist_path=persist_file)
            self.assertEqual(rt1.draft_store.state.draft_id, "draft-B")
            self.assertEqual(rt1.draft_store.state.picked_cards, [201])
            self.assertTrue(rt1.draft_store.state.has_pending_pick())
            self.assertFalse(rt1.draft_store.state.completed)
            self.assertIn("draft-A", rt1.draft_store.retired_draft_ids)
            self.assertNotIn("draft-B", rt1.draft_store.retired_draft_ids)

            # 1a. 保持 Player.log 完全不变，重启真实 CoachRuntime -> 必须仍处于 B，绝不能回退到 A 或退役 B！
            rt2 = srv.CoachRuntime(paths=fake_paths, draft_persist_path=persist_file)
            self.assertEqual(rt2.draft_store.state.draft_id, "draft-B")
            self.assertEqual(rt2.draft_store.state.picked_cards, [201])
            self.assertTrue(rt2.draft_store.state.has_pending_pick())
            self.assertFalse(rt2.draft_store.state.completed)
            self.assertIn("draft-A", rt2.draft_store.retired_draft_ids)
            self.assertNotIn("draft-B", rt2.draft_store.retired_draft_ids)
            disk_state = json.loads(persist_file.read_text(encoding="utf-8"))
            self.assertEqual(disk_state["draft_id"], "draft-B")
            self.assertEqual(disk_state["picked_cards"], [201])

            # 1b. 离线回放 X、Y 后再切回实时模式 -> 同样完整恢复 B，绝不误退！
            replay_x.write_text(
                f"[UnityCrossThreadLogger]Draft.Notify {json.dumps({'draftId': 'draft-X', 'SelfPack': 1, 'SelfPick': 1, 'PackCards': '301,302'})}\n",
                encoding="utf-8",
            )
            replay_y.write_text(
                f"[UnityCrossThreadLogger]Draft.Notify {json.dumps({'draftId': 'draft-Y', 'SelfPack': 1, 'SelfPick': 1, 'PackCards': '401,402'})}\n",
                encoding="utf-8",
            )

            # --- 2. 全局单调会话号 + 跨模式旧 DraftToken 严格拦截 ---
            # 模拟实时轮抽（拿一个当前真实令牌）
            live_sess = rt2.draft_store.state.draft_session_id

            # 同时测试：构造一场刚停在 P1P1 的实时轮抽，再切到回放 X（也是 P1P1-S1），校验绝不撞号！
            live_p1p1_log = td_path / "live_p1p1.log"
            live_p1p1_log.write_text(
                f"[UnityCrossThreadLogger]Draft.Notify {json.dumps({'draftId': 'draft-LIVE', 'SelfPack': 1, 'SelfPick': 1, 'PackCards': '501,502'})}\n",
                encoding="utf-8",
            )
            rt_tok = srv.CoachRuntime(
                paths=MtgaPaths(
                    install_dir=td_path,
                    official_card_db=None,
                    client_loc_db=None,
                    extras_card_db=None,
                    active_log_path=live_p1p1_log,
                    available_logs=(live_p1p1_log,),
                ),
                draft_persist_path=td_path / "tok_draft.json",
            )
            s_live = rt_tok.draft_store.state.draft_session_id
            tok_live = f"R{s_live}-P1-N1-S{rt_tok.draft_store.state.pick_seq}"

            rt_tok.load_replay(log_path=str(replay_x))
            s_x = rt_tok.draft_store.state.draft_session_id
            self.assertGreater(s_x, s_live)

            # 用实时令牌 tok_live 在回放 X 中调用 push_and_wait -> 必须被 [STALE_DRAFT_PICK] 拦截且 0 次推送！
            push_calls: list[dict[str, Any]] = []

            class _SpyOverlay:
                def is_running(self) -> bool:
                    return True

                def set_status(self, *a: Any, **kw: Any) -> bool:
                    return True

                def push_message(self, **kw: Any) -> bool:
                    push_calls.append(kw)
                    return True

                def pop_user_messages(self, *a: Any, **kw: Any) -> list[dict[str, Any]]:
                    return []

            rt_tok.overlay = _SpyOverlay()
            orig_rt = srv._runtime
            try:
                srv._runtime = rt_tok
                res_stale = srv.push_and_wait(
                    action="选 卡牌501",
                    badge="DRAFT",
                    decision_token=tok_live,
                    timeout_sec=1,
                )
                self.assertIn("STALE_DRAFT_PICK", res_stale)
                self.assertEqual(len(push_calls), 0)
            finally:
                srv._runtime = orig_rt

            # 再加载回放 Y -> 会话号再次严格递增
            rt_tok.load_replay(log_path=str(replay_y))
            s_y = rt_tok.draft_store.state.draft_session_id
            self.assertGreater(s_y, s_x)

            # 切回实时模式（rt2 测完整 A->B 日志 switch_to_live + 继续提交 B 的 P1P2）
            rt2.load_replay(log_path=str(replay_x))
            s_rx = rt2.draft_store.state.draft_session_id
            self.assertGreater(s_rx, live_sess)
            rt2.switch_to_live(log_path=str(live_log))
            s_back = rt2.draft_store.state.draft_session_id
            self.assertGreater(s_back, s_rx)
            self.assertEqual(rt2.draft_store.state.draft_id, "draft-B")
            self.assertEqual(rt2.draft_store.state.picked_cards, [201])
            self.assertTrue(rt2.draft_store.state.has_pending_pick())
            self.assertIn("draft-A", rt2.draft_store.retired_draft_ids)

            # 在实时日志中追加提交 B 的 P1P2 -> 正常写入 [201, 202]！
            with live_log.open("a", encoding="utf-8") as f:
                f.write(
                    f"[UnityCrossThreadLogger]==> EventPlayerDraftMakePick "
                    f"{json.dumps({'draftId': 'draft-B', 'Pack': 1, 'Pick': 2, 'GrpIds': [202]})}\n"
                )
            rt2.sync_live()
            self.assertEqual(rt2.draft_store.state.picked_cards, [201, 202])
            self.assertFalse(rt2.draft_store.state.has_pending_pick())

    def test_24_new_draft_p1p1_restart_and_idless_followup_pack_resume(self) -> None:
        """第十四轮 审查全部 2 项集成回归：
        1. P0：A 完成、B 刚收到 P1P1 第一包（尚未提交任何选牌）时重启 CoachRuntime，
           覆盖「无磁盘存档 / 磁盘存 A / 磁盘已存 B」三种情况，均必须准确恢复到 B 的 P1P1 待选包！
        2. P1：B 已选 [201] 进入 P1P2 后重启，截断新日志仅含缺 draftId 但带同 EventName 的 P1P2 后续卡包 ->
           保留 draft_id='draft-B' 与 [201]、绝不退役 B，后续带 B 身份的回执与 P1P3 全部正常推进！
           若无 ID 碎片事件名冲突，保守保留旧存档且绝不退役 B！
        """
        import json
        import tempfile
        from pathlib import Path

        from mtga_coach.config import MtgaPaths

        # --- 1. A 完成、B 刚到 P1P1 时重启（三种磁盘状态全矩阵） ---
        for disk_case in ("no_disk", "disk_has_A", "disk_has_B"):
            with tempfile.TemporaryDirectory() as td:
                td_path = Path(td)
                live_log = td_path / "Player.log"
                persist_file = td_path / "last_draft.json"
                fake_paths = MtgaPaths(
                    install_dir=td_path,
                    official_card_db=None,
                    client_loc_db=None,
                    extras_card_db=None,
                    active_log_path=live_log,
                    available_logs=(live_log,),
                )

                if disk_case == "disk_has_A":
                    persist_file.write_text(
                        json.dumps(
                            {
                                "draft_id": "draft-A",
                                "event_name": "PremierDraft_TRK",
                                "expansion": "TRK",
                                "draft_mode": "Human",
                                "pack_number": 3,
                                "pick_number": 15,
                                "completed": True,
                                "picked_cards": [101],
                                "my_picks_by_slot": {"3,15": [101]},
                                "seen_packs": {"3,15": [101]},
                            }
                        ),
                        encoding="utf-8",
                    )
                elif disk_case == "disk_has_B":
                    persist_file.write_text(
                        json.dumps(
                            {
                                "draft_id": "draft-B",
                                "event_name": "PremierDraft_TRK",
                                "expansion": "TRK",
                                "draft_mode": "Human",
                                "pack_number": 1,
                                "pick_number": 1,
                                "completed": False,
                                "picked_cards": [],
                                "my_picks_by_slot": {},
                                "seen_packs": {"1,1": [201, 202]},
                            }
                        ),
                        encoding="utf-8",
                    )

                lines = [
                    f"[UnityCrossThreadLogger]Draft.Notify {json.dumps({'draftId': 'draft-A', 'EventName': 'PremierDraft_TRK', 'SelfPack': 3, 'SelfPick': 15, 'PackCards': '101'})}",
                    f"[UnityCrossThreadLogger]==> EventPlayerDraftMakePick {json.dumps({'draftId': 'draft-A', 'Pack': 3, 'Pick': 15, 'GrpIds': [101]})}",
                    f"[UnityCrossThreadLogger]Draft.Notify {json.dumps({'draftId': 'draft-B', 'EventName': 'PremierDraft_TRK', 'SelfPack': 1, 'SelfPick': 1, 'PackCards': '201,202'})}",
                ]
                live_log.write_text("\n".join(lines) + "\n", encoding="utf-8")

                rt = srv.CoachRuntime(paths=fake_paths, draft_persist_path=persist_file)
                self.assertEqual(
                    rt.draft_store.state.draft_id, "draft-B", f"failed id in {disk_case}"
                )
                self.assertEqual(
                    rt.draft_store.state.pack_cards, [201, 202], f"pack lost in {disk_case}"
                )
                self.assertEqual(
                    (rt.draft_store.state.pack_number, rt.draft_store.state.pick_number),
                    (1, 1),
                    f"slot wrong in {disk_case}",
                )
                self.assertTrue(
                    rt.draft_store.state.has_pending_pick(), f"not pending in {disk_case}"
                )
                self.assertFalse(rt.draft_store.state.completed, f"completed wrong in {disk_case}")
                self.assertIn(
                    "draft-A", rt.draft_store.retired_draft_ids, f"A not retired in {disk_case}"
                )
                self.assertNotIn(
                    "draft-B", rt.draft_store.retired_draft_ids, f"B retired in {disk_case}"
                )

        # --- 2a. 截断日志仅含无 draftId 的同场后续 P1P2 卡包 -> 保留 B 与 [201] 且后续 B 事件正常推进 ---
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            live_log = td_path / "Player.log"
            persist_file = td_path / "last_draft.json"
            fake_paths = MtgaPaths(
                install_dir=td_path,
                official_card_db=None,
                client_loc_db=None,
                extras_card_db=None,
                active_log_path=live_log,
                available_logs=(live_log,),
            )

            # 重启前：B 选 201，进入 P1P2
            init_lines = [
                f"[UnityCrossThreadLogger]Draft.Notify {json.dumps({'draftId': 'draft-B', 'EventName': 'PremierDraft_TRK', 'SelfPack': 1, 'SelfPick': 1, 'PackCards': '201,202'})}",
                f"[UnityCrossThreadLogger]==> EventPlayerDraftMakePick {json.dumps({'draftId': 'draft-B', 'Pack': 1, 'Pick': 1, 'GrpIds': [201]})}",
                f"[UnityCrossThreadLogger]Draft.Notify {json.dumps({'draftId': 'draft-B', 'EventName': 'PremierDraft_TRK', 'SelfPack': 1, 'SelfPick': 2, 'PackCards': '202,203'})}",
            ]
            live_log.write_text("\n".join(init_lines) + "\n", encoding="utf-8")
            rt1 = srv.CoachRuntime(paths=fake_paths, draft_persist_path=persist_file)
            self.assertEqual(rt1.draft_store.state.draft_id, "draft-B")
            self.assertEqual(rt1.draft_store.state.picked_cards, [201])

            # 重启 MCP：新日志仅含缺 draftId 但带 EventName 的 P1P2 卡包
            live_log.write_text(
                f"[UnityCrossThreadLogger]Draft.Notify {json.dumps({'EventName': 'PremierDraft_TRK', 'SelfPack': 1, 'SelfPick': 2, 'PackCards': '202,203'})}\n",
                encoding="utf-8",
            )
            rt2 = srv.CoachRuntime(paths=fake_paths, draft_persist_path=persist_file)
            self.assertEqual(rt2.draft_store.state.draft_id, "draft-B")
            self.assertEqual(rt2.draft_store.state.picked_cards, [201])
            self.assertNotIn("draft-B", rt2.draft_store.retired_draft_ids)
            self.assertTrue(rt2.draft_store.state.has_pending_pick())
            disk_saved = json.loads(persist_file.read_text(encoding="utf-8"))
            self.assertEqual(disk_saved["draft_id"], "draft-B")
            self.assertEqual(disk_saved["picked_cards"], [201])

            # 后续正常收到带 draft-B 身份的 P1P2 回执与 P1P3 卡包 -> 全部正常接受！
            with live_log.open("a", encoding="utf-8") as f:
                f.write(
                    f"[UnityCrossThreadLogger]==> EventPlayerDraftMakePick {json.dumps({'draftId': 'draft-B', 'Pack': 1, 'Pick': 2, 'GrpIds': [202]})}\n"
                    f"[UnityCrossThreadLogger]Draft.Notify {json.dumps({'draftId': 'draft-B', 'EventName': 'PremierDraft_TRK', 'SelfPack': 1, 'SelfPick': 3, 'PackCards': '203,204'})}\n"
                )
            rt2.sync_live()
            self.assertEqual(rt2.draft_store.state.picked_cards, [201, 202])
            self.assertEqual(
                (rt2.draft_store.state.pack_number, rt2.draft_store.state.pick_number), (1, 3)
            )
            self.assertTrue(rt2.draft_store.state.has_pending_pick())

            # --- 2b. 若截断日志为事件名冲突的无 ID 碎片 -> 保守保留 B 存档且绝不退役 B ---
            live_log.write_text(
                f"[UnityCrossThreadLogger]Draft.Notify {json.dumps({'EventName': 'PremierDraft_OTHER', 'SelfPack': 1, 'SelfPick': 3, 'PackCards': '901,902'})}\n",
                encoding="utf-8",
            )
            rt3 = srv.CoachRuntime(paths=fake_paths, draft_persist_path=persist_file)
            self.assertEqual(rt3.draft_store.state.draft_id, "draft-B")
            self.assertEqual(rt3.draft_store.state.picked_cards, [201, 202])
            self.assertNotIn("draft-B", rt3.draft_store.retired_draft_ids)

    def test_25_conflicting_pack_isolation_and_multi_pick_bot_after_human(self) -> None:
        """第十五轮 审查全部 2 项集成回归：
        1. P1：同抓位 P1P2 卡包内容冲突（[202,203] vs [901,902]），以及冲突 P1P2 + 后续 P1P3 的组合日志，
           均严禁混入原存档 B，必须保守保留 B 且不退役 B！
        2. P1：磁盘存档为已完成真人轮抽 A，当前日志为已推进到 P1P2（或更后）的无 ID 快抓 ->
           正确识别为新快抓并停留在 P1P2，绝不被已完成的 A 挡住！
        """
        import json
        import tempfile
        from pathlib import Path

        from mtga_coach.config import MtgaPaths

        # --- 1. 冲突的同抓位 P1P2，以及「冲突 P1P2 + 后续 P1P3」均绝不混入原存档 B ---
        for conflict_case in ("same_slot_conflict", "conflict_p1p2_then_p1p3"):
            with tempfile.TemporaryDirectory() as td:
                td_path = Path(td)
                live_log = td_path / "Player.log"
                persist_file = td_path / "last_draft.json"
                fake_paths = MtgaPaths(
                    install_dir=td_path,
                    official_card_db=None,
                    client_loc_db=None,
                    extras_card_db=None,
                    active_log_path=live_log,
                    available_logs=(live_log,),
                )

                # 先落盘原存档 B：已抓 [201]，P1P2 卡包为 [202, 203]
                init_lines = [
                    f"[UnityCrossThreadLogger]Draft.Notify {json.dumps({'draftId': 'draft-B', 'EventName': 'PremierDraft_TRK', 'SelfPack': 1, 'SelfPick': 1, 'PackCards': '201,202'})}",
                    f"[UnityCrossThreadLogger]==> EventPlayerDraftMakePick {json.dumps({'draftId': 'draft-B', 'Pack': 1, 'Pick': 1, 'GrpIds': [201]})}",
                    f"[UnityCrossThreadLogger]Draft.Notify {json.dumps({'draftId': 'draft-B', 'EventName': 'PremierDraft_TRK', 'SelfPack': 1, 'SelfPick': 2, 'PackCards': '202,203'})}",
                ]
                live_log.write_text("\n".join(init_lines) + "\n", encoding="utf-8")
                rt1 = srv.CoachRuntime(paths=fake_paths, draft_persist_path=persist_file)
                self.assertEqual(rt1.draft_store.state.draft_id, "draft-B")
                self.assertEqual(rt1.draft_store.state.picked_cards, [201])

                # 构造冲突的无 ID 新日志
                if conflict_case == "same_slot_conflict":
                    bad_lines = [
                        f"[UnityCrossThreadLogger]Draft.Notify {json.dumps({'EventName': 'PremierDraft_TRK', 'SelfPack': 1, 'SelfPick': 2, 'PackCards': '901,902'})}",
                    ]
                else:
                    bad_lines = [
                        f"[UnityCrossThreadLogger]Draft.Notify {json.dumps({'EventName': 'PremierDraft_TRK', 'SelfPack': 1, 'SelfPick': 2, 'PackCards': '901,902'})}",
                        f"[UnityCrossThreadLogger]==> EventPlayerDraftMakePick {json.dumps({'Pack': 1, 'Pick': 2, 'GrpIds': [901]})}",
                        f"[UnityCrossThreadLogger]Draft.Notify {json.dumps({'EventName': 'PremierDraft_TRK', 'SelfPack': 1, 'SelfPick': 3, 'PackCards': '903,904'})}",
                    ]
                live_log.write_text("\n".join(bad_lines) + "\n", encoding="utf-8")

                rt2 = srv.CoachRuntime(paths=fake_paths, draft_persist_path=persist_file)
                self.assertEqual(
                    rt2.draft_store.state.draft_id, "draft-B", f"id overwritten in {conflict_case}"
                )
                self.assertEqual(
                    rt2.draft_store.state.picked_cards, [201], f"cards mixed in {conflict_case}"
                )
                self.assertEqual(
                    rt2.draft_store.state.seen_packs.get((1, 2)),
                    [202, 203],
                    f"pack overwritten in {conflict_case}",
                )
                self.assertNotIn(
                    "draft-B", rt2.draft_store.retired_draft_ids, f"B retired in {conflict_case}"
                )
                disk_saved = json.loads(persist_file.read_text(encoding="utf-8"))
                self.assertEqual(disk_saved["draft_id"], "draft-B")
                self.assertEqual(disk_saved["picked_cards"], [201])

        # --- 2. 磁盘为已完成真人轮抽 A，当前日志为已推进到 P1P2 的无 ID 快抓 -> 正常恢复快抓 P1P2 ---
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            live_log = td_path / "Player.log"
            persist_file = td_path / "last_draft.json"
            fake_paths = MtgaPaths(
                install_dir=td_path,
                official_card_db=None,
                client_loc_db=None,
                extras_card_db=None,
                active_log_path=live_log,
                available_logs=(live_log,),
            )

            persist_file.write_text(
                json.dumps(
                    {
                        "draft_id": "draft-human-A",
                        "event_name": "PremierDraft_TRK",
                        "expansion": "TRK",
                        "draft_mode": "Human",
                        "pack_number": 3,
                        "pick_number": 15,
                        "completed": True,
                        "picked_cards": [101],
                        "my_picks_by_slot": {"3,15": [101]},
                        "seen_packs": {"1,1": [101, 102], "3,15": [101]},
                    }
                ),
                encoding="utf-8",
            )

            # 当前日志包含无 ID 快抓从 P1P1 推进到 P1P2
            bot_lines = [
                f"[UnityCrossThreadLogger]BotDraft_DraftStatus {json.dumps({'EventName': 'QuickDraft_TRK', 'DraftStatus': 'PickNext', 'PackNumber': 0, 'PickNumber': 0, 'DraftPack': [301, 302], 'PickedCards': []})}",
                f"[UnityCrossThreadLogger]BotDraft_DraftStatus {json.dumps({'EventName': 'QuickDraft_TRK', 'DraftStatus': 'PickNext', 'PackNumber': 0, 'PickNumber': 1, 'DraftPack': [303, 304], 'PickedCards': [301]})}",
            ]
            live_log.write_text("\n".join(bot_lines) + "\n", encoding="utf-8")

            rt_bot = srv.CoachRuntime(paths=fake_paths, draft_persist_path=persist_file)
            self.assertTrue(rt_bot.draft_store.state.active)
            self.assertFalse(rt_bot.draft_store.state.completed)
            self.assertEqual(rt_bot.draft_store.state.draft_mode, "Bot")
            self.assertEqual(
                (rt_bot.draft_store.state.pack_number, rt_bot.draft_store.state.pick_number), (1, 2)
            )
            self.assertEqual(rt_bot.draft_store.state.pack_cards, [303, 304])
            self.assertEqual(rt_bot.draft_store.state.picked_cards, [301])
            self.assertTrue(rt_bot.draft_store.state.has_pending_pick())


if __name__ == "__main__":
    unittest.main()
