"""用合成事件验证堆叠目标、伤害分配、施放许可和长局战报分页。"""

import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from mtga_coach import mcp_server as srv
from mtga_coach.card_db import CardDatabase, CardInfo
from mtga_coach.decision_filter import DecisionClassifier
from mtga_coach.formatter import SnapshotDeltaTracker, StateFormatter
from mtga_coach.playbook import PlaybookStore
from mtga_coach.rulings import RulingStore
from mtga_coach.state_store import MatchState, MatchStateStore, PendingDecision


def card(group: int, name: str, chinese: str, kind: str = "Creature") -> CardInfo:
    """返回不依赖本机卡库的测试牌，group、名称和类型由用例指定。"""
    return CardInfo(
        grp_id=group,
        name_en=name,
        name_zh=chinese,
        mana_cost="{1}{B}",
        types=(kind,),
        subtypes=(),
        supertypes=(),
        colors=("Black",),
        power="2" if kind == "Creature" else "",
        toughness="3" if kind == "Creature" else "",
        is_token=False,
        expansion="ABC",
        abilities_en=("Destroy target creature.",) if kind == "Instant" else (),
        ability_map_en={901: "Alternative cost {1}{B}."} if kind == "Instant" else {},
        linked_face_grp_ids=(),
    )


class TestSnapshotReview(unittest.TestCase):
    """覆盖实测暴露的输出遗漏，并隔离存档、网络和玩家信息。"""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.db = CardDatabase(None)
        self.addCleanup(self.db.close)
        self.cards = {
            101: card(101, "Test Removal", "测试去除", "Instant"),
            102: card(102, "Test Creature A", "测试生物甲"),
            103: card(103, "Test Creature B", "测试生物乙"),
            104: card(104, "Permission Vessel", "许可来源舰", "Artifact"),
        }
        self.db.get_card = self.cards.get

        def ability_text(group: int, card_name: str = "") -> str:
            """返回许可和自身施放方式的牌文，按来源替换 CARDNAME。"""
            text = {
                900: "When CARDNAME enters, you may cast the exiled card.",
                901: "Alternative cost {1}{B}.",
            }.get(group, "")
            return text.replace("CARDNAME", card_name) if card_name else text

        self.db.get_ability_text = ability_text
        self.formatter = StateFormatter(
            self.db,
            playbook_store=PlaybookStore(root / "playbooks.json"),
            rulings=RulingStore(root / "rulings.json"),
        )
        self.match = MatchState(
            match_index=1,
            match_id="synthetic-match",
            session_id=1,
            room_state="Playing",
            local_seat_id=1,
            player_names={1: "玩家", 2: "对手"},
            players={1: {"lifeTotal": 20}, 2: {"lifeTotal": 20}},
            game_state_id=10,
            turn_info={"turnNumber": 8, "phase": "Phase_Main1", "activePlayer": 2},
            zones={
                10: {"type": "ZoneType_Stack", "objectInstanceIds": [20]},
                11: {"type": "ZoneType_Battlefield", "objectInstanceIds": [30, 31]},
            },
            game_objects={
                20: {
                    "instanceId": 20,
                    "grpId": 101,
                    "controllerSeatId": 2,
                    "ownerSeatId": 2,
                    "type": "GameObjectType_Card",
                    "zoneId": 10,
                },
                30: {
                    "instanceId": 30,
                    "grpId": 102,
                    "controllerSeatId": 1,
                    "type": "GameObjectType_Card",
                    "power": 2,
                    "toughness": 3,
                },
                31: {
                    "instanceId": 31,
                    "grpId": 103,
                    "controllerSeatId": 1,
                    "type": "GameObjectType_Card",
                    "power": 4,
                    "toughness": 5,
                },
            },
        )
        self.store = MatchStateStore(self.db)
        self.store.current_match = self.match
        runtime = SimpleNamespace(store=self.store, sync_live=lambda: None)
        self.enterContext(patch.object(srv, "get_runtime", return_value=runtime))

    def targets(self, annotation_id: int, target_ids: list[int], slot: int = 1) -> None:
        """给测试堆叠对象写入指定目标槽的持久注释。"""
        self.match.persistent_annotations[annotation_id] = {
            "id": annotation_id,
            "type": ["AnnotationType_TargetSpec"],
            "affectorId": 20,
            "affectedIds": target_ids,
            "details": [{"key": "index", "valueInt32": [slot]}],
        }

    def decision(self, kind: str, payload: dict) -> str:
        """返回指定请求的公开决策文本，不调用实际客户端。"""
        decision = PendingDecision(
            seq=1,
            msg_id=1,
            game_state_id=10,
            msg_type=kind,
            system_seat_ids=[1],
            raw_message=payload,
            turn_number=8,
            phase="Phase_Main1",
            step="",
        )
        return "\n".join(self.formatter.format_decision(self.match, decision))

    def test_committed_targets_survive_full_and_delta_snapshots(self) -> None:
        self.targets(1, [30])
        full = self.formatter.format_snapshot(self.match)
        stack = full.split("### 堆叠", 1)[1].split("### 我方手牌", 1)[0]
        self.assertIn("目标: #30[我方]", stack)
        self.assertIn("测试生物甲", stack)
        tracker = SnapshotDeltaTracker()
        tracker.record_full_snapshot(self.match, self.formatter)
        self.targets(1, [31])
        self.match.game_state_id += 1
        delta = tracker.try_build_delta(self.match, self.formatter)
        self.assertIsNotNone(delta)
        stack = delta.split("### 堆叠", 1)[1].split("###", 1)[0]
        self.assertIn("目标: #31[我方]", stack)
        self.assertIn("测试生物乙", stack)
        self.assertNotIn("测试生物甲", stack)

    def test_separate_target_slots_keep_repeated_creature(self) -> None:
        self.targets(1, [30], 1)
        self.targets(2, [30], 2)
        full = self.formatter.format_snapshot(self.match)
        stack = full.split("### 堆叠", 1)[1].split("### 我方手牌", 1)[0]
        self.assertIn("槽 1:", stack)
        self.assertIn("槽 2:", stack)
        self.assertEqual(stack.count("测试生物甲"), 2)

    def test_retargeting_is_kept_even_when_actions_and_stack_objects_are_unchanged(self) -> None:
        """目标变化必须触发新建议，持久注释仅换编号时仍可过滤重复确认。"""
        decision = PendingDecision(
            seq=1,
            msg_id=1,
            game_state_id=10,
            msg_type="GREMessageType_ActionsAvailableReq",
            system_seat_ids=[1],
            raw_message={
                "actionsAvailableReq": {
                    "actions": [
                        {
                            "actionType": "ActionType_Cast",
                            "grpId": 101,
                            "instanceId": 90,
                        }
                    ]
                }
            },
            turn_number=8,
            phase="Phase_Main1",
            step="",
        )
        classifier = DecisionClassifier(self.db)
        self.targets(1, [30])
        self.assertTrue(classifier.classify(self.match, decision).keep)
        self.assertFalse(classifier.classify(self.match, decision).keep)
        self.targets(1, [31])
        self.assertTrue(classifier.classify(self.match, decision).keep)
        self.match.persistent_annotations[2] = self.match.persistent_annotations.pop(1)
        self.assertFalse(classifier.classify(self.match, decision).keep)

    def test_removed_and_unknown_targets_are_not_invented(self) -> None:
        self.targets(1, [999])
        text = self.formatter.format_snapshot(self.match)
        self.assertIn("#999（当前对象不可见）", text)
        self.match.persistent_annotations.clear()
        stack = self.formatter.format_snapshot(self.match).split("### 堆叠", 1)[1]
        self.assertNotIn("| 目标:", stack.split("### 我方手牌", 1)[0])
        self.targets(2, [])
        self.assertIn("| 目标: 无", self.formatter.format_snapshot(self.match))

    def test_damage_assignment_preserves_total_reference_and_allocation(self) -> None:
        text = self.decision(
            "GREMessageType_AssignDamageReq",
            {
                "assignDamageReq": {
                    "damageAssigners": [
                        {
                            "instanceId": 30,
                            "totalDamage": 2,
                            "assignments": [
                                {"instanceId": 31, "minDamage": 5, "assignedDamage": 2},
                                {"instanceId": 2, "minDamage": 3},
                            ],
                        }
                    ]
                },
            },
        )
        self.assertIn("可分配伤害: 2", text)
        self.assertIn("测试生物乙", text)
        self.assertIn("已分配: 2 | 引擎参考伤害: 5", text)
        self.assertIn("已分配合计: 2 / 2", text)
        self.assertIn("待分配: 0", text)
        self.assertNotIn("超出", text)

    def test_multiple_damage_sources_and_missing_details(self) -> None:
        text = self.decision(
            "GREMessageType_AssignDamageReq",
            {
                "assignDamageReq": {
                    "damageAssigners": [
                        {
                            "instanceId": 30,
                            "totalDamage": 2,
                            "assignments": [{"instanceId": 31, "assignedDamage": 1}],
                        },
                        {
                            "instanceId": 31,
                            "totalDamage": 4,
                            "assignments": [{"instanceId": 30, "assignedDamage": 4}],
                        },
                    ]
                },
            },
        )
        self.assertIn("已分配合计: 1 / 2", text)
        self.assertIn("已分配合计: 4 / 4", text)
        self.assertIn("待分配: 1", text)
        self.assertIn("日志未提供伤害分配明细", self.decision("GREMessageType_AssignDamageReq", {}))

    def test_external_cast_permission_names_its_source(self) -> None:
        self.match.game_objects[50] = {
            "type": "GameObjectType_Ability",
            "objectSourceId": 40,
        }
        self.match.instance_archive[40] = {"type": "GameObjectType_Card", "grpId": 104}
        text = self.decision(
            "GREMessageType_ActionsAvailableReq",
            {
                "actionsAvailableReq": {
                    "actions": [
                        {
                            "actionType": "ActionType_Cast",
                            "instanceId": 30,
                            "grpId": 102,
                            "abilityGrpId": 900,
                            "sourceId": 50,
                        }
                    ]
                },
            },
        )
        self.assertIn("Cast: Test Creature A", text)
        self.assertIn("施放许可来源: Permission Vessel (许可来源舰)", text)
        self.assertIn("When Permission Vessel enters", text)
        self.assertNotIn("When Test Creature A enters", text)

    def test_self_cast_mode_and_unknown_source_cycle(self) -> None:
        text = self.decision(
            "GREMessageType_ActionsAvailableReq",
            {
                "actionsAvailableReq": {
                    "actions": [
                        {
                            "actionType": "ActionType_Cast",
                            "grpId": 101,
                            "abilityGrpId": 901,
                        }
                    ]
                },
            },
        )
        self.assertIn("施放方式: Alternative cost", text)
        self.match.game_objects[50] = {"type": "GameObjectType_Ability", "objectSourceId": 51}
        self.match.game_objects[51] = {"type": "GameObjectType_Ability", "objectSourceId": 50}
        text = self.decision(
            "GREMessageType_ActionsAvailableReq",
            {
                "actionsAvailableReq": {
                    "actions": [
                        {
                            "actionType": "ActionType_Cast",
                            "grpId": 102,
                            "abilityGrpId": 900,
                            "sourceId": 50,
                        }
                    ]
                },
            },
        )
        self.assertIn("施放说明（来源未知）", text)
        self.assertNotIn("When Test Creature A enters", text)

    def test_history_pagination_has_no_silent_loss_or_duplicates(self) -> None:
        for index in range(128):
            self.match.turn_info["turnNumber"] = index // 8 + 1
            self.store._append_history(f"合成事件 {index:03d}")
        first = srv.get_match_history(last_n_turns=30)
        self.assertIn("本页 80 条", first)
        self.assertIn("更早还有 48 条", first)
        cursor = int(re.search(r"before_event=(\d+)", first).group(1))
        self.match.turn_info["turnNumber"] = 17
        self.store._append_history("分页期间新增事件")
        second = srv.get_match_history(start_turn=0, end_turn=16, before_event=cursor)
        events = re.findall(r"合成事件 (\d{3})", first + second)
        self.assertEqual(len(events), 128)
        self.assertEqual(set(events), {f"{index:03d}" for index in range(128)})
        self.assertIn("实际显示 T1～T6", second)
        self.assertNotIn("分页期间新增事件", second)

    def test_history_ids_remain_monotonic_after_retention_and_undo(self) -> None:
        self.store._append_history("第一条")
        self.store._append_history("撤回的条目")
        self.match.history.pop()
        self.store._append_history("新条目")
        self.assertEqual([entry.seq for entry in self.match.history], [1, 3])
        for index in range(510):
            self.match.turn_info["turnNumber"] = index // 10 + 1
            self.store._append_history(f"长局事件 {index}")
        self.assertEqual(len(self.match.history), 500)
        text = srv.get_match_history(start_turn=0, end_turn=60, limit=1000)
        self.assertIn("本页 200 条", text)
        self.assertIn("仅保留最近 500 条", text)
        self.assertGreater(self.match.history[0].seq, 1)

    def test_cancel_at_history_capacity_restores_evicted_event(self) -> None:
        self.match.turn_info = {"turnNumber": 1}
        self.store._append_history("最早事件")
        self.match.turn_info = {"turnNumber": 2}
        for i in range(499):
            self.store._append_history(str(i))
        before = self.match.history.copy()
        self.store._apply_game_state_message(
            {
                "type": "GameStateType_Diff",
                "gameStateId": 10,
                "update": "GameStateUpdate_Send",
                "annotations": [
                    {
                        "type": ["AnnotationType_ZoneTransfer"],
                        "affectedIds": [42],
                        "details": [{"key": "category", "valueString": ["CastSpell"]}],
                    }
                ],
            }
        )
        self.assertIn("CastSpell", self.match.history[-1].summary)
        self.store.ingest_event({"cancelActionStateId": 10})
        self.store._apply_game_state_message(
            {
                "type": "GameStateType_Diff",
                "gameStateId": 12,
                "prevGameStateId": 11,
                "gameObjects": [{"instanceId": 42, "type": "GameObjectType_Ability"}],
            }
        )
        self.assertEqual(self.match.history, before)
        self.store._append_history("真实事件")
        self.assertIn("仅保留最近 500 条", srv.get_match_history(start_turn=1, end_turn=1))

    def test_invalid_history_ranges_do_not_mutate_state(self) -> None:
        self.store._append_history("已记录事件")
        before = list(self.match.history)
        for arguments in (
            {"start_turn": -1},
            {"start_turn": 5, "end_turn": 4},
            {"before_event": 0},
        ):
            with self.subTest(arguments=arguments):
                result = srv.get_match_history(**arguments)
                self.assertTrue("无效" in result or "须大于" in result)
                self.assertEqual(self.match.history, before)


if __name__ == "__main__":
    unittest.main()
