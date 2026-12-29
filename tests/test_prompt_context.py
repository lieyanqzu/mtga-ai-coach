"""离线验证跨系列、跨套牌和跨赛制的提示词边界。"""

import tempfile
import time
import unittest
from collections import Counter
from pathlib import Path
from unittest.mock import Mock, patch

from mtga_coach import mcp_server as srv
from mtga_coach.card_db import CardInfo
from mtga_coach.config import MtgaPaths
from mtga_coach.draft_store import DraftState
from mtga_coach.instructions import COACH_INSTRUCTIONS
from mtga_coach.rulings import RulingStore
from mtga_coach.seventeen_lands import compute_format_dna_lines
from mtga_coach.state_store import MatchState


def card(gid, name, color="Blue", text="Draw a card.", kind="Instant"):
    """构造仅含所需属性的测试牌，避免依赖某一版本的本地卡库。"""
    return CardInfo(
        grp_id=gid,
        name_en=name,
        name_zh="",
        mana_cost="{1}",
        types=(kind,),
        subtypes=(),
        supertypes=(),
        colors=(color,),
        power="",
        toughness="",
        is_token=False,
        expansion="ABC",
        abilities_en=(text,),
        ability_map_en={},
        linked_face_grp_ids=(),
    )


class TestPromptContext(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        paths = MtgaPaths(None, None, None, None, None, ())
        self.rt = srv.CoachRuntime(paths, draft_persist_path=None)
        self.addCleanup(self.rt.card_db.close)
        self.rt.playbook_store.path = Path(temp.name) / "notes.json"
        self.rt.formatter.rulings = RulingStore(Path(temp.name) / "rulings.json")
        self.rt.overlay = Mock()
        self.rt.overlay.is_running.return_value = False
        self.cards = {
            1: card(1, "Blue", text="Draw a card. " * 10 + "Then discard a card."),
            2: card(2, "Red", "Red"),
            3: card(3, "Green", "Green"),
            4: card(4, "White", "White"),
            5: card(5, "Test Enchantment", "White", "Exile all graveyards.", "Enchantment"),
        }
        self.rt.card_db.get_card = self.cards.get
        self.client = self.rt.seventeen_lands
        self.client.cache_dir = Path(temp.name)
        self.stats = self.client._build_set_limited_data(
            "ABC",
            "PremierDraft",
            "cache",
            [
                {
                    "mtga_id": gid,
                    "ever_drawn_win_rate": 0.56,
                    "avg_seen": 1.5,
                    "ever_drawn_game_count": 500,
                }
                for gid in self.cards
            ],
            [
                {"color_name": "All Decks", "is_summary": True, "games": 1000, "wins": 500},
                {"color_name": "Mono-color", "is_summary": True, "games": 820, "wins": 410},
            ],
        )
        self.client.get_set_data = Mock(return_value=self.stats)
        self.client.get_cached_set_data = Mock(return_value=self.stats)
        self.enterContext(patch.object(srv, "_runtime", self.rt))

    def test_shared_guidance_and_tool_descriptions(self):
        public = "\n".join(
            [
                COACH_INSTRUCTIONS,
                srv.start_live_coach(),
                srv.start_draft_coach(),
                srv.review_match_replay(),
                srv.push_and_wait.__doc__,
                srv.push_coach_message.__doc__,
                srv.save_deck_playbook.__doc__,
            ]
        )
        for fixed in (
            "TRK",
            "终礼使者",
            "灵魂洞窟",
            "苏勒台",
            "蜘蛛侠",
            "60 张",
            "23 张",
            "17 张",
            "70% Token",
        ):
            self.assertNotIn(fixed, public)
        self.assertIn("战后", public)
        self.assertIn("自动等待下一局", public)
        self.assertEqual(
            srv.start_draft_coach("", "QuickDraft").count("event_format='QuickDraft'"), 3
        )

    def test_deck_size_and_opponent_control(self):
        m = MatchState(initial_deck=Counter({1: 36, 5: 4}), event_id="Standard", local_seat_id=1)
        brief, _, _ = self.rt.formatter.format_deck_brief(m)
        self.assertIn("主牌 40 张", brief)
        self.assertNotIn("限制赛参考", brief)
        self.assertNotIn("仅对手可见", brief)
        m.zones[10] = {"type": "ZoneType_Battlefield", "objectInstanceIds": [9]}
        m.game_objects[9] = {"grpId": 5, "controllerSeatId": 1}
        self.assertFalse(self.rt.formatter._opponent_warnings(m))
        m.game_objects[9]["controllerSeatId"] = 2
        self.assertFalse(self.rt.formatter._opponent_warnings(m))
        path = self.rt.formatter.rulings.path
        path.write_text(
            '{"version":1,"cards":{"Test Enchantment":{"opponent":"仅对手可见"}}}', encoding="utf8"
        )
        self.rt.formatter.rulings = RulingStore(path)
        self.assertIn("仅对手可见", self.rt.formatter._opponent_warnings(m)[0])
        m.game_objects[9]["controllerSeatId"] = 1
        self.assertFalse(self.rt.formatter._opponent_warnings(m))
        self.assertNotIn("仅对手可见", self.rt.formatter.format_deck_brief(m)[0])

    def test_missing_combo_and_changed_commander(self):
        m = self.rt.store.current_match
        m.initial_deck = Counter({1: 4, 2: 4, 3: 4, 4: 4})
        self.rt.playbook_store.save_playbook(
            "测试", m.initial_deck, self.rt.card_db, "保留互动", key_combos="旧组合"
        )
        del m.initial_deck[4]
        text = self.rt.build_deck_brief()
        self.assertIn("保留互动", text)
        self.assertNotIn("旧组合", text)
        self.assertIn("未确认的牌", text)
        before = self.rt._current_deck_fingerprint()
        m.commanders = [5]
        self.assertNotEqual(self.rt._current_deck_fingerprint(), before)

    def test_power_cube_preparation_and_picks(self):
        """预热只读概览，混合牌池逐抓展示牌文，零费加速与一费区分。"""
        from dataclasses import replace

        self.cards[1] = replace(self.cards[1], mana_cost="{0}")
        self.stats.expansion = "POWERCUBE"
        self.assertEqual(srv.start_draft_coach("Powered Cube").count("prepare_draft_set("), 1)
        self.assertIn("Power Cube", srv.prepare_draft_set("PowerCube"))
        self.assertTrue(self.client.get_set_data.call_args.kwargs["force_refresh"])
        self.assertFalse(self.rt.loaded_draft_oracle_grps)
        store = self.rt.draft_store
        pack = dict(draftId="cube", SelfPack=1, SelfPick=1, PackCards=[1, 2, 3, 4, 5])
        store.ingest_event(pack)
        self.assertEqual(store.state.expansion, "POWERCUBE")
        view = srv.get_draft_state()
        self.assertIn("DraftToken:", view)
        self.assertIn("Exile all graveyards.", view)
        self.assertNotIn("尚未加载", view)
        store.ingest_event(dict(Pack=1, Pick=1, GrpId=1))
        store.ingest_event(dict(pack, SelfPick=2, PackCards=[2, 3]))
        self.assertIn("0费:1", srv.get_draft_state())
        self.assertIn("一次性爆发", srv.get_draft_deck_build_view())
        store.ingest_event(dict(pack, draftId="other", EventName="PremierDraft_ABC"))
        self.assertEqual(store.state.expansion, "ABC")
        self.assertEqual(
            self.rt.formatter.infer_limited_expansion(MatchState(event_id="TradDraft_PowerCube")),
            ("POWERCUBE", "TradDraft"),
        )

    def test_power_cube_offline(self):
        """统计不可用时仍可按本地牌文选牌，不覆盖其他明确系列。"""
        self.stats.card_grp_ids = []
        self.client.get_cached_set_data.return_value = None
        self.assertIn("本地卡牌库", srv.prepare_draft_set("Cube - Powered"))
        store = self.rt.draft_store
        store.ingest_event(
            dict(
                draftId="cube", SelfPack=1, SelfPick=1, PackCards=[1], EventName="PremierDraft_Cube"
            )
        )
        with patch.object(self.rt.draft_formatter, "_trigger_bg_17lands_fetch"):
            self.assertIn("Then discard a card.", srv.get_draft_state())
        self.assertEqual(store.state.expansion, "POWERCUBE")
        self.assertIn("支持", srv.prepare_draft_set("PowerCube", "QuickDraft"))

    def test_current_match_overrides_old_draft(self):
        self.rt.draft_store.state = DraftState(expansion="OLD", completed=True)
        self.rt.store.current_match = MatchState(
            room_state="Playing", event_id="QuickDraft_ABC_2026"
        )
        result = srv.get_set_combat_tricks()
        self.client.get_set_data.assert_called_once_with("ABC", event_format="QuickDraft")
        self.assertIn("数据赛制 PremierDraft", result)
        self.rt.store.current_match.event_id = "Standard"
        self.assertIn("未能确定", srv.get_set_combat_tricks())
        self.client.get_set_data.assert_called_once()

    def test_primer_sections_and_truncated_rules(self):
        srv.prepare_draft_set("ABC", section="overview")
        srv.prepare_draft_set("ABC", section="WUB")
        self.assertIn("回退", srv.prepare_draft_set("ABC", "QuickDraft", section="RGMCL"))
        self.assertFalse(self.rt.loaded_primer_expansions)
        srv.prepare_draft_set("ABC", section="RGMCL")
        self.assertEqual(self.rt.loaded_primer_expansions, {("ABC", "PremierDraft")})
        self.assertNotIn(1, self.rt.loaded_draft_oracle_grps)
        self.rt.draft_store.state = DraftState(
            active=True, pick_seq=1, expansion="ABC", pack_cards=[1], pack_number=1, pick_number=1
        )
        self.assertIn("Then discard a card.", srv.get_draft_state())

    def test_quick_draft_and_pick_two_dont_assume_eight_seat_wheel(self):
        state = DraftState(
            active=True,
            pick_seq=1,
            expansion="ABC",
            pack_number=1,
            pick_number=9,
            pack_cards=[1, 2],
            seen_packs={(1, 1): list(range(1, 11))},
            my_picks_by_slot={(1, 1): [10]},
        )
        for mode, fmt, hint in [
            ("Bot", "QuickDraft", "机器人轮抓"),
            ("Human", "PickTwoDraft", "双选模式"),
        ]:
            state.draft_mode, state.event_format = mode, fmt
            text = self.rt.draft_formatter.format_draft_pick(state)
            self.assertIn(hint, text)
            self.assertNotIn("8人桌", text)
            self.assertNotIn("晚于平均抓位", text)
            if mode == "Bot":
                self.assertNotIn("极速后期", text)
        state.event_format = "PremierDraft"
        state.my_picks_by_slot.clear()
        self.assertNotIn("8人桌", self.rt.draft_formatter.format_draft_pick(state))

    def test_multiple_colors_and_variable_land_count(self):
        state = DraftState(
            active=True,
            pick_seq=1,
            expansion="ABC",
            pack_number=1,
            pick_number=5,
            picked_cards=[1, 1, 2, 2, 3, 3],
            pack_cards=[3, 4],
        )
        text = self.rt.draft_formatter.format_draft_pick(state)
        self.assertNotIn("偏色(备牌)", text)
        self.assertIn("需评估色源", text)
        self.assertIn("尚未确认", self.rt.draft_formatter.format_deck_build_view(state))
        state.completed = True
        text = self.rt.draft_formatter.format_deck_build_view(state)
        self.assertNotIn("17 张地牌", text)
        summary = "\n".join(compute_format_dna_lines(self.stats, self.rt.card_db))
        self.assertIn("单色 82.0%", summary)
        self.assertNotIn("双色为主", summary)

    def test_small_sample_and_expired_fallback(self):
        data = self.client._build_set_limited_data(
            "ABC",
            "PremierDraft",
            "cache",
            [
                {"mtga_id": 1, "ever_drawn_win_rate": 1.0, "ever_drawn_game_count": 2},
                {"mtga_id": 2, "ever_drawn_win_rate": 0.59, "ever_drawn_game_count": 3000},
            ],
            [],
        )
        data.fetched_at = time.time() - 86400
        self.client.get_cached_set_data.return_value = data
        state = DraftState(
            active=True,
            pick_seq=1,
            expansion="ABC",
            event_format="QuickDraft",
            pack_number=1,
            pick_number=5,
            pack_cards=[1, 2],
        )
        with patch.object(self.rt.draft_formatter, "_trigger_bg_17lands_fetch") as fetch:
            view = self.rt.draft_formatter.format_draft_pick(state)
        fetch.assert_called_once_with("ABC", "QuickDraft")
        self.assertIn("已过期", view)
        self.assertIn("跨赛制借用", view)
        self.assertIn("UTC", view)
        self.assertLess(view.index("59.0%"), view.index("100.0%"))
        self.assertIn("100.0%(2局)", view)
        self.assertNotIn("晚于平均抓位", view)
        data.source = "sqlite_fallback"
        self.assertIn("仅本地卡库", data.describe_source())

    def test_restricted_mana_source(self):
        self.cards[7] = card(
            7,
            "Test Land",
            text="{T}: Add one mana of any color. Spend this mana only to cast a creature spell.",
            kind="Land",
        )
        colors = self.rt.formatter._infer_land_colors(MatchState(), {"grpId": 7})
        self.assertFalse(colors.intersection("WUBRG"))
