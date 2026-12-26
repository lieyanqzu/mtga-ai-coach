"""使用合成日志验证日志轮转、回放定位、缓存隔离和本地通信。"""

import json
import multiprocessing
import queue
import sqlite3
import tempfile
import time
import unittest
from collections import Counter
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import Mock, patch

from mtga_coach import mcp_server as srv
from mtga_coach.card_db import CardDatabase
from mtga_coach.config import MtgaPaths
from mtga_coach.log_parser import IncrementalLogTailer, iter_log_events
from mtga_coach.obs_source import ObsSource
from mtga_coach.overlay import CoachOverlayApp, OverlayClient
from mtga_coach.seventeen_lands import CACHE_TTL_SECONDS, SeventeenLandsClient
from mtga_coach.state_store import MatchState
from mtga_coach.storage import write_json_atomic


def room(match_id, status="Playing"):
    """生成指定对局的房间状态消息。"""
    return {
        "matchGameRoomStateChangedEvent": {
            "gameRoomInfo": {
                "gameRoomConfig": {"matchId": match_id},
                "stateType": "MatchGameRoomStateType_" + status,
            }
        }
    }


def gre(*types):
    """封装同一行下发的一批 GRE 消息。"""
    return {
        "greToClientEvent": {
            "greToClientMessages": [
                {"type": "GREMessageType_" + t, "systemSeatIds": [1]} for t in types
            ]
        }
    }


def _draft_writer(path, ready, advanced):
    """模拟先读到旧抓位、后保存的另一个客户端。"""
    ds = srv.DraftStateStore(CardDatabase(None), persist_path=path)
    if not ds.load_persisted_if_empty():
        raise RuntimeError("未加载初始牌池")
    ready.set()
    if not advanced.wait(15):
        raise TimeoutError("未收到推进信号")
    ds.save_persisted_state()
    if not ds.persist_warning:
        raise AssertionError("没有拦截过期写入")


class TestRuntimeIO(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / "Player.log"
        self.paths = MtgaPaths(None, None, None, None, self.path, (self.path,))

    def write_events(self, *events):
        self.path.write_text("".join(json.dumps(ev) + "\n" for ev in events), encoding="utf-8")

    def runtime(self):
        runtime = srv.CoachRuntime(self.paths, draft_persist_path=None)
        self.addCleanup(runtime.card_db.close)
        runtime.overlay = Mock()
        runtime.overlay.is_running.return_value = False
        return runtime

    def test_live_refresh_rebinds_database_and_preserves_state_on_error(self):
        self.write_events()
        rt = self.runtime()
        path = self.root / "cards.mtga"
        conn = sqlite3.connect(path)
        conn.executescript("""
            CREATE TABLE Enums(Type, Value, LocId);
            CREATE TABLE Localizations_enUS(LocId, Loc, Formatted);
            CREATE TABLE Prompts(Id, LocId);
            INSERT INTO Prompts VALUES (7, 1);
            INSERT INTO Localizations_enUS VALUES (1, '新卡库', 1);
        """)
        conn.close()
        paths = MtgaPaths(None, path, None, None, self.path, (self.path,))
        with patch.object(srv, "discover_mtga_paths", return_value=paths):
            self.assertIn("已切换", rt.switch_to_live())
        db = rt.card_db
        self.addCleanup(db.close)
        self.assertEqual(db.get_prompt_text(7), "新卡库")
        for component in (
            rt.store,
            rt.draft_store,
            rt.formatter,
            rt.classifier,
            rt.draft_formatter,
            rt.seventeen_lands,
        ):
            self.assertIs(component.card_db, db)
        missing = MtgaPaths(None, self.root / "missing", None, None, self.path, (self.path,))
        with patch.object(srv, "discover_mtga_paths", return_value=missing):
            self.assertIn("失败", rt.switch_to_live())
        self.assertIs(rt.paths, paths)
        self.assertIs(rt.card_db, db)
        self.assertEqual(db.get_prompt_text(7), "新卡库")

    def test_split_utf8_crlf_and_rewrite(self):
        tailer = IncrementalLogTailer(self.path)
        data = '{"InternalEventName":"中文"}'.encode()
        boundary = data.index("中".encode()) + 1
        self.path.write_bytes(data[:boundary])
        self.assertEqual(tailer.poll(), (False, []))
        with self.path.open("ab") as stream:
            stream.write(data[boundary:] + b"\r")
        tailer.poll()
        with self.path.open("ab") as stream:
            stream.write(b'\n{"Pack":1,"Pick":1,"GrpId":42}\n')
        reset, events = tailer.poll()
        self.assertFalse(reset)
        self.assertEqual(events[0].payload["InternalEventName"], "中文")
        self.assertEqual(events[1].line_number, 2)
        self.write_events({"InternalEventName": "X" * 100})
        reset, events = tailer.poll()
        self.assertTrue(reset)
        self.assertEqual(events[0].line_number, 1)
        self.assertEqual(tailer.poll(), (False, []))

    def test_invalid_explicit_log_does_not_read_another_file(self):
        logs = self.root / "MTGA_Data" / "Logs" / "Logs"
        logs.mkdir(parents=True)
        (logs / "UTC_Log1.log").touch()
        paths = srv.discover_mtga_paths(self.root, self.root / "missing.log")
        self.assertIsNone(paths.active_log_path)

    def test_bare_receipt_and_duplicate(self):
        receipt = {"Pack": 1, "Pick": 1, "GrpIds": [101]}
        self.write_events(
            {"draftId": "test", "SelfPack": 1, "SelfPick": 1, "PackCards": "101,102"},
            receipt,
            receipt,
        )
        rt = self.runtime()
        self.assertEqual(rt.draft_store.state.picked_cards, [101])
        self.assertFalse(rt.draft_store.state.has_pending_pick())

    def test_quick_draft_incomplete_pool_and_same_pack_correction(self):
        self.write_events()
        store = self.runtime().draft_store
        first = {
            "DraftId": "Q1",
            "DraftStatus": "PickNext",
            "PackNumber": 0,
            "PickNumber": 2,
            "DraftPack": [201, 202],
            "PickedCards": [101, 101],
        }
        store.ingest_event(first)
        next_pack = {
            "DraftId": "Q1",
            "DraftStatus": "PickNext",
            "PackNumber": 0,
            "PickNumber": 3,
            "DraftPack": [301, 302],
        }
        store.ingest_event(next_pack)
        self.assertEqual(store.state.picked_cards, [101, 101])
        seq = store.state.pick_seq
        store.ingest_event({**next_pack, "PickedCards": [101, 101, 201]})
        self.assertEqual(store.state.picked_cards, [101, 101, 201])
        self.assertEqual(store.state.pick_seq, seq)
        store.ingest_event({**next_pack, "PickNumber": 4, "PickedCards": [101, 201, 301]})
        self.assertEqual(store.state.picked_cards, [101, 101, 201])
        store.ingest_event({"DraftId": "Q1", "DraftStatus": "Complete", "PickedCards": [101]})
        self.assertFalse(store.state.completed)
        store.ingest_event({**next_pack, "DraftId": "Q2", "PickNumber": 0, "PickedCards": []})
        self.assertEqual(store.state.picked_cards, [])

    def test_match_identity_and_late_completion(self):
        self.write_events(
            gre("ConnectResp"),
            room("A"),
            room("A", "MatchCompleted"),
            gre("ConnectResp"),
            room("B"),
            gre("MulliganReq"),
            room("A", "MatchCompleted"),
        )
        rt = self.runtime()
        self.assertEqual([m.match_index for m in rt.store.list_matches()], [1, 2])
        self.assertEqual(rt.store.current_match.room_state, "Playing")
        self.assertEqual(rt.store.current_match.pending_decision.seq, 1)
        self.assertEqual(rt.store.completed_matches[0].gre_message_count, 1)

    def test_replay_exact_match_decision_and_failure_isolation(self):
        self.write_events(
            room("A"),
            gre("MulliganReq", "ActionsAvailableReq"),
            room("A", "MatchCompleted"),
            room("B"),
            gre("MulliganReq"),
        )
        rt = self.runtime()
        rt.load_replay(target_match_index=1)
        self.assertEqual(rt.store.current_match.match_id, "A")
        self.assertEqual(rt.store.current_match.decision_seq, 2)
        rt.load_replay(target_match_index=1, stop_at_decision=1)
        old = rt.store
        self.assertEqual(old.current_match.pending_decision.seq, 1)
        self.assertIn("未找到", rt.load_replay(target_match_index=1, stop_at_decision=3))
        self.assertIn("未找到", rt.load_replay(target_match_index=3))
        self.assertIs(rt.store, old)
        self.assertTrue(rt.replay_mode)

    def test_old_live_token_cannot_reach_overlay(self):
        self.write_events(room("A"), gre("MulliganReq"))
        rt = self.runtime()
        self.assertIn("Token: M1-D1", rt.build_snapshot_with_oracles())
        rt.load_replay(target_match_index=1, stop_at_decision=1)
        self.assertIn("Token: M2-D1", rt.build_snapshot_with_oracles())
        with patch.object(srv, "_runtime", rt):
            result = srv.push_and_wait("旧操作", decision_token="M1-D1", badge="PRETHINK")
        self.assertIn("STALE_DECISION", result)
        rt.overlay.push_message.assert_not_called()
        with patch.object(srv, "discover_mtga_paths", return_value=self.paths):
            rt.switch_to_live()
        self.assertIn("Token: M3-D1", rt.build_snapshot_with_oracles())

    def test_late_match_id_keeps_same_decision(self):
        self.write_events(gre("ConnectResp", "MulliganReq"))
        rt = self.runtime()
        rt.overlay.pop_user_messages.return_value = []
        with patch.object(srv, "_runtime", rt):
            self.assertIn("M1-D1", srv.wait_for_my_decision(timeout_sec=1))
            rt.store.ingest_event(room("A"))
            with patch.object(srv, "_wait_for_next_event", return_value=""):
                result = srv.push_and_wait("留牌", decision_token="M1-D1")
        self.assertNotIn("STALE_DECISION", result)
        rt.overlay.push_message.assert_called_once()

    def test_push_handoff_keeps_new_mulligan(self):
        self.write_events(room("A"), gre("MulliganReq"))
        rt = self.runtime()
        rt.overlay.pop_user_messages.return_value = []

        def switch(**kwargs):
            rt.store.ingest_event(room("B"))
            rt.store.ingest_event(gre("MulliganReq"))
            return True

        rt.overlay.push_message.side_effect = switch
        with patch.object(srv, "_runtime", rt):
            result = srv.push_and_wait("留牌", decision_token="M1-D1", timeout_sec=1)
        self.assertIn("M2-D1", result)

    def test_replay_does_not_push_even_current_token(self):
        self.write_events(room("A"), gre("MulliganReq"))
        rt = self.runtime()
        rt.load_replay()
        with patch.object(srv, "_runtime", rt):
            self.assertIn("回放", srv.push_and_wait("留牌", decision_token="M2-D1"))
            self.assertIn("回放", srv.push_coach_message("留牌"))
        rt.overlay.push_message.assert_not_called()
        rt.overlay.set_status.assert_not_called()

    def test_restored_quick_draft_completion(self):
        path = self.root / "pool.json"
        db = CardDatabase(None)
        pool = list(range(100, 141))
        first = srv.DraftStateStore(db, persist_path=path)
        first.ingest_event(
            {
                "EventName": "QuickDraft_ABC",
                "DraftStatus": "PickNext",
                "PackNumber": 2,
                "PickNumber": 13,
                "DraftPack": [141],
                "PickedCards": pool,
            }
        )
        for gid in (999, 141):
            restored = srv.DraftStateStore(db, persist_path=path)
            restored.bootstrap_from_log_events(
                [
                    {
                        "EventName": "QuickDraft_ABC",
                        "DraftStatus": "Complete",
                        "PickedCards": pool + [gid],
                    }
                ]
            )
            self.assertEqual(restored.state.completed, gid == 141)
            self.assertEqual(restored.state.picked_cards, pool + ([141] if gid == 141 else []))

    def test_delayed_pack_validates_early_receipt(self):
        for gid in (3, 999):
            ds = srv.DraftStateStore(CardDatabase(None), persist_path=None)
            ds.ingest_event({"draftId": "A", "SelfPack": 1, "SelfPick": 1, "PackCards": "1,2"})
            ds.ingest_event({"draftId": "A", "Pack": 1, "Pick": 1, "GrpIds": [1]})
            ds.ingest_event({"draftId": "A", "Pack": 1, "Pick": 2, "GrpIds": [gid]})
            self.assertEqual(ds.state.picked_cards, [1])
            ds.ingest_event({"draftId": "A", "SelfPack": 1, "SelfPick": 2, "PackCards": "3,4"})
            self.assertEqual(ds.state.pick_number, 2)
            self.assertEqual(ds.state.has_pending_pick(), gid == 999)
            self.assertEqual(ds.state.picked_cards, [1, 3] if gid == 3 else [1])

    def test_stale_draft_writer_in_another_process(self):
        path = self.root / "progress.json"
        ds = srv.DraftStateStore(CardDatabase(None), persist_path=path)
        ds.ingest_event({"draftId": "A", "SelfPack": 1, "SelfPick": 1, "PackCards": "1,2"})
        ctx = multiprocessing.get_context("spawn")
        ready, advanced = ctx.Event(), ctx.Event()
        proc = ctx.Process(target=_draft_writer, args=(path, ready, advanced))
        proc.start()
        try:
            self.assertTrue(ready.wait(15))
            ds.ingest_event({"draftId": "A", "Pack": 1, "Pick": 1, "GrpIds": [1]})
            ds.ingest_event({"draftId": "A", "SelfPack": 1, "SelfPick": 2, "PackCards": "3,4"})
        finally:
            advanced.set()
            proc.join(15)
            if proc.is_alive():
                proc.terminate()
                proc.join()
        self.assertEqual(proc.exitcode, 0)
        data = json.loads(path.read_text(encoding="utf8"))
        self.assertEqual(data["pick_number"], 2)
        self.assertEqual(data["picked_cards"], [1])

    def test_cancelled_cast_and_reused_instance(self):
        def update(seq, zones, objs, **kw):
            message = {
                "type": "GameStateType_Diff",
                "gameStateId": seq,
                "prevGameStateId": seq - 1,
                "zones": zones,
                "gameObjects": objs,
                **kw,
            }
            return {
                "greToClientEvent": {
                    "greToClientMessages": [
                        {"type": "GREMessageType_GameStateMessage", "gameStateMessage": message}
                    ]
                }
            }

        card = {
            "type": "GameObjectType_Card",
            "instanceId": 50,
            "ownerSeatId": 1,
            "grpId": 8,
            "zoneId": 37,
        }
        self.write_events(
            room("A"),
            gre("ConnectResp"),
            update(
                10,
                [
                    {
                        "type": "ZoneType_Graveyard",
                        "zoneId": 37,
                        "ownerSeatId": 1,
                        "objectInstanceIds": [50],
                    },
                    {"type": "ZoneType_Stack", "zoneId": 27},
                ],
                [card],
            ),
            update(
                11,
                [{"zoneId": 37}, {"zoneId": 27, "objectInstanceIds": [51]}],
                [{**card, "instanceId": 51, "zoneId": 27}],
                update="GameStateUpdate_Send",
                annotations=[
                    {
                        "type": ["AnnotationType_ZoneTransfer"],
                        "affectedIds": [51],
                        "details": [{"key": "category", "valueString": ["CastSpell"]}],
                    }
                ],
            ),
        )
        rt = self.runtime()
        with self.path.open("a", encoding="utf8") as stream:
            stream.write('{\n"payload": {\n"type":"ClientMessageType_CancelActionReq",\n')
            stream.flush()
            rt.sync_live()
            stream.write('"gameStateId":11\n}}\n')
            stream.write(
                json.dumps(
                    update(
                        13, [], [{"instanceId": 51, "type": "GameObjectType_Ability", "zoneId": 25}]
                    )
                )
                + "\n"
            )
        rt.sync_live()
        replay = srv.MatchStateStore(rt.card_db)
        for event in iter_log_events(self.path):
            replay.ingest_event(event.payload)
        for m in (rt.store.current_match, replay.current_match):
            self.assertEqual(m.zones[37]["objectInstanceIds"], [50])
            self.assertEqual(m.get_zone_objects("ZoneType_Stack"), [])
            self.assertEqual(m.game_objects[51]["zoneId"], 25)
            m.initial_deck = Counter({8: 2})
            self.assertEqual(m.get_remaining_deck()[0], Counter({8: 1}))

    def test_unreliable_library_disables_exact_odds(self):
        rt = self.runtime()
        m = MatchState(
            local_seat_id=1,
            initial_deck=Counter({900: 3}),
            zones={1: {"type": "ZoneType_Library", "ownerSeatId": 1, "objectInstanceIds": [1, 2]}},
        )
        result = rt.formatter.format_deck_odds(m, query="900")
        self.assertIn("未识别 3 张", result)
        self.assertIn("非地咒语 0 张", result)
        self.assertIn("相差 1 张", result)
        self.assertNotIn("%", result)

    def test_atomic_save_preserves_previous_file(self):
        path = self.root / "draft.json"
        write_json_atomic(path, [1])
        with (
            patch.object(Path, "replace", side_effect=PermissionError),
            self.assertRaises(PermissionError),
        ):
            write_json_atomic(path, [2])
        self.assertEqual(json.loads(path.read_text()), [1])
        self.assertEqual(list(self.root.iterdir()), [path])

    def test_cache_does_not_mix_formats_or_ignore_expiry(self):
        client = SeventeenLandsClient(CardDatabase(None), self.root)
        write_json_atomic(self.root / "TRK_PremierDraft_v2.json", {"cards": [{"mtga_id": 1}]})
        self.assertIsNotNone(client.get_cached_set_data("TRK"))
        responses = [[{"mtga_id": 2}], {}, [{"color_name": "WU"}]]
        with patch.object(client, "_http_get_json", side_effect=responses):
            data = client.get_set_data("TRK", "QuickDraft")
        self.assertEqual(data.card_grp_ids, [2])
        self.assertEqual(data.event_format, "QuickDraft")
        future = time.time() + CACHE_TTL_SECONDS + 5
        with patch("time.time", return_value=future):
            self.assertIsNone(client.get_cached_set_data("TRK", "QuickDraft", allow_stale=False))
            self.assertIs(client.get_cached_set_data("TRK", "QuickDraft"), data)

    def test_invalid_cache_keys_rejected_before_fetch(self):
        client = SeventeenLandsClient(CardDatabase(None), self.root)
        with patch.object(client, "_http_get_json") as fetch:
            for args in [("../TRK", "QuickDraft"), ("TRK", "a/b")]:
                with self.assertRaises(ValueError):
                    client.get_set_data(*args)
            fetch.assert_not_called()

    def test_obs_http_routes_and_privacy(self):
        app = CoachOverlayApp.__new__(CoachOverlayApp)
        app.port = 0
        app.obs = ObsSource()
        app.obs.publish("CHAT", "私密内容", "", "", "", "")
        app._start_http_server()
        self.addCleanup(app._server.server_close)
        self.addCleanup(app._server.shutdown)

        def request(path, headers=None):
            client = HTTPConnection("127.0.0.1", app._server.server_port, timeout=3)
            try:
                client.request("GET", path, headers=headers or {})
                response = client.getresponse()
                return response.status, response.headers, response.read()
            finally:
                client.close()

        for path, content_type in (
            ("/obs?opacity=80", "text/html"),
            ("/obs/overlay.js", "text/javascript"),
            ("/obs/overlay.css", "text/css"),
            ("/obs/neutral.png", "image/png"),
        ):
            status, headers, body = request(path)
            self.assertEqual(status, 200)
            self.assertEqual(headers.get_content_type(), content_type)
            self.assertTrue(body)
        status, headers, body = request("/obs/state")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertNotIn("私密内容", body.decode())
        self.assertNotIn("question", json.loads(body))
        self.assertEqual(request("/obs/state?chat=1", {"Origin": "https://example.com"})[0], 403)
        self.assertEqual(request("/obs/state", {"Host": "example.com"})[0], 403)
        self.assertEqual(request("/obs/state", {"Sec-Fetch-Site": "cross-site"})[0], 403)
        for path in ("/obs/../overlay.py", "/obs/%2e%2e/LICENSE", "/obs/config", "/obs/inbox/pop"):
            self.assertEqual(request(path)[0], 404)

    def test_loopback_json_requests(self):
        app = CoachOverlayApp.__new__(CoachOverlayApp)
        app.port = 0
        app._queue = queue.Queue()
        app._start_http_server()
        self.addCleanup(app._server.server_close)
        self.addCleanup(app._server.shutdown)
        port = app._server.server_port
        client = OverlayClient(port=port)
        self.assertTrue(client.push_message(action="中文测试"))
        self.assertEqual(app._queue.get_nowait()[1]["action"], "中文测试")
        for headers, body, status in [
            ({"Origin": "https://example.org", "Content-Type": "application/json"}, "{}", 403),
            ({"Content-Type": "text/plain"}, "{}", 415),
            ({"Content-Type": "application/json"}, "[", 400),
        ]:
            connection = HTTPConnection("127.0.0.1", port, timeout=3)
            self.addCleanup(connection.close)
            connection.request("POST", "/close", body, headers)
            self.assertEqual(connection.getresponse().status, status)
        self.assertTrue(app._queue.empty())
