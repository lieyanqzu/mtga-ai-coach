"""轮抓（Draft）状态机、17Lands 限制赛全系列战术全书与战斗诡计提取单元测试。"""

from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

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
    infer_format_from_event,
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

    def test_power_cube_identity_and_recovery(self):
        """跨系列卡包使用活动标识，存档恢复后保留 BO3 赛制。"""
        for event, fmt in (
            ("PremierDraft_Cube_Powered_202612", "PremierDraft"),
            ("TradDraft_PoweredCube_202612", "TradDraft"),
            ("ArenaDirect_Draft_PowerCube", "ArenaDirect_Draft"),
        ):
            self.assertEqual(extract_expansion_from_event(event), "POWERCUBE")
            self.assertEqual(infer_format_from_event(event), fmt)
        for name in ("PremierDraft_Cube", "PremierDraft_PlanarCube", "PremierDraft_ABC"):
            self.assertNotEqual(extract_expansion_from_event(name), "POWERCUBE")
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "draft.json"
            store = DraftStateStore(self.db, path)
            first = dict(draftId="cube", SelfPack=1, SelfPick=1, PackCards="1,2,3")
            store.ingest_event(first)
            store.ingest_event(dict(first, eventName="TradDraft_PoweredCube"))
            self.assertEqual(store.state.pick_seq, 1)
            store.ingest_event(dict(Pack=1, Pick=1, GrpId=1))
            store = DraftStateStore(self.db, path)
            store.bootstrap_from_log_events([dict(first, SelfPack=3, SelfPick=15, PackCards="3")])
            self.assertEqual(
                (store.state.expansion, store.state.event_format), ("POWERCUBE", "TradDraft")
            )
            store.ingest_event(dict(Pack=3, Pick=15, GrpId=3))
            self.assertTrue(store.state.completed)
            self.assertEqual(store.state.picked_cards, [1, 3])
            store.ingest_event({"InternalEventName": "PremierDraft_ABC"})
            self.assertEqual(store.state.expansion, "POWERCUBE")
            store.ingest_event(dict(first, draftId="normal"))
            self.assertEqual(store.state.expansion, "ABC")

    def test_cube_dedicated_data_and_cache(self):
        """统计和色组查询均使用 17Lands 正式名称，缓存仅用安全键。"""
        with tempfile.TemporaryDirectory() as td:
            client = SeventeenLandsClient(self.db, Path(td))
            rows = [dict(mtga_id=10, name="Example", avg_pick=1.2, ever_drawn_game_count=500)]
            with (
                patch.object(
                    client,
                    "_get_filters",
                    return_value={"start_dates": {"Cube - Powered": "2026-01-12"}},
                ),
                patch.object(
                    client,
                    "_http_get_json",
                    side_effect=[rows, [{"games": 60, "wins": 30, "short_name": "UB"}]],
                ) as get,
            ):
                data = client.get_set_data("Power Cube", "TradDraft")
                self.assertEqual(len(get.call_args_list), 2)
                for call in get.call_args_list:
                    query = parse_qs(urlparse(call.args[0]).query)
                    self.assertEqual(query["expansion"], ["Cube - Powered"])
                    self.assertEqual(query["event_type"], ["TradDraft"])
                    self.assertEqual(query["time_period"], ["LATEST_EVENT"])
                    self.assertNotIn("start_date", query)
                    self.assertNotIn("end_date", query)
                self.assertEqual(data.color_pairs, [("UB", 0.5, 60)])
                self.assertIn("最近一期", data.describe_source())
            self.assertIn("Example", build_set_primer(data, self.db, section="overview"))
            other = SeventeenLandsClient(self.db, Path(td))
            self.assertEqual(
                other.get_cached_set_data("Cube - Powered", "TradDraft").card_grp_ids, [10]
            )
            self.assertIsNone(other.get_cached_set_data("Cube", "TradDraft"))
            with self.assertRaises(ValueError):
                client.get_cached_set_data("../Power Cube")

    def test_cube_only_uses_latest_event_of_requested_format(self):
        """旧版全期缓存、错标的缓存、其他赛制和过期快照均不可混用。"""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            old = {
                "expansion": "POWERCUBE",
                "format": "PremierDraft",
                "time_period": "ALL_TIME",
                "cards": [{"mtga_id": 42}],
            }
            for suffix in ("", "_v2", "_LATEST_EVENT"):
                (root / f"POWERCUBE_PremierDraft{suffix}.json").write_text(
                    json.dumps(old), encoding="utf8"
                )
            client = SeventeenLandsClient(self.db, root)
            self.assertIsNone(client.get_cached_set_data("Power Cube"))
            with patch.object(client, "_http_get_json", side_effect=[[{"mtga_id": 99}], [], []]):
                data = client.get_set_data("PowerCube")
            self.assertEqual(data.card_grp_ids, [99])
            self.assertIsNone(client.get_cached_set_data("PowerCube", "TradDraft"))
            with patch.object(client, "_http_get_json", return_value=[]) as fetch:
                self.assertFalse(client.get_set_data("PowerCube", "TradDraft").card_grp_ids)
                fetch.assert_called_once()
            with patch("mtga_coach.seventeen_lands.time.time", return_value=time.time() + 301):
                self.assertTrue(data.stale)
                self.assertIsNone(client.get_cached_set_data("PowerCube", allow_stale=True))
            with patch.object(client, "_http_get_json", side_effect=TimeoutError):
                self.assertFalse(client.get_set_data("PowerCube", force_refresh=True).card_grp_ids)
                self.assertIsNone(client.get_cached_set_data("PowerCube"))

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
