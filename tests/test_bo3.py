"""用合成的传统标准赛日志覆盖跨局换备、决策路由与复盘。"""

import json
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from mtga_coach import bo3
from mtga_coach import mcp_server as srv
from mtga_coach.config import MtgaPaths
from mtga_coach.log_parser import iter_log_events
from mtga_coach.playbook import Adjustment, BoardPlan, Matchup, PlaybookStore
from mtga_coach.state_store import HistoryEntry


def msg(kind, **data):
    """生成发给本机座位的消息。"""
    return {"type": "GREMessageType_" + kind, "systemSeatIds": [1], **data}


def deck(n=0, extra=0):
    """模拟从注册牌表累计换入 n 张，额外主牌来自备牌。"""
    return {
        "deckCards": [1] * (40 - n + extra) + [2] * 20 + [3] * n,
        "sideboardCards": [3] * (15 - n - extra) + [1] * n,
    }


def state(number, winners):
    """带累计胜负的简化盘面，队伍编号特意与座位不同。"""
    return msg(
        "GameStateMessage",
        gameStateMessage={
            "gameInfo": {
                "gameNumber": number,
                "stage": "GameStage_GameOver" if len(winners) == number else "GameStage_Play",
                "matchWinCondition": "MatchWinCondition_Best2of3",
                "results": [{"scope": "MatchScope_Game", "winningTeamId": w} for w in winners],
            },
            "turnInfo": {"turnNumber": 1, "activePlayer": 1},
            "players": [{"systemSeatNumber": 1, "teamId": 7}, {"systemSeatNumber": 2, "teamId": 8}],
        },
    )


def send(data, request=4):
    """客户端多行提交。"""
    return (
        json.dumps(
            {
                "payload": {
                    "type": "ClientMessageType_SubmitDeckResp",
                    "respId": request,
                    "submitDeckResp": {"deck": data},
                }
            },
            indent=2,
        )
        + "\n"
    )


class TestSeries(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.log = root / "Player.log"
        self.log.touch()
        self.rt = srv.CoachRuntime(
            MtgaPaths(None, None, None, None, self.log, (self.log,)), draft_persist_path=None
        )
        self.addCleanup(self.rt.card_db.close)
        self.enterContext(patch.object(srv, "_runtime", self.rt))
        self.rt.overlay = Mock()
        self.rt.overlay.pop_user_messages.return_value = []
        self.rt.overlay.is_running.return_value = True
        self.rt.playbook_store = PlaybookStore(root / "pb.json")
        self.rt.formatter.playbook_store = self.rt.playbook_store
        self.cards = {
            i: SimpleNamespace(
                name_en=f"Name {i}",
                name_zh=name,
                is_land=i == 2,
                subtypes=("Island",) if i == 2 else (),
                oracle_text_en="Counter target spell." if i == 3 else "",
            )
            for i, name in enumerate(["", "攻势", "海岛", "反击"], 0)
        }
        self.rt.card_db.get_card = self.cards.get

    def append(self, text):
        """按字节片段模拟游戏追加日志。"""
        with self.log.open("a", encoding="utf8") as stream:
            stream.write(text)
        self.rt.sync_live()

    def gre(self, *messages):
        """同批事件一次轮询。"""
        self.append(json.dumps({"greToClientEvent": {"greToClientMessages": messages}}) + "\n")

    def start(self, extra=0):
        """进入首个换备窗口。"""
        self.gre(
            msg("ConnectResp", connectResp={"deckMessage": deck(extra=extra)}),
            state(1, [7]),
            msg("SubmitDeckReq", msgId=4),
        )
        return self.rt.store.current_match

    def test_live_and_replay(self):
        m = self.start()
        text = srv.wait_for_my_decision(timeout_sec=1)
        self.assertIn("局间换备", text)
        self.assertIn("M1-D1", text)
        self.assertIn("G2 · 1–0", text)
        self.assertIn("未证实 清场", srv.set_matchup_hypothesis("控制", ["清场"], "M1-D1"))
        self.assertIn("过期", srv.validate_sideboard_plan({}, {}, "M1-D2", True))
        self.assertIn("已登记", srv.validate_sideboard_plan({"反击": 10}, {"1": 10}, "M1-D1", True))
        self.assertEqual(self.rt.overlay.push_message.call_args.kwargs["badge"], "SIDEBOARD")
        self.gre(msg("SubmitDeckReq", msgId=4))
        self.assertEqual(m.decision_seq, 1)
        m.history.append(HistoryEntry(1, "Main", "归档"))
        m.object_choices[80] = "测试"
        m.timers[90] = {}
        response = send(deck(10))
        self.append(response[:157])
        self.assertIsNone(m.submitted)
        self.append(response[157:])
        self.assertIsNone(m.pending_decision)
        self.assertEqual(m.initial_deck, m.registered_deck)
        self.assertIn("等待确认", srv.get_sideboard_brief())
        self.gre(msg("SubmitDeckConfirmation"), state(2, [7]), msg("ChooseStartingPlayerReq"))
        self.assertTrue(m.swaps[2].matched)
        self.assertEqual(m.pending_decision.seq, 2)
        self.assertEqual(m.pending_decision.game_number, 2)
        self.assertFalse(m.object_choices or m.timers)
        self.assertIn("归档", srv.get_match_history(game_number=1))
        self.assertNotIn("归档", srv.get_match_history())
        self.assertEqual(m.get_remaining_deck()[0][3], 10)
        self.assertEqual(m.registered_deck[3], 0)
        self.assertIn("与建议一致", self.rt.overlay.push_message.call_args.kwargs["action"])
        self.gre(state(2, [7, 8]), msg("SubmitDeckReq", msgId=5))
        self.assertIn("1–1", srv.get_sideboard_brief())
        self.assertIn("已登记", srv.validate_sideboard_plan({}, {}, "M1-D3", True))
        self.append(send(deck(12), 5))
        self.gre(msg("SubmitDeckConfirmation"), state(3, [7, 8]), msg("ChooseStartingPlayerReq"))
        self.assertEqual(m.swaps[3].added, Counter({3: 2}))
        self.assertFalse(m.swaps[3].matched)
        self.assertIn("与建议不同", self.rt.overlay.push_message.call_args.kwargs["action"])
        self.assertEqual(m.initial_deck[3], 12)
        self.gre(state(3, [7, 8, 7]), state(3, [7, 8, 7]))
        self.assertEqual(m.score, "2–1")
        self.assertIn("G3 胜", srv.get_match_review())
        self.assertIn("G2 负", srv.get_match_review())
        self.rt.load_replay(target_match_index=1, stop_at_decision=3)
        self.assertIn("G3 · 1–1", srv.get_sideboard_brief())
        self.assertEqual(self.rt.store.current_match.initial_deck[3], 10)
        self.assertIn("REPLAY_MODE", srv.validate_sideboard_plan({}, {}, "M1-D3", True))

    def test_unequal_and_constraints(self):
        m = self.start(extra=3)
        self.assertIn("主牌 60", srv.validate_sideboard_plan({"反击": 1}, {"攻势": 4}))
        self.assertIn("库存不足", srv.validate_sideboard_plan({"3": 13}, {"1": 16}))
        self.assertIn("超限", srv.validate_sideboard_plan({}, {"1": 4}))
        self.assertIn("U 20→19", srv.validate_sideboard_plan({}, {"海岛": 1}))
        self.assertIsNone(m.suggested)
        self.append(send(deck(extra=3)))
        self.gre(msg("SubmitDeckConfirmation"), state(2, [7]))
        self.assertFalse(m.swaps[2].added)
        self.assertEqual(m.initial_deck.total(), 63)

    def test_submission_identity_missing_or_corrupt(self):
        m = self.start()
        self.append(send(deck(12), 8))
        self.assertIsNone(m.submitted)
        self.append(send({"deckCards": [1] * 60}))
        self.gre(msg("SubmitDeckConfirmation"), state(2, [7]))
        self.assertFalse(m.swaps[2].verified)
        self.assertFalse(m.initial_deck)
        self.assertIn("未核实", srv.get_match_review())
        self.assertIn("无法核验", srv.validate_sideboard_plan({}, {}))
        self.assertEqual(m.registered_deck.total(), 60)

    def test_compact_and_early_confirmation(self):
        m = self.start()
        self.append(json.dumps(json.loads(send(deck(12)))) + "\n")
        self.gre(msg("SubmitDeckConfirmation"))
        self.assertEqual(m.swaps[2].added.total(), 12)
        self.assertIn("局间", srv.get_deck_odds())
        self.gre(state(2, [7]))
        self.assertEqual(m.initial_deck[3], 12)
        self.assertEqual(sum("submittedDeck" in ev.payload for ev in iter_log_events(self.log)), 1)

    def test_public_information(self):
        m = self.start()
        self.gre(
            msg(
                "GameStateMessage",
                gameStateMessage={
                    "zones": [
                        {"zoneId": i, "type": "ZoneType_" + zone, "objectInstanceIds": [i]}
                        for i, zone in enumerate(("Limbo", "Stack", "Hand"), 1)
                    ],
                    "gameObjects": [
                        {
                            "type": "GameObjectType_Card",
                            "ownerSeatId": 2,
                            "instanceId": i,
                            "grpId": 3 if i < 3 else 1,
                            "zoneId": i,
                            "visibility": "Visibility_Public" if i < 3 else "Visibility_Private",
                        }
                        for i in range(1, 4)
                    ],
                },
            )
        )
        self.assertEqual(m.peak_revealed, Counter({3: 1}))
        self.append(send(deck()))
        self.gre(msg("SubmitDeckConfirmation"), state(2, [7]))
        m.peak_revealed[3] = 1
        m.peak_revealed[2] = 2
        text = bo3.intel(m, self.rt.card_db)
        self.assertIn("反击×1", text)
        self.assertNotIn("攻势", text)
        self.assertIn("首次见到（不代表必为备牌） 海岛×2", text)

    def test_structured_playbook(self):
        m = self.start()
        self.append(send(deck(10)))
        self.gre(msg("SubmitDeckConfirmation"), state(2, [7, 8]), msg("SubmitDeckReq", msgId=5))
        matchup = Matchup(
            "控制",
            on_play=BoardPlan(sideboard_in={"反击": 12}, sideboard_out={"攻势": 12}),
            on_draw=BoardPlan(),
            adjustments=[Adjustment(trigger="清场", sideboard_in={"反击": 1})],
            games_played=3,
            games_won=2,
        )
        self.assertIn("已保存", srv.save_deck_playbook("测试", "策略", matchups=[matchup]))
        pb = self.rt.playbook_store.list_playbooks()[0]
        self.assertEqual(pb.spell_counts, {"Name 1": 40})
        self.assertEqual(pb.matchups, [matchup])
        self.assertIn("先手 换入 反击×2", srv.get_sideboard_brief())
        self.assertIn("不叠加） 换入 反击×3", srv.get_sideboard_brief())
        self.assertIn("后手 换入 攻势×10", srv.get_sideboard_brief())
        self.assertIn("清场", srv.list_deck_playbooks())
        srv.save_deck_playbook("测试", "更新", overwrite=True)
        self.assertEqual(self.rt.playbook_store.list_playbooks()[0].matchups, [matchup])
        self.assertEqual(m.initial_deck[3], 10)
        with self.assertRaises(ValueError):
            Matchup("控制", games_played=1, games_won=2)

    def test_missing_window_and_bo1_isolation(self):
        """换备日志丢失时停用旧概率，新比赛不继承分数或对手信息。"""
        self.gre(msg("ConnectResp", connectResp={"deckMessage": deck()}), state(1, [7]))
        self.gre(state(2, [7]))
        m = self.rt.store.current_match
        self.assertFalse(m.initial_deck)
        self.assertFalse(m.swaps[2].verified)
        m.matchup = "旧情报"
        self.append(
            json.dumps(
                {
                    "matchGameRoomStateChangedEvent": {
                        "gameRoomInfo": {
                            "stateType": "MatchGameRoomStateType_MatchCompleted",
                            "finalMatchResult": {
                                "resultList": [{"scope": "MatchScope_Match", "winningTeamId": 7}]
                            },
                        }
                    }
                }
            )
            + "\n"
        )
        bo1 = state(1, [])
        bo1["gameStateMessage"]["gameInfo"]["matchWinCondition"] = (
            "MatchWinCondition_SingleElimination"
        )
        self.gre(msg("ConnectResp", connectResp={"deckMessage": deck()}), bo1)
        current = self.rt.store.current_match
        self.assertFalse(current.best_of_three or current.matchup or current.results)
        self.assertNotEqual(m.game_key, current.game_key)
        self.assertIn("未检测到", srv.get_sideboard_brief())
        self.assertIn("旧情报", srv.get_match_review(match_index=1))

    def test_draw_repeat_and_custom_constraints(self):
        """平局不增加胜场，赛事约束覆盖构筑默认值。"""
        m = self.start()
        m.update_results(
            [
                {"scope": "MatchScope_Game", "result": "ResultType_Draw"},
                {"scope": "MatchScope_Game", "winningTeamId": 8},
            ]
        )
        self.assertEqual(m.score, "0–1")
        m.game_info["deckConstraintInfo"] = {
            "minDeckSize": 59,
            "maxDeckSize": 60,
            "maxSideboardSize": 16,
        }
        self.assertIn("核验通过", srv.validate_sideboard_plan({}, {"攻势": 1}))
        self.assertIn("超限", srv.validate_sideboard_plan({"反击": 1}, {}))
        self.assertIn("不通过", srv.validate_sideboard_plan({"反击": 0}, {}))

    def test_confirmation_and_submitted_deck_are_both_required(self):
        """客户端响应不能提前覆盖本局牌表，服务端确认缺失时明确降级。"""
        m = self.start()
        self.append(send(deck(12)))
        self.gre(state(2, [7]))
        self.assertFalse(m.initial_deck)
        self.assertFalse(m.swaps[2].verified)
        self.assertEqual(m.games[1].main, m.registered_deck)
        self.assertIn("未核实", srv.get_sideboard_brief())
