"""通用牌表分析、可选单卡注释和战术笔记回归测试。"""

import json
import multiprocessing
import os
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from unittest.mock import Mock, patch

from mtga_coach import mcp_server as srv
from mtga_coach.card_db import CardDatabase
from mtga_coach.config import MtgaPaths
from mtga_coach.overlay import resolve_badge_style
from mtga_coach.playbook import PlaybookStore, analyze_deck_auto_insights
from mtga_coach.rulings import RulingStore
from mtga_coach.state_store import MatchState


def _save_worker(path, name, barrier):
    """让多个进程从相同版本出发并发追加笔记。"""
    db = Mock()
    db.get_card.return_value = Mock(is_land=False, name_en=name)
    store = PlaybookStore(path)
    barrier.wait(timeout=20)
    store.save_playbook(name, Counter({1: 4}), db, "测试")


class TestPlaybookAndAutoInsights(unittest.TestCase):
    """用虚构牌名验证规则来源、笔记匹配和显示条件。"""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.file = self.root / "rulings.json"
        self.store = PlaybookStore(self.root / "notes.json")
        self.enterContext(patch.dict(os.environ, {"MTGA_RULINGS_PATH": str(self.file)}))
        self.cards = {}
        for i in range(1, 11):
            self.cards[i] = srv_card = Mock(
                name_en=f"Fixture {i}",
                display_name=f"测试牌{i}",
                is_land=False,
                types=("Creature",),
                subtypes=("Wizard",),
                oracle_text_en="Flying",
                abilities_en=("Flying",),
                mana_cost="{2}",
                power="1",
                toughness="1",
                type_line="Creature",
                linked_face_grp_ids=(),
                expansion="ABC",
            )
            if i == 10:
                srv_card.is_land = True
                srv_card.types = ("Land",)
                srv_card.oracle_text_en = "As this land enters, choose a creature type."
        self.db = CardDatabase(None)
        self.addCleanup(self.db.close)
        self.db.get_card = self.cards.get
        self.deck = Counter({i: 4 for i in range(1, 9)})

    def test_generic_type_coverage(self):
        match = MatchState(initial_deck=self.deck)
        self.assertEqual(analyze_deck_auto_insights(match, self.db), [])
        match.initial_deck[10] = 1
        notes = analyze_deck_auto_insights(match, self.db)
        self.assertIn("Wizard ×32", notes[0])
        self.assertIn("测试牌10", notes[0])

    def test_custom_notes_are_optional_and_scoped(self):
        runtime = srv.CoachRuntime(
            MtgaPaths(None, None, None, None, None, ()), draft_persist_path=None
        )
        self.addCleanup(runtime.card_db.close)
        runtime.card_db.get_card = self.cards.get
        runtime.playbook_store = runtime.formatter.playbook_store = self.store
        runtime.store.current_match = MatchState(initial_deck=self.deck, event_id="Standard")
        self.enterContext(patch.object(srv, "_runtime", runtime))
        self.assertNotIn("本地注释", srv.get_card_oracle([1]))
        self.file.write_text(
            json.dumps(
                {"version": 1, "cards": {"fixture 1": {"note": "专属提示", "opponent": "对手专属"}}}
            ),
            encoding="utf8",
        )
        runtime.formatter.rulings = RulingStore()
        self.assertIn("专属提示", srv.get_card_oracle([1]))
        self.assertNotIn("专属提示", srv.get_card_oracle([2]))
        self.assertIn("专属提示", srv.get_my_deck_brief())
        self.assertNotIn("对手专属", srv.get_my_deck_brief())
        self.assertIn("已保存", srv.save_deck_playbook("测试", "策略", "留牌", "连招"))
        self.assertIn("未覆盖", srv.save_deck_playbook("测试", "替换"))
        self.assertIn("连招", srv.get_my_deck_brief())
        self.assertIn("已保存", srv.save_deck_playbook("测试", "替换", overwrite=True))
        self.assertNotIn("连招", srv.get_my_deck_brief())

    def test_same_deck_reloads_only_strategy_on_game_or_match_change(self):
        """牌表未变时读取最新笔记，每小局只展示一次且不重建完整牌文。"""
        rt = srv.CoachRuntime(MtgaPaths(None, None, None, None, None, ()), draft_persist_path=None)
        self.addCleanup(rt.card_db.close)
        rt.card_db.get_card = self.cards.get
        rt.playbook_store = rt.formatter.playbook_store = self.store
        m = rt.store.current_match = MatchState(
            match_index=1, initial_deck=self.deck, best_of_three=True
        )
        self.store.save_playbook("测试", self.deck, self.db, "旧策略")
        first = rt.build_snapshot_with_oracles()
        self.assertIn("旧策略", first)
        self.assertIn("Deck Brief", first)
        self.store.save_playbook(
            "测试", self.deck, self.db, "新策略", "调度", "组合", overwrite=True
        )
        with patch.object(
            rt.formatter, "format_deck_brief", side_effect=AssertionError("重复生成整份简报")
        ):
            m.game_number = 2
            second = rt.build_snapshot_with_oracles()
            self.assertIn("新策略", second)
            self.assertIn("组合", second)
            self.assertIn("调度", second)
            self.assertNotIn("旧策略", second)
            self.assertNotIn("Deck Brief", second)
            self.assertNotIn("新策略", rt.build_snapshot_with_oracles())
            rt.store.current_match = MatchState(match_index=2, initial_deck=self.deck)
            self.assertIn("新策略", rt.build_snapshot_with_oracles())
            self.store.path.write_text("[]", encoding="utf8")
            rt.store.current_match = MatchState(match_index=3, initial_deck=self.deck)
            self.assertNotIn("新策略", rt.build_snapshot_with_oracles())

    def test_invalid_rulings(self):
        for data in [
            "{",
            "[]",
            '{"version":2,"cards":{}}',
            '{"version":1,"cards":{"Test":{"note":42}}}',
        ]:
            self.file.write_text(data, encoding="utf8")
            rules = RulingStore()
            self.assertIn("停用", rules.status)
            self.assertFalse(rules.lookup("Test").note)

    def test_legacy_playbook(self):
        self.store.path.write_text(
            '[{"name":"旧记录","core_card_names":["Fixture 1"],"key_combos":"原连招"}]',
            encoding="utf8",
        )
        self.assertEqual(self.store.find_matching(Counter({1: 1}), self.db)[0].key_combos, "原连招")
        self.store.path.write_text("{", encoding="utf8")
        with self.assertRaises(ValueError):
            self.store.save_playbook("新记录", self.deck, self.db, "说明")
        self.assertEqual(self.store.path.read_text(), "{")

    def test_playbook_fuzzy_match_after_deck_tweaks(self):
        self.store.save_playbook("测试", self.deck, self.db, "测试笔记")
        tweaked = Counter(self.deck)
        del tweaked[8]
        tweaked[9] = 2
        pb, similarity = PlaybookStore(self.store.path).find_matching(tweaked, self.db)
        self.assertEqual(pb.name, "测试")
        self.assertAlmostEqual(similarity, 28 / 34)  # 共有 28 张，合并后 34 张
        self.assertIsNone(self.store.find_matching(Counter({9: 1}), self.db))

    def test_concurrent_append_and_stale_update(self):
        ctx = multiprocessing.get_context("spawn")
        barrier = ctx.Barrier(3)
        children = [
            ctx.Process(target=_save_worker, args=(self.store.path, str(i), barrier))
            for i in range(3)
        ]
        for child in children:
            child.start()
        for child in children:
            child.join(25)
            if child.is_alive():
                child.terminate()
                child.join()
        self.assertEqual([child.exitcode for child in children], [0] * 3)
        self.assertEqual(len(self.store.list_playbooks()), 3)
        stale = PlaybookStore(self.store.path)
        self.store.save_playbook("0", self.deck, self.db, "新内容", overwrite=True)
        with self.assertRaisesRegex(ValueError, "其他客户端"):
            stale.save_playbook("0", self.deck, self.db, "过期内容", overwrite=True)

    def test_weights_and_context(self):
        self.store.save_playbook(
            "标准", Counter({1: 4, 2: 1, 10: 4}), self.db, "测试", event_id="Standard"
        )
        self.assertIsNone(self.store.find_matching(Counter({1: 1, 2: 4, 10: 4}), self.db))
        deck = Counter({1: 4, 2: 1, 10: 2})
        self.assertIsNone(self.store.find_matching(deck, self.db, event_id="Historic"))
        self.assertIsNone(self.store.find_matching(deck, self.db, commanders=[1]))
        self.assertAlmostEqual(
            self.store.find_matching(deck, self.db, event_id="StandardRanked")[1], 0.925
        )
        self.store.save_playbook("指挥官", deck, self.db, "测试", commanders=[1])
        self.assertIsNone(self.store.find_matching(deck, self.db, commanders=[2]))
        self.assertEqual(self.store.find_matching(deck, self.db, commanders=[1])[0].name, "指挥官")

    def test_overlay_badge_bilingual_resolution(self) -> None:
        # 英文标准枚举
        self.assertEqual(resolve_badge_style("PRETHINK"), ("⚡ 预思考", "#F59E0B", "PRETHINK"))
        self.assertEqual(resolve_badge_style("WIN"), ("🏆 对局结束", "#EAB308", "WIN"))
        # 中文自然标签保留原文字并匹配正确色带
        self.assertEqual(resolve_badge_style("对局结束"), ("对局结束", "#EAB308", "WIN"))
        self.assertEqual(resolve_badge_style("调度"), ("调度", "#06B6D4", "MULLIGAN"))
        self.assertEqual(resolve_badge_style("高危预警"), ("高危预警", "#EF4444", "WARNING"))
        self.assertEqual(resolve_badge_style("操作"), ("操作", "#10B981", "SUGGEST"))
        self.assertEqual(resolve_badge_style("CHAT"), ("💬 旁聊回复", "#8B5CF6", "CHAT"))
        self.assertEqual(resolve_badge_style("旁聊回复"), ("旁聊回复", "#8B5CF6", "CHAT"))


if __name__ == "__main__":
    unittest.main()
