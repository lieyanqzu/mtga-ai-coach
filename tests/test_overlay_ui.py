"""验证透明边缘、数值设置、固定角色位置和完整对白；GUI 测试使用离屏平台。"""

from __future__ import annotations

import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mtga_coach.overlay import CoachOverlayApp, OverlayClient, OverlayMessage

HAS_GUI = (
    importlib.util.find_spec("PySide6") is not None and importlib.util.find_spec("PIL") is not None
)


class TestOverlayClientPreferences(unittest.TestCase):
    """客户端再次开启桌宠时不能覆盖用户保存的外观设置。"""

    def test_start_preserves_saved_appearance(self) -> None:
        client = OverlayClient(19995)
        with (
            patch.object(client, "is_running", return_value=True),
            patch.object(client, "_request", return_value={"ok": True}) as request,
        ):
            self.assertTrue(client.start())
        request.assert_called_once_with("POST", "/config", {"collapsed": False})

    def test_start_reports_config_rejection(self) -> None:
        client = OverlayClient(19995)
        with (
            patch.object(client, "is_running", return_value=True),
            patch.object(client, "configure", return_value=False),
        ):
            self.assertFalse(client.start(pet_scale=0.75))

    def test_mcp_waits_for_applied_percentages(self) -> None:
        from unittest.mock import Mock

        from mtga_coach import mcp_server as srv

        runtime = Mock()
        runtime.overlay.health.side_effect = [
            {"opacity": 0.9, "pet_scale": 0.74},
            {"opacity": 0.745, "pet_scale": 0.75},
        ]
        with patch.object(srv, "_runtime", runtime):
            result = srv.toggle_overlay(opacity=0.745, pet_scale=0.75)
        self.assertIn("透明度 74.5%", result)
        self.assertIn("大小 75%", result)


@unittest.skipUnless(HAS_GUI, "未安装可选的桌宠界面依赖")
class TestOverlayUI(unittest.TestCase):
    """覆盖用户反馈的渲染、设置和菜单展开回归。"""

    @classmethod
    def setUpClass(cls) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        # 离屏平台不读取 Windows 系统字体，注册字体以覆盖真实中文换行。
        if os.name == "nt":
            from PySide6.QtGui import QFontDatabase

            from mtga_coach.overlay_ui import create_application

            cls._qt_application = create_application()
            for font in ("msyh.ttc", "seguisym.ttf"):
                path = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts" / font
                if path.is_file():
                    QFontDatabase.addApplicationFont(str(path))

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.prefs = Path(self.temp.name) / "prefs.json"
        self.path_patch = patch("mtga_coach.overlay.CONFIG_STATE_PATH", self.prefs)
        self.path_patch.start()
        self.addCleanup(self.path_patch.stop)
        self.hotkey_patch = patch.object(
            CoachOverlayApp, "_start_global_hotkey", lambda _self: None
        )
        self.hotkey_patch.start()
        self.addCleanup(self.hotkey_patch.stop)
        self.app = CoachOverlayApp(port=0, opacity=1.0)
        self.addCleanup(lambda: self.app.shutdown())
        self.app.application.processEvents()

    def test_sideboard_message(self) -> None:
        """换备显示独立标题和多行进出，下一拍恢复普通标题。"""
        action = "换入 海岛×1\n换出 平原×1"
        self.app._render_message(OverlayMessage(action, badge="SIDEBOARD", meta="BO3 · G2 · 1–0"))
        self.assertIn("换备", self.app.root.speaker.text())
        self.assertEqual(self.app.root.action.text(), action)
        self.app._render_message(OverlayMessage("保留起手"))
        self.assertEqual(self.app.root.speaker.text(), "白龙")

    def test_alpha_survives_resampling_at_custom_size(self) -> None:
        self.app.set_pet_scale(0.864)
        image = self.app.root.avatar._scaled_frame("neutral").toImage()
        self.assertEqual(image.pixelColor(0, 0).alpha(), 0)
        edges = [
            image.pixelColor(x, y)
            for y in range(image.height())
            for x in range(image.width())
            if 32 < image.pixelColor(x, y).alpha() < 224
        ]
        self.assertGreater(len(edges), 100)
        brightness = sum(color.red() + color.green() + color.blue() for color in edges) / (
            3 * len(edges)
        )
        self.assertGreater(brightness, 120)

    def test_settings_have_visible_step_buttons_and_save_exact_values(self) -> None:
        from PySide6.QtWidgets import QPushButton

        self.app.root.show_appearance()
        dialog = self.app.root._appearance
        increase = dialog.findChild(QPushButton, "白龙大小-增大")
        decrease = dialog.findChild(QPushButton, "白龙大小-减小")
        self.assertEqual(increase.text(), "+")
        self.assertEqual(decrease.text(), "−")
        increase.click()
        self.assertEqual(self.app.pet_scale, 1.01)
        decrease.click()
        self.assertEqual(self.app.pet_scale, 1.0)
        dialog.scale_input.setValue(86.4)
        dialog.opacity_input.setValue(74.5)
        saved = json.loads(self.prefs.read_text(encoding="utf-8"))
        self.assertEqual(saved["pet_scale"], 0.864)
        self.assertEqual(saved["opacity"], 0.745)

    def test_enter_commits_only_the_edited_percentage(self) -> None:
        """模拟键盘输入，防止回车顺带点击对话框的默认按钮。"""
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QPushButton

        self.app.set_pet_scale(0.74)
        self.app.set_opacity(0.9)
        self.app.root.show_appearance()
        self.app.application.processEvents()
        dialog = self.app.root._appearance
        clicked = []
        for button in dialog.findChildren(QPushButton):
            button.clicked.connect(lambda checked=False, b=button: clicked.append(b.text()))
        for control, text, key, scale, opacity in (
            (dialog.scale_input, "75", Qt.Key.Key_Return, 0.75, 0.9),
            (dialog.opacity_input, "81.5", Qt.Key.Key_Enter, 0.75, 0.815),
            (dialog.scale_input, "86.4", Qt.Key.Key_Enter, 0.864, 0.815),
            (dialog.opacity_input, "90", Qt.Key.Key_Return, 0.864, 0.9),
        ):
            with self.subTest(text=text):
                control.setFocus()
                control.selectAll()
                QTest.keyClicks(control, text)
                QTest.keyClick(control, key)
                QTest.qWait(140)
                self.assertEqual(clicked, [])
                self.assertTrue(dialog.isVisible())
                self.assertEqual((self.app.pet_scale, self.app.opacity), (scale, opacity))
                self.assertEqual(
                    (dialog.scale_slider.value(), dialog.opacity_slider.value()),
                    (round(scale * 1000), round(opacity * 1000)),
                )
                saved = json.loads(self.prefs.read_text(encoding="utf8"))
                self.assertEqual((saved["pet_scale"], saved["opacity"]), (scale, opacity))

    def test_other_setting_does_not_discard_pending_edit(self) -> None:
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest

        self.app.root.show_appearance()
        self.app.application.processEvents()
        dialog = self.app.root._appearance
        control = dialog.scale_input
        control.setFocus()
        control.selectAll()
        QTest.keyClicks(control, "75")
        self.app.set_opacity(0.745)
        QTest.keyClick(control, Qt.Key.Key_Return)
        self.assertEqual(self.app.pet_scale, 0.75)
        self.assertEqual(self.app.opacity, 0.745)
        dialog.opacity_slider.setValue(835)
        self.assertEqual(self.app.opacity, 0.835)
        dialog._reset()
        self.assertEqual((self.app.pet_scale, self.app.opacity), (1.0, 0.94))

    def test_restart_after_collapsed_save(self) -> None:
        self.app.set_pet_scale(0.75)
        self.app.set_opacity(0.745)
        self.app.set_collapsed(True)
        self.app.root.move(25, 95)
        self.app.application.processEvents()
        anchor = self.app.root._avatar_anchor()
        self.app.shutdown()
        self.app = CoachOverlayApp(port=0)
        self.app.application.processEvents()
        self.assertEqual(self.app.pet_scale, 0.75)
        self.assertEqual(self.app.opacity, 0.745)
        self.assertEqual(self.app.root._avatar_anchor(), anchor)

    def test_history_snapshot_survives_eviction(self) -> None:
        from PySide6.QtWidgets import QPushButton

        root = self.app.root
        for index in range(20):
            self.app._render_message(OverlayMessage(f"消息 {index}"))
        root.show_history()
        dialog = root._history_dialog
        first = dialog.findChildren(QPushButton)[0]
        self.app._render_message(OverlayMessage("最新消息"))
        first.click()
        self.assertEqual(root.action.text(), "消息 0")
        self.assertTrue(root.return_latest.isVisible())
        self.assertIsNone(root._history_dialog)
        root.return_latest.click()
        self.assertEqual(root.action.text(), "最新消息")

    def test_collapse_keeps_avatar_anchor_on_both_sides(self) -> None:
        from PySide6.QtCore import QPoint

        root = self.app.root
        root.move(QPoint(60, 90))
        self.app.application.processEvents()
        anchor = root._avatar_anchor()
        for _ in range(12):
            self.app.set_collapsed(True)
            self.app.application.processEvents()
            self.assertEqual(root._avatar_anchor(), anchor)
            self.app.set_collapsed(False)
            self.app.application.processEvents()
            self.assertEqual(root._avatar_anchor(), anchor)
        self.app.set_collapsed(True)
        root.move(QPoint(20, 90))
        self.app.application.processEvents()
        anchor = root._avatar_anchor()
        self.app.set_collapsed(False)
        self.app.application.processEvents()
        self.assertEqual(root._avatar_anchor(), anchor)
        self.assertFalse(root._bubble_on_left)

    def test_long_dialogue_and_new_message_preserve_all_fields(self) -> None:
        root = self.app.root
        self.app.set_collapsed(True)
        action = "长建议用于确认滚动阅读不会丢失正文。\n" * 70
        self.app._render_message(OverlayMessage(action, "保留风险内容", "保留完整理由", "DRAFT"))
        self.app.application.processEvents()
        self.assertFalse(self.app.collapsed)
        self.assertEqual(root.action.text(), action.strip())
        self.assertIn("保留风险内容", root.warning.text())
        self.assertEqual(root.reason.text(), "保留完整理由")
        self.assertGreater(root.scroll.verticalScrollBar().maximum(), 0)
        self.assertLessEqual(root.height(), root.screen().availableGeometry().height())

    def test_chat_decision_and_history_remain_available(self) -> None:
        root = self.app.root
        root.chat_entry.setText("中文旁聊测试")
        root._submit_chat()
        root.decide_button.click()
        messages = self.app.pop_user_messages()
        self.assertEqual(messages[0]["text"], "中文旁聊测试")
        self.assertEqual(messages[1]["kind"], "decide_now")
        self.app._render_message(OverlayMessage("第一条建议"))
        self.app._render_message(OverlayMessage("第二条建议"))
        self.app._show_prev_history()
        self.assertEqual(root.action.text(), "第一条建议")
        self.app._show_latest_history()
        self.assertEqual(root.action.text(), "第二条建议")

    def _place_near_bottom(self) -> None:
        """给气泡保留向上扩展的空间，验证输入栏与角色的固定位置。"""
        root = self.app.root
        available = root.screen().availableGeometry()
        root.move(available.left() + 50, available.bottom() - root.height() - 20)
        self.app.application.processEvents()

    def test_new_messages_preserve_input_position_and_unsubmitted_text(self) -> None:
        """长短消息交替时输入栏不能跳动，也不能破坏草稿和选区。"""
        from PySide6.QtCore import QPoint
        from PySide6.QtTest import QTest

        root = self.app.root
        self._place_near_bottom()
        self.app._render_message(OverlayMessage("短建议"))
        QTest.qWait(10)
        root.activateWindow()
        root.chat_entry.setFocus()
        root.chat_entry.setText("尚未发送的中文草稿")
        root.chat_entry.setSelection(2, 4)
        position = root.chat_entry.mapToGlobal(QPoint())
        anchor = root._avatar_anchor()
        selected = root.chat_entry.selectedText()
        for index in range(6):
            with self.subTest(index=index):
                self.app._render_message(
                    OverlayMessage(
                        "长建议，注意战后动作。\n" * 70 if index % 2 else "短建议",
                        "留意对手回应" if index % 3 else "",
                        "完整理由。" * 100 if index % 2 else "",
                        meta="实时建议" if index % 2 else "",
                    )
                )
                QTest.qWait(10)
                self.assertEqual(root.chat_entry.mapToGlobal(QPoint()), position)
                self.assertEqual(root._avatar_anchor(), anchor)
                self.assertEqual(root.chat_entry.text(), "尚未发送的中文草稿")
                self.assertEqual(root.chat_entry.selectedText(), selected)
                self.assertTrue(root.chat_entry.hasFocus())
                input_rect = root.chat_entry.rect().translated(
                    root.chat_entry.mapTo(root.bubble, QPoint())
                )
                self.assertTrue(root.bubble.rect().contains(input_rect))

    def test_long_chat_scrolls_without_clipping_or_moving_input(self) -> None:
        """长旁聊必须能够完整滚动阅读，输入栏始终留在气泡内。"""
        from PySide6.QtCore import QPoint
        from PySide6.QtTest import QTest

        root = self.app.root
        self._place_near_bottom()
        position = root.chat_entry.mapToGlobal(QPoint())
        text = "这是一段需要完整阅读的中文旁聊。" * 200
        root.show_user_message({"text": text, "kind": "chat"})
        QTest.qWait(10)
        self.assertEqual(root.user_echo.text(), text)
        self.assertGreaterEqual(
            root.user_echo.height(), root.user_echo.heightForWidth(root.user_echo.width())
        )
        scrollbar = root.scroll.verticalScrollBar()
        self.assertGreater(scrollbar.maximum(), 0)
        self.assertEqual(scrollbar.value(), scrollbar.maximum())
        self.assertEqual(root.chat_entry.mapToGlobal(QPoint()), position)
        self.assertTrue(
            root.bubble.rect().contains(
                root.chat_entry.rect().translated(root.chat_entry.mapTo(root.bubble, QPoint()))
            )
        )

    def test_long_messages_near_screen_top_only_resize_the_scroll_area(self) -> None:
        """屏幕上沿仍有足够空间时，优先缩小正文并保持输入栏与角色位置。"""
        from PySide6.QtCore import QPoint
        from PySide6.QtTest import QTest

        root = self.app.root
        available = root.screen().availableGeometry()
        root.move(available.left() + 50, available.top() + 24)
        QTest.qWait(10)
        position = root.chat_entry.mapToGlobal(QPoint())
        anchor = root._avatar_anchor()
        self.app._render_message(OverlayMessage("长建议，确认屏幕上沿的换行与滚动。\n" * 100))
        QTest.qWait(10)
        self.assertEqual(root.chat_entry.mapToGlobal(QPoint()), position)
        self.assertEqual(root._avatar_anchor(), anchor)
        self.assertGreater(root.scroll.verticalScrollBar().maximum(), 0)
        self.assertTrue(available.contains(root.frameGeometry()))

    def test_pending_refresh_preserves_a_drag_and_saved_position(self) -> None:
        """刷新尚未提交时，拖动不能被旧锚点拉回，保存的位置也必须一致。"""
        from PySide6.QtCore import QPoint
        from PySide6.QtTest import QTest

        root = self.app.root
        self._place_near_bottom()
        anchor = root._avatar_anchor()
        self.app._render_message(OverlayMessage("拖动期间收到的新消息。\n" * 70))
        root._begin_drag(QPoint(100, 100))
        root._continue_drag(QPoint(140, 70))
        root._end_drag()
        QTest.qWait(10)
        expected = anchor + QPoint(40, -30)
        self.assertEqual(root._avatar_anchor(), expected)
        saved = json.loads(self.prefs.read_text(encoding="utf-8"))
        self.assertEqual((saved["avatar_x"], saved["avatar_y"]), (expected.x(), expected.y()))

    def test_status_and_duplicate_messages_preserve_reading_position(self) -> None:
        """状态动画和同一建议的重复推送不能把正在阅读的正文跳回顶部。"""
        from PySide6.QtCore import QPoint
        from PySide6.QtTest import QTest

        root = self.app.root
        action = "完整长建议。\n" * 100
        self.app._render_message(OverlayMessage(action, timestamp="20:30:00"))
        QTest.qWait(10)
        scrollbar = root.scroll.verticalScrollBar()
        scrollbar.setValue(scrollbar.maximum() // 2)
        value = scrollbar.value()
        self.assertGreater(value, 0)
        position = root.chat_entry.mapToGlobal(QPoint())
        size = root.size()
        for index in range(6):
            root.set_status("正在分析最新牌面" if index % 2 else "", bool(index % 2))
            root._animate_typing()
            self.app._render_message(OverlayMessage(action, timestamp=f"20:3{index}:00"))
            QTest.qWait(10)
            self.assertEqual(scrollbar.value(), value)
            self.assertEqual(root.size(), size)
            self.assertEqual(root.chat_entry.mapToGlobal(QPoint()), position)

    def test_burst_updates_keep_history_and_obs_without_repainting_every_message(self) -> None:
        """突发消息应保留历史和 OBS 的旁聊隔离，同时减少界面重算。"""
        from PySide6.QtTest import QTest

        root = self.app.root
        root.chat_entry.setText("未发送的草稿")
        for index in range(80):
            self.app._queue.put(
                (
                    "push",
                    {
                        "action": f"消息 {index}",
                        "badge": "CHAT" if index == 79 else "SUGGEST",
                    },
                )
            )
        with (
            patch.object(root, "show_message", wraps=root.show_message) as render,
            patch.object(root, "fit_window", wraps=root.fit_window) as fit,
        ):
            while not self.app._queue.empty():
                self.app._drain_queue()
            QTest.qWait(10)
            self.assertLess(render.call_count, 10)
            self.assertLess(fit.call_count, 10)
        self.assertEqual(self.app.message_count, 80)
        self.assertEqual(
            [item.action for item in self.app._history], [f"消息 {i}" for i in range(60, 80)]
        )
        self.assertEqual(root.action.text(), "消息 79")
        self.assertEqual(root.chat_entry.text(), "未发送的草稿")
        public = json.loads(self.app.obs.response("/obs/state")[1])
        private = json.loads(self.app.obs.response("/obs/state?chat=1")[1])
        self.assertEqual(public["action"], "消息 78")
        self.assertEqual(private["action"], "消息 79")

    def test_obs_readers_independent_of_history_and_inbox(self) -> None:
        """OBS 不应消费旁聊、回放桌面历史、改动窗口或接收私人内容。"""
        client = OverlayClient(self.app._server.server_port)
        health = client.health()
        self.assertEqual(health["obs_url"], client.base_url + "/obs")
        for action in ("第一条", "最新建议"):
            self.assertTrue(client.push_message(action=action, warning="风险", reason="原因"))
        while not self.app._queue.empty():
            self.app._drain_queue()
        self.app._show_prev_history()
        self.app.set_collapsed(True)
        self.app.set_pet_scale(0.75)
        self.app.set_opacity(0.9)
        public = client._request("GET", "/obs/state")
        self.assertEqual(public["action"], "最新建议")
        self.assertEqual(public["warning"], "风险")
        self.assertEqual(public["reason"], "原因")
        self.assertEqual(public["face"], "determined")
        self.assertNotIn("question", public)
        self.assertTrue(self.app.collapsed)
        self.assertEqual(self.app.root.action.text(), "第一条")
        self.assertTrue(client.set_status("内部状态", thinking=True))
        self.app._drain_queue()
        state = client._request("GET", "/obs/state")
        self.assertTrue(state["thinking"])
        self.assertNotIn("内部状态", str(state))
        self.app.enqueue_user_message("私人问题")
        # 模拟提问和回复落在不同刷新批次，检查中间帧也不会公开旁聊。
        self.app._drain_queue()
        self.assertEqual(client._request("GET", "/obs/state"), state)
        self.assertEqual(client._request("GET", "/obs/state?chat=1")["question"], "私人问题")
        self.assertTrue(client.push_message(action="私人回复", badge="CHAT"))
        self.app._drain_queue()
        for _ in range(3):
            self.assertEqual(client._request("GET", "/obs/state"), public)
            private = client._request("GET", "/obs/state?chat=1")
            self.assertEqual(private["action"], "私人回复")
            self.assertEqual(private["question"], "私人问题")
        self.assertEqual(self.app.pop_user_messages()[0]["text"], "私人问题")
        self.assertEqual(self.app.message_count, 3)
        self.assertEqual((self.app.pet_scale, self.app.opacity), (0.75, 0.9))
        self.app._render_message(OverlayMessage("下一条"))
        self.assertEqual(client._request("GET", "/obs/state?chat=1")["question"], "")

    def test_http_custom_settings_and_invalid_values(self) -> None:
        client = OverlayClient(self.app._server.server_port)
        self.assertTrue(client.configure(opacity=0.613, pet_scale=1.174))
        self.app._drain_queue()
        self.assertEqual(self.app.opacity, 0.613)
        self.assertEqual(self.app.pet_scale, 1.174)
        self.assertIsNone(client._request("POST", "/config", {"opacity": float("nan")}))
        self.assertEqual(self.app.opacity, 0.613)
        self.assertEqual(client.health()["renderer"], "qt-alpha")


if __name__ == "__main__":
    unittest.main()
