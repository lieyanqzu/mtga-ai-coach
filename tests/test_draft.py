"""轮抓（Draft）状态机、17Lands 限制赛全系列战术全书与战斗诡计提取单元测试。"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from mtga_coach.card_db import CardDatabase
from mtga_coach.config import discover_mtga_paths
from mtga_coach.draft_store import DraftFormatter, DraftStateStore
from mtga_coach.overlay import resolve_badge_style
from mtga_coach.seventeen_lands import (
    SeventeenLandsClient,
    build_set_primer,
    estimate_mana_value,
    extract_expansion_from_event,
    format_combat_tricks_table,
)


class TestDraftAndLimited(unittest.TestCase):
    """验证轮抓事件解析、开放信号检测、极速后期抓位与 17Lands Set Primer 编译。"""

    def setUp(self) -> None:
        self.db = CardDatabase(None, None)

    def tearDown(self) -> None:
        if hasattr(self, "db"):
            self.db.close()

    def test_helpers_and_draft_badge(self) -> None:
        self.assertEqual(estimate_mana_value("{2}{U}{B}"), 4)
        self.assertEqual(estimate_mana_value("{X}{G}"), 1)
        self.assertEqual(estimate_mana_value("{4}{U/B}{U/B}"), 6)
        self.assertEqual(extract_expansion_from_event("PremierDraft_TRK_20261110"), "TRK")
        self.assertEqual(extract_expansion_from_event("QuickDraft_FRA_20261001"), "FRA")
        self.assertEqual(resolve_badge_style("DRAFT"), ("🃏 轮抓选牌", "#0EA5E9", "DRAFT"))
        self.assertEqual(resolve_badge_style("P1P3 选牌"), ("P1P3 选牌", "#0EA5E9", "DRAFT"))

    def test_human_and_bot_draft_state_machine(self) -> None:
        store = DraftStateStore(self.db, persist_path=None)

        # 模拟人抓事件流（EventJoin + Draft.Notify + MakePick）
        store.ingest_event({"InternalEventName": "PremierDraft_TRK_20261110"})
        store.ingest_event(
            {
                "draftId": "d-1001",
                "SelfPack": 1,
                "SelfPick": 1,
                "PackCards": "106578,106579,106580",
            }
        )
        self.assertTrue(store.state.active)
        self.assertEqual(store.state.expansion, "TRK")
        self.assertEqual(store.state.pack_number, 1)
        self.assertEqual(store.state.pick_number, 1)
        self.assertEqual(store.state.pack_cards, [106578, 106579, 106580])
        self.assertEqual(store.state.pick_seq, 1)

        # 玩家抓走 106580
        store.ingest_event({"Pack": 1, "Pick": 1, "GrpIds": [106580]})
        self.assertEqual(store.state.picked_cards, [106580])

        # 模拟快抓（BotDraft_DraftStatus，0-indexed PackNumber/PickNumber）
        store2 = DraftStateStore(self.db, persist_path=None)
        store2.ingest_event(
            {
                "EventName": "QuickDraft_TRK_20261201",
                "DraftStatus": "PickNext",
                "PackNumber": 0,
                "PickNumber": 8,
                "DraftPack": ["106578", "106579"],
                "PickedCards": ["106580", "106599"],
            }
        )
        self.assertTrue(store2.state.active)
        self.assertEqual(store2.state.expansion, "TRK")
        self.assertEqual(store2.state.event_format, "QuickDraft")
        self.assertEqual(store2.state.pack_number, 1)
        self.assertEqual(store2.state.pick_number, 9)
        self.assertEqual(len(store2.state.picked_cards), 2)

        # 快抓完成
        store2.ingest_event(
            {
                "EventName": "QuickDraft_TRK_20261201",
                "DraftStatus": "Complete",
                "PickedCards": ["106580", "106599", "106578"],
            }
        )
        self.assertFalse(store2.state.active)
        self.assertTrue(store2.state.completed)

    @unittest.skipUnless(os.getenv("MTGA_INTEGRATION") == "1", "需本地卡库和 17Lands")
    def test_17lands_set_primer_and_fast_late_pick(self) -> None:
        paths = discover_mtga_paths()
        if not paths.official_card_db:
            self.skipTest("未检测到本机官方卡牌库")
        self.db.close()
        self.db = CardDatabase(paths.official_card_db, paths.extras_card_db, paths.client_loc_db)
        with tempfile.TemporaryDirectory() as td:
            client = SeventeenLandsClient(self.db, cache_dir=Path(td))
            set_data = client.get_set_data("TRK", "PremierDraft")
            self.assertGreater(len(set_data.card_grp_ids), 200)

            primer = build_set_primer(set_data, self.db, mode="full", section="overview")
            self.assertIn("TRK 限制赛战术全书 [OVERVIEW]", primer)
            self.assertIn("战斗诡计", primer)
            wub = build_set_primer(set_data, self.db, mode="full", section="WUB")
            rgmcl = build_set_primer(set_data, self.db, mode="full", section="RGMCL")
            self.assertIn("白色 (W)", wub)
            self.assertIn("红色 (R)", rgmcl)

            tricks = format_combat_tricks_table(set_data, self.db, colors_filter="BR", max_cmc=4)
            self.assertIn("筛选颜色: BR", tricks)

            # 验证选牌格式化器（模拟 P1P1 -> P1P9 轮回失踪牌追踪 + 极速后期抓位）
            store = DraftStateStore(self.db, persist_path=Path(td) / "last_draft.json")
            p1p1_cards = set_data.card_grp_ids[:14]
            store.ingest_event(
                {
                    "EventName": "PremierDraft_TRK_20261110",
                    "draftId": "d-2002",
                    "SelfPack": 1,
                    "SelfPick": 1,
                    "PackCards": ",".join(str(x) for x in p1p1_cards),
                }
            )
            # 我方 P1P1 抓走第 1 张
            store.ingest_event({"Pack": 1, "Pick": 1, "GrpIds": [p1p1_cards[0]]})
            # P1P9 绕一圈回来时剩下后 6 张（中间 7 张被桌友抢走）
            p1p9_cards = p1p1_cards[8:14]
            store.ingest_event(
                {
                    "EventName": "PremierDraft_TRK_20261110",
                    "draftId": "d-2002",
                    "SelfPack": 1,
                    "SelfPick": 9,
                    "PackCards": ",".join(str(x) for x in p1p9_cards),
                }
            )
            formatter = DraftFormatter(self.db, client)
            md = formatter.format_draft_pick(store.state, primer_loaded=True)
            self.assertIn("极速后期抓位模式", md)
            self.assertIn("8人桌轮回追踪", md)
            self.assertIn("桌友抢走 7 张", md)
            # 已预热全系列 Primer 时，不再重复打印规则文本省 Token
            self.assertNotIn("规则:", md)
            self.assertIn("[D1]", md)

            # 验证跨会话持久化恢复
            store_new = DraftStateStore(self.db, persist_path=Path(td) / "last_draft.json")
            self.assertTrue(store_new.load_persisted_if_empty())
            self.assertEqual(store_new.state.expansion, "TRK")
            self.assertEqual(store_new.state.picked_cards, [p1p1_cards[0]])


if __name__ == "__main__":
    unittest.main()
