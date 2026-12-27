"""Qt 逐像素透明的白龙对话窗口、历史记录和自定义外观设置。"""

from __future__ import annotations

from typing import Any

from PySide6.QtCore import QPoint, QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QFont, QKeySequence, QPainter, QPainterPath, QShortcut
from PySide6.QtWidgets import (
    QAbstractSpinBox,
    QApplication,
    QDialog,
    QDoubleSpinBox,
    QFrame,
    QGraphicsDropShadowEffect,
    QHBoxLayout,
    QLabel,
    QLayout,
    QLineEdit,
    QMenu,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QVBoxLayout,
    QWidget,
)

from mtga_coach import APP_NAME
from mtga_coach.pet_avatar import PetAvatar

BUBBLE_WIDTH = 420
TEXT_COLOR = "#493A56"
MUTED_COLOR = "#9D8CA9"


def _text_label(text: str = "", *, color: str = TEXT_COLOR, size: int = 14) -> QLabel:
    """创建可换行、可复制的纯文本对白，避免将模型内容解释成 HTML。"""
    label = QLabel(text)
    label.setWordWrap(True)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    label.setStyleSheet(f"color: {color}; font-size: {size}px; background: transparent;")
    label.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)
    return label


class DialogueBubble(QWidget):
    """使用抗锯齿绘制圆角和气泡尾巴，保持边缘的真实 Alpha。"""

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.tail_y = 150
        self.tail_on_right = True
        self.setFixedWidth(BUBBLE_WIDTH)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        shadow = QGraphicsDropShadowEffect(self)
        shadow.setBlurRadius(18)
        shadow.setOffset(0, 4)
        shadow.setColor(QColor(130, 99, 152, 28))
        self.setGraphicsEffect(shadow)

    def paintEvent(self, _event: Any) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        path = QPainterPath()
        inset = 1 if self.tail_on_right else 15
        path.addRoundedRect(QRectF(inset, 1, self.width() - 17, self.height() - 3), 21, 21)
        tail_y = max(48, min(self.tail_y, self.height() - 36))
        tail = QPainterPath()
        side = self.width() - 18 if self.tail_on_right else 17
        tip = self.width() - 2 if self.tail_on_right else 1
        tail.moveTo(side, tail_y - 9)
        tail.lineTo(tip, tail_y + 5)
        tail.lineTo(side, tail_y + 17)
        tail.closeSubpath()
        path = path.united(tail)
        painter.setPen(QColor("#E2D6EC"))
        painter.setBrush(QColor("#FCFAFE"))
        painter.drawPath(path)


class AppearanceDialog(QDialog):
    """支持任意数值与连续滑动的外观设置，修改后立即保存。"""

    def __init__(self, window: CoachWindow) -> None:
        super().__init__(window, Qt.WindowType.Tool)
        self.window = window
        self.setWindowTitle("白龙的外观")
        self.setFixedWidth(360)
        self.setStyleSheet(
            "QDialog {background: #FCFAFE;}"
            "QLabel {color: #665173;}"
            "QDoubleSpinBox {background: white; border: 1px solid #DFD1EA;"
            "border-radius: 7px; padding: 5px; min-width: 72px;}"
            "QSlider::groove:horizontal {background: #E9E0F1; height: 5px; border-radius: 2px;}"
            "QSlider::sub-page:horizontal {background: #B392CE; border-radius: 2px;}"
            "QSlider::handle:horizontal {background: #AB82C8; width: 15px;"
            "margin: -5px 0; border-radius: 7px;}"
            "QPushButton {background: #EFE7F6; color: #84609E; border: 0;"
            "border-radius: 8px; padding: 8px 14px;}"
            "QPushButton:hover {background: #E5D6F0;}"
        )
        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 20, 22, 18)
        layout.setSpacing(16)
        title = _text_label("按你的习惯来", size=18)
        title.setStyleSheet("color: #655071; font-size: 18px; font-weight: 600;")
        layout.addWidget(title)
        layout.addWidget(
            _text_label("调整后立即生效，下次启动继续使用。", color=MUTED_COLOR, size=12)
        )
        self.scale_slider, self.scale_input = self._add_control(layout, "白龙大小", 50, 200)
        self.opacity_slider, self.opacity_input = self._add_control(layout, "透明度", 20, 100)
        self.scale_slider.valueChanged.connect(lambda value: self.scale_input.setValue(value / 10))
        self.opacity_slider.valueChanged.connect(
            lambda value: self.opacity_input.setValue(value / 10)
        )
        self.scale_input.valueChanged.connect(self._set_scale)
        self.opacity_input.valueChanged.connect(self._set_opacity)
        buttons = QHBoxLayout()
        reset = QPushButton("恢复默认")
        reset.clicked.connect(self._reset)
        done = QPushButton("完成")
        done.clicked.connect(self.close)
        buttons.addWidget(reset)
        buttons.addStretch()
        buttons.addWidget(done)
        layout.addLayout(buttons)
        # 数值框提交时会把回车继续传给对话框，禁止 Qt 自动选择第一个减号。
        for button in self.findChildren(QPushButton):
            button.setAutoDefault(False)
            button.setDefault(False)
        self.sync_values()

    @staticmethod
    def _add_control(
        layout: QVBoxLayout, name: str, minimum: int, maximum: int
    ) -> tuple[QSlider, QDoubleSpinBox]:
        """数值框保留一位小数，滑杆精度与输入精度一致。"""
        row = QHBoxLayout()
        row.addWidget(_text_label(name, size=14))
        row.addStretch()
        value = QDoubleSpinBox()
        value.setRange(minimum, maximum)
        value.setDecimals(1)
        value.setSingleStep(1)
        value.setSuffix("%")
        value.setKeyboardTracking(False)
        value.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.NoButtons)
        value.setStyleSheet("background: white; border: 0; padding: 5px; min-width: 76px;")
        stepper = QFrame()
        stepper.setObjectName("numericStepper")
        stepper.setStyleSheet(
            "QFrame#numericStepper {background: white; border: 1px solid #DFD1EA; border-radius: 8px;}"
        )
        controls = QHBoxLayout(stepper)
        controls.setContentsMargins(3, 3, 3, 3)
        controls.setSpacing(2)
        for symbol, callback, hint in (("−", value.stepDown, "减小"), ("+", value.stepUp, "增大")):
            button = QPushButton(symbol)
            button.setObjectName(f"{name}-{hint}")
            button.setToolTip(hint + name)
            button.setFixedSize(27, 27)
            button.setAutoRepeat(True)
            button.setStyleSheet(
                "QPushButton {color: #8C6AA6; background: #F4EEF9; border: 0;"
                "border-radius: 6px; padding: 0; font-size: 17px;}"
                "QPushButton:hover {background: #E6D8F0;}"
            )
            button.clicked.connect(callback)
            if symbol == "−":
                controls.addWidget(button)
                controls.addWidget(value)
            else:
                controls.addWidget(button)
        row.addWidget(stepper)
        layout.addLayout(row)
        slider = QSlider(Qt.Orientation.Horizontal)
        slider.setRange(minimum * 10, maximum * 10)
        layout.addWidget(slider)
        return slider, value

    @staticmethod
    def _set_control(widget: Any, value: float) -> None:
        # 相同值也会令 Qt 重写编辑中的文本，避免另一个字段的更新打断输入。
        if widget.value() == value:
            return
        blocked = widget.blockSignals(True)
        widget.setValue(value)
        widget.blockSignals(blocked)

    def sync_values(self) -> None:
        """同步外部 MCP 调整，不覆盖玩家正在编辑的其他字段。"""
        scale, opacity = self.window.owner.pet_scale, self.window.owner.opacity
        self._set_control(self.scale_input, round(scale * 100, 1))
        self._set_control(self.scale_slider, round(scale * 1000))
        self._set_control(self.opacity_input, round(opacity * 100, 1))
        self._set_control(self.opacity_slider, round(opacity * 1000))

    def _set_scale(self, value: float) -> None:
        self.window.owner.set_pet_scale(value / 100)

    def _set_opacity(self, value: float) -> None:
        self.window.owner.set_opacity(value / 100)

    def _reset(self) -> None:
        self.window.owner.set_pet_scale(1.0)
        self.window.owner.set_opacity(0.94)


class CoachWindow(QWidget):
    """对白优先的桌宠窗口，控制入口隐藏在轻量菜单中。"""

    def __init__(self, owner: Any) -> None:
        super().__init__()
        self.owner = owner
        self.setWindowTitle(APP_NAME)
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.Tool)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setWindowOpacity(owner.opacity)
        self._message: Any = None
        self._thinking = False
        self._typing_phase = 0
        self._drag_origin: QPoint | None = None
        self._position_origin = QPoint()
        self._appearance: AppearanceDialog | None = None
        self._history_dialog: QDialog | None = None
        self._fitting = False
        self._pending_fit_anchor: QPoint | None = None
        self._pending_scroll_target: str | None = None
        self._dialogue_content: tuple[str, str, str] | None = None
        self._bubble_on_left = True
        self.setStyleSheet(
            "QToolTip {color: #695274; background: #FCFAFE; border: 1px solid #E0D1EB;}"
            "QScrollArea, QScrollArea > QWidget > QWidget {background: transparent; border: 0;}"
            "QScrollBar:vertical {background: transparent; width: 5px; margin: 2px 0;}"
            "QScrollBar::handle:vertical {background: #D6C3E5; border-radius: 2px; min-height: 24px;}"
            "QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {height: 0;}"
            "QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {background: transparent;}"
        )
        self.layout_main = QHBoxLayout(self)
        self.layout_main.setContentsMargins(12, 12, 8, 8)
        self.layout_main.setSpacing(0)
        self.layout_main.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
        self.bubble = DialogueBubble(self)
        self.layout_main.addWidget(self.bubble, alignment=Qt.AlignmentFlag.AlignBottom)
        self.avatar = PetAvatar(self)
        self.avatar.set_scale(owner.pet_scale)
        self.layout_main.addWidget(self.avatar, alignment=Qt.AlignmentFlag.AlignBottom)
        self.avatar.clicked.connect(lambda: owner.set_collapsed(not owner.collapsed))
        self.avatar.drag_started.connect(self._begin_drag)
        self.avatar.dragged.connect(self._continue_drag)
        self.avatar.drag_finished.connect(self._end_drag)
        self.avatar.context_requested.connect(self.show_menu)
        self._build_dialogue()
        self._fit_timer = QTimer(self)
        self._fit_timer.setSingleShot(True)
        self._fit_timer.timeout.connect(self._flush_fit)
        self._queue_timer = QTimer(self)
        self._queue_timer.timeout.connect(owner._drain_queue)
        self._queue_timer.start(40)
        self._typing_timer = QTimer(self)
        self._typing_timer.timeout.connect(self._animate_typing)
        self._typing_timer.start(420)
        self._shortcuts = []
        for key, callback in (
            ("Alt+Left", owner._show_prev_history),
            ("Alt+Right", owner._show_next_history),
            ("Ctrl+Return", owner._trigger_decide_now),
            ("Escape", self._return_to_game),
        ):
            shortcut = QShortcut(QKeySequence(key), self)
            shortcut.activated.connect(callback)
            self._shortcuts.append(shortcut)
        self.apply_topmost(owner.always_on_top)
        self.fit_window(anchor=False)
        available = self.screen().availableGeometry()
        x = owner._prefs.get("x")
        y = owner._prefs.get("y")
        if type(x) is not int or not -(2**31) <= x < 2**31:
            x = available.right() - self.width() - 24
        if type(y) is not int or not -(2**31) <= y < 2**31:
            y = available.top() + 40
        self.move(self._clamped_position(QPoint(x, y)))

    @staticmethod
    def _icon_button(text: str, tooltip: str, *, filled: bool = False) -> QPushButton:
        button = QPushButton(text)
        button.setFixedSize(30, 30)
        button.setToolTip(tooltip)
        button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        background, foreground = ("#AB88C7", "#FFFFFF") if filled else ("transparent", "#AB95BA")
        button.setStyleSheet(
            f"QPushButton {{background: {background}; color: {foreground}; border: 0;"
            "border-radius: 15px; font-size: 19px;}"
            "QPushButton:hover {background: #EADDF4; color: #82609A;}"
        )
        return button

    def _build_dialogue(self) -> None:
        layout = QVBoxLayout(self.bubble)
        layout.setContentsMargins(19, 17, 29, 17)
        layout.setSpacing(12)
        layout.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
        header = QHBoxLayout()
        identity = QVBoxLayout()
        identity.setSpacing(3)
        self.speaker = _text_label("白龙", size=15)
        self.speaker.setStyleSheet("color: #6E527F; font-size: 15px; font-weight: 600;")
        self.speaker.setTextInteractionFlags(Qt.TextInteractionFlag.NoTextInteraction)
        self.speaker.setWordWrap(False)
        self.speaker.setFixedHeight(22)
        identity.addWidget(self.speaker)
        self.context = _text_label("", color=MUTED_COLOR, size=11)
        self.context.setWordWrap(False)
        self.context.setFixedHeight(18)
        context_policy = self.context.sizePolicy()
        context_policy.setRetainSizeWhenHidden(True)
        self.context.setSizePolicy(context_policy)
        identity.addWidget(self.context)
        header.addLayout(identity, stretch=1)
        self.timestamp = _text_label("", color="#B3A4BD", size=11)
        self.timestamp.setWordWrap(False)
        header.addWidget(self.timestamp, alignment=Qt.AlignmentFlag.AlignTop)
        self.menu_button = self._icon_button("⋯", "历史、外观与窗口设置")
        self.menu_button.clicked.connect(
            lambda: self.show_menu(self.menu_button.mapToGlobal(QPoint(0, 30)))
        )
        header.addWidget(self.menu_button, alignment=Qt.AlignmentFlag.AlignTop)
        layout.addLayout(header)

        self.scroll = QScrollArea()
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setWidgetResizable(False)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.body = QWidget()
        self.body.setStyleSheet("background: transparent;")
        self.body_layout = QVBoxLayout(self.body)
        self.body_layout.setContentsMargins(0, 0, 5, 0)
        self.body_layout.setSpacing(12)
        self.body_layout.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
        self.body_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.action = _text_label()
        self.action.setStyleSheet("color: #493A56; font-size: 14px; font-weight: 500;")
        self.body_layout.addWidget(self.action)
        self.warning = _text_label(color="#B07866", size=12)
        self.warning.hide()
        self.body_layout.addWidget(self.warning)
        self.reason = _text_label(color="#9C8AA8", size=12)
        self.reason.hide()
        self.body_layout.addWidget(self.reason)
        self.user_echo = _text_label(color="#8B6BA3", size=12)
        self.user_echo.setStyleSheet(
            "color: #8B6BA3; background: #F1EAF8; border-radius: 10px; padding: 8px; font-size: 12px;"
        )
        self.user_echo.setAlignment(Qt.AlignmentFlag.AlignRight)
        self.user_echo.hide()
        self.body_layout.addWidget(self.user_echo)
        self.scroll.setWidget(self.body)
        layout.addWidget(self.scroll)
        self.return_latest = QPushButton("正在回看 · 返回最新对话")
        self.return_latest.setStyleSheet(
            "color: #AA8BBF; background: transparent; border: 0; font-size: 11px;"
        )
        self.return_latest.clicked.connect(self.owner._show_latest_history)
        self.return_latest.setFixedHeight(24)
        self.return_latest.hide()
        layout.addWidget(self.return_latest)

        self.input_bar = QWidget(self.bubble)
        self.input_bar.setFixedHeight(36)
        input_row = QHBoxLayout(self.input_bar)
        input_row.setContentsMargins(0, 0, 0, 0)
        input_row.setSpacing(7)
        self.chat_entry = QLineEdit()
        self.chat_entry.setPlaceholderText("和白龙说点什么…")
        self.chat_entry.setToolTip("Enter 发送 · Alt+Q 随时唤起 · Esc 返回游戏")
        self.chat_entry.setFixedHeight(36)
        self.chat_entry.setStyleSheet(
            "QLineEdit {color: #6F537F; background: #F3EDF9; border: 1px solid #E7DBF0;"
            "border-radius: 16px; padding: 8px 12px; font-size: 12px;}"
            "QLineEdit:focus {border-color: #C5A9DB;}"
        )
        self.chat_entry.returnPressed.connect(self._submit_chat)
        input_row.addWidget(self.chat_entry, stretch=1, alignment=Qt.AlignmentFlag.AlignVCenter)
        self.decide_button = self._icon_button("✦", "立刻决策 · Ctrl+Enter")
        self.decide_button.clicked.connect(self.owner._trigger_decide_now)
        input_row.addWidget(self.decide_button, alignment=Qt.AlignmentFlag.AlignVCenter)
        self.send_button = self._icon_button("↑", "发送消息", filled=True)
        self.send_button.clicked.connect(self._submit_chat)
        input_row.addWidget(self.send_button, alignment=Qt.AlignmentFlag.AlignVCenter)
        layout.addWidget(self.input_bar)

    def _submit_chat(self) -> None:
        text = self.chat_entry.text().strip()
        if text:
            self.owner.enqueue_user_message(text)
            self.chat_entry.clear()

    def show_message(self, message: Any, badge: str) -> None:
        """保留所有对白字段，按自然阅读顺序呈现。"""
        anchor_point = self._current_anchor()
        content = (
            message.action.strip() or "我在这里，等你开始下一步。",
            message.warning.strip(),
            message.reason.strip(),
        )
        content_changed = content != self._dialogue_content
        geometry_changed = content_changed or not self.user_echo.isHidden()
        self._dialogue_content = content
        self._message = message
        self._thinking = False
        self.speaker.setText("白龙 · 局间换备" if badge == "SIDEBOARD" else "白龙")
        for label, text in (
            (self.action, content[0]),
            (self.warning, "留意：" + content[1]),
            (self.reason, content[2]),
        ):
            if label.text() != text:
                label.setText(text)
        self.warning.setVisible(bool(content[1]))
        self.reason.setVisible(bool(content[2]))
        self.timestamp.setText((message.timestamp or "")[:5])
        self._set_context(message.meta)
        self.user_echo.hide()
        self.avatar.set_state(badge)
        reviewing = (
            bool(self.owner._history) and self.owner._view_idx < len(self.owner._history) - 1
        )
        geometry_changed |= self.return_latest.isHidden() == reviewing
        self.return_latest.setVisible(reviewing)
        if self.owner.collapsed and badge not in ("INFO", "THINKING"):
            self.owner.collapsed = False
            self.bubble.show()
            geometry_changed = True
        if geometry_changed:
            self._pending_scroll_target = "top"
            self._request_fit(anchor_point)

    def _set_context(self, text: str) -> None:
        text = text.replace("\n", " · ").strip()
        self.context.setToolTip(text)
        shortened = self.context.fontMetrics().elidedText(text, Qt.TextElideMode.ElideRight, 245)
        self.context.setText(shortened)
        self.context.setVisible(bool(text))

    def set_status(self, text: str, thinking: bool) -> None:
        self._thinking = thinking
        if text:
            self._set_context(text)
        if thinking:
            self.avatar.set_state("THINKING")
            self._animate_typing()
        else:
            self.speaker.setText("白龙")
            self.avatar.set_state(self.owner._current_badge)

    def _animate_typing(self) -> None:
        if self._thinking:
            self._typing_phase = (self._typing_phase + 1) % 3
            self.speaker.setText("白龙在想" + "·" * (self._typing_phase + 1))

    def show_user_message(self, item: dict[str, Any]) -> None:
        anchor_point = self._current_anchor()
        self.user_echo.setText(
            "想听听这一拍的建议。" if item["kind"] == "decide_now" else item["text"]
        )
        self.user_echo.show()
        self.set_status("", True)
        if self.owner.collapsed:
            self.owner.collapsed = False
            self.bubble.show()
        self._pending_scroll_target = "bottom"
        self._request_fit(anchor_point)

    def set_collapsed(self, collapsed: bool) -> None:
        anchor_point = self._current_anchor()
        self.bubble.setVisible(not collapsed)
        self.fit_window(anchor_point=anchor_point)

    def apply_topmost(self, enabled: bool) -> None:
        visible = self.isVisible()
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, enabled)
        if visible:
            self.show()

    def apply_appearance(self) -> None:
        if self.avatar.scale != self.owner.pet_scale:
            anchor_point = self._current_anchor()
            self.avatar.set_scale(self.owner.pet_scale)
            self.fit_window(anchor_point=anchor_point)
        self.setWindowOpacity(self.owner.opacity)
        if self._appearance is not None:
            self._appearance.sync_values()

    def _avatar_anchor(self) -> QPoint:
        """读取角色脚底中心的屏幕坐标，不依赖窗口的边角或气泡尺寸。"""
        return self.avatar.mapToGlobal(QPoint(self.avatar.width() // 2, self.avatar.height() - 10))

    def _current_anchor(self) -> QPoint:
        """返回合并刷新前的角色屏幕坐标，避免布局暂态引起漂移。"""
        if self._pending_fit_anchor is not None:
            return QPoint(self._pending_fit_anchor)
        return self._avatar_anchor()

    def _request_fit(self, anchor_point: QPoint) -> None:
        """以 anchor_point 为固定坐标合并本轮更新，在最终布局完成前暂停绘制。"""
        if self._fit_timer.isActive():
            return
        self._pending_fit_anchor = QPoint(anchor_point)
        self.setUpdatesEnabled(False)
        self._fit_timer.start(0)

    def _flush_fit(self) -> None:
        """在下一轮事件中统一调整尺寸、位置与滚动条。"""
        anchor_point = self._pending_fit_anchor
        self._pending_fit_anchor = None
        self.fit_window(anchor_point=anchor_point)

    def _fit_dialogue_body(self) -> int:
        """按真实换行高度布置可见正文与旁聊，返回内容的逻辑像素高度。"""
        body_width = BUBBLE_WIDTH - 55
        visible = []
        for label in (self.action, self.warning, self.reason, self.user_echo):
            label.setFixedWidth(body_width - 5)
            if label.isHidden():
                continue
            height = max(1, label.heightForWidth(body_width - 5))
            label.setFixedHeight(height)
            visible.append(label)
        margins = self.body_layout.contentsMargins()
        height = (
            sum(label.height() for label in visible)
            + max(0, len(visible) - 1) * self.body_layout.spacing()
            + margins.top()
            + margins.bottom()
        )
        self.body.setFixedSize(body_width, max(1, height))
        self.body_layout.activate()
        return height

    def restore_anchor(self) -> None:
        """按角色脚底恢复位置，避免收起时保存的窗口左上角导致重启后角色移位。"""
        x, y = self.owner._prefs.get("avatar_x"), self.owner._prefs.get("avatar_y")
        if all(type(v) is int and -(2**31) <= v < 2**31 for v in (x, y)) and QApplication.screenAt(
            QPoint(x, y)
        ):
            self.fit_window(anchor_point=QPoint(x, y))

    def _arrange_bubble(self, anchor_point: QPoint) -> None:
        """靠近屏幕左侧时将气泡放到角色右边，保留角色原来的位置。"""
        available = self.screen().availableGeometry()
        left_room = anchor_point.x() - self.avatar.width() / 2 - available.left()
        right_room = available.right() - anchor_point.x() - self.avatar.width() / 2
        needed = BUBBLE_WIDTH + 22
        if self._bubble_on_left and left_room >= needed:
            return
        if not self._bubble_on_left and right_room >= needed:
            return
        on_left = left_room >= needed or (right_room < needed and left_room >= right_room)
        if on_left == self._bubble_on_left:
            return
        self._bubble_on_left = on_left
        self.layout_main.removeWidget(self.bubble)
        self.layout_main.removeWidget(self.avatar)
        if on_left:
            self.layout_main.addWidget(self.bubble, alignment=Qt.AlignmentFlag.AlignBottom)
            self.layout_main.addWidget(self.avatar, alignment=Qt.AlignmentFlag.AlignBottom)
        else:
            self.layout_main.addWidget(self.avatar, alignment=Qt.AlignmentFlag.AlignBottom)
            self.layout_main.addWidget(self.bubble, alignment=Qt.AlignmentFlag.AlignBottom)
        self.bubble.tail_on_right = on_left

    def fit_window(self, *, anchor: bool = True, anchor_point: QPoint | None = None) -> None:
        """约束正文高度并滚动完整内容，展开和收起始终固定角色的屏幕坐标。"""
        if self._fitting:
            return
        self._fitting = True
        try:
            if self._fit_timer.isActive():
                self._fit_timer.stop()
            if anchor and anchor_point is None:
                anchor_point = self._current_anchor()
            self._pending_fit_anchor = None
            available = self.screen().availableGeometry()
            if anchor_point is not None and not self.owner.collapsed:
                self._arrange_bubble(anchor_point)
            height = self._fit_dialogue_body() if not self.owner.collapsed else 0
            self.scroll.setFixedHeight(max(45, min(height, 460, available.height() - 210)))
            self.bubble.layout().activate()
            bubble_height = max(
                self.bubble.layout().sizeHint().height(),
                self.bubble.layout().totalHeightForWidth(BUBBLE_WIDTH),
            )
            self.bubble.setFixedHeight(bubble_height)
            width = self.avatar.width() + 20
            if not self.owner.collapsed:
                width += BUBBLE_WIDTH
            height = max(self.avatar.height(), 0 if self.owner.collapsed else bubble_height) + 24
            alignment = Qt.AlignmentFlag.AlignBottom
            if anchor_point is not None:
                below = available.bottom() - (anchor_point.y() - self.avatar.height() - 2) - 6
                above = anchor_point.y() - available.top() + 12
                minimum_height = (
                    max(self.avatar.height(), bubble_height - self.scroll.height() + 45) + 24
                )
                # 上方足以容纳输入栏时优先缩小正文，避免新消息令输入栏上下跳动。
                if above < minimum_height and below > above:
                    alignment = Qt.AlignmentFlag.AlignTop
                room = below if alignment == Qt.AlignmentFlag.AlignTop else above
                limit = max(minimum_height, room)
                if height > limit and not self.owner.collapsed:
                    self.scroll.setFixedHeight(max(45, self.scroll.height() - height + limit))
                    self.bubble.layout().activate()
                    bubble_height = self.bubble.layout().sizeHint().height()
                    self.bubble.setFixedHeight(bubble_height)
                    height = max(self.avatar.height(), bubble_height) + 24
            self.layout_main.setAlignment(self.avatar, alignment)
            self.layout_main.setAlignment(self.bubble, alignment)
            self.layout_main.invalidate()
            self.resize(width, height)
            self.layout_main.activate()
            self.bubble.tail_y = (
                self.avatar.y() + round(100 * self.owner.pet_scale) - self.bubble.y()
            )
            self.bubble.update()
            if anchor_point is not None:
                local_point = self.avatar.mapTo(
                    self, QPoint(self.avatar.width() // 2, self.avatar.height() - 10)
                )
                self.move(self._clamped_position(anchor_point - local_point))
            if self._pending_scroll_target is not None:
                scrollbar = self.scroll.verticalScrollBar()
                scrollbar.setValue(
                    scrollbar.maximum() if self._pending_scroll_target == "bottom" else 0
                )
                self._pending_scroll_target = None
        finally:
            self._fitting = False
            self.setUpdatesEnabled(True)

    def _clamped_position(self, point: QPoint) -> QPoint:
        available = self.screen().availableGeometry()
        return QPoint(
            max(available.left() + 6, min(point.x(), available.right() - self.width() - 6)),
            max(available.top() + 6, min(point.y(), available.bottom() - self.height() - 6)),
        )

    def _begin_drag(self, point: QPoint) -> None:
        self._drag_origin, self._position_origin = point, self.pos()

    def _continue_drag(self, point: QPoint) -> None:
        if self._drag_origin is not None:
            previous_position = self.pos()
            self.move(self._clamped_position(self._position_origin + point - self._drag_origin))
            if self._pending_fit_anchor is not None:
                self._pending_fit_anchor += self.pos() - previous_position

    def _end_drag(self) -> None:
        self._drag_origin = None
        self.owner._persist_prefs()

    def mousePressEvent(self, event: Any) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._begin_drag(event.globalPosition().toPoint())

    def mouseMoveEvent(self, event: Any) -> None:
        if event.buttons() & Qt.MouseButton.LeftButton:
            self._continue_drag(event.globalPosition().toPoint())

    def mouseReleaseEvent(self, _event: Any) -> None:
        self._end_drag()

    def show_menu(self, point: QPoint) -> None:
        """将窗口操作集中到一个入口，不占用日常对白空间。"""
        self._drag_origin = None
        menu = QMenu(self)
        menu.setStyleSheet(
            "QMenu {background: #FCFAFE; color: #786185; border: 1px solid #E5D8EF; padding: 6px;}"
            "QMenu::item {padding: 7px 20px; border-radius: 5px;}"
            "QMenu::item:selected {background: #EFE5F7;}"
        )
        menu.addAction("对话记录…", self.show_history)
        menu.addAction("外观设置…", self.show_appearance)
        menu.addSeparator()
        pin = menu.addAction("始终置顶")
        pin.setCheckable(True)
        pin.setChecked(self.owner.always_on_top)
        pin.triggered.connect(self.owner.set_always_on_top)
        menu.addAction(
            "展开对话" if self.owner.collapsed else "收起对话",
            lambda: self.owner.set_collapsed(not self.owner.collapsed),
        )
        menu.addAction("立刻决策", self.owner._trigger_decide_now)
        menu.addSeparator()
        menu.addAction("关闭桌宠", self.owner.shutdown)
        menu.exec(point)

    def show_appearance(self) -> None:
        if self._appearance is None:
            self._appearance = AppearanceDialog(self)
        self._appearance.sync_values()
        self._appearance.show()
        self._appearance.raise_()
        self._appearance.activateWindow()

    def show_history(self) -> None:
        """在独立对话记录窗口展示最近二十条完整建议，可选择回看。"""
        if self._history_dialog is not None:
            self._history_dialog.close()
        dialog = QDialog(self, Qt.WindowType.Tool)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.finished.connect(self._history_closed)
        dialog.setWindowTitle("和白龙的对话")
        dialog.resize(420, 510)
        dialog.setStyleSheet(
            "QDialog {background: #FCFAFE;} QScrollArea {border: 0; background: transparent;}"
        )
        layout = QVBoxLayout(dialog)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        container = QWidget()
        container.setStyleSheet("background: #FCFAFE;")
        messages = QVBoxLayout(container)
        messages.setContentsMargins(13, 12, 13, 12)
        messages.setSpacing(18)
        if not self.owner._history:
            messages.addWidget(
                _text_label("还没有对话记录，等下一条建议到来吧。", color=MUTED_COLOR, size=13)
            )
        for message in self.owner._history:
            messages.addWidget(_text_label(f"白龙 · {message.timestamp}", color="#AD94BD", size=11))
            messages.addWidget(_text_label(message.action, size=13))
            if message.warning:
                messages.addWidget(
                    _text_label("留意：" + message.warning, color="#B07866", size=12)
                )
            if message.reason:
                messages.addWidget(_text_label(message.reason, color=MUTED_COLOR, size=12))
            if message.meta:
                messages.addWidget(_text_label(message.meta, color=MUTED_COLOR, size=11))
            view = QPushButton("查看这条")
            view.setStyleSheet(
                "color: #A17BBC; border: 0; text-align: left; background: transparent;"
            )
            view.clicked.connect(
                lambda _checked=False, item=message: self._view_history(item, dialog)
            )
            messages.addWidget(view)
        messages.addStretch()
        scroll.setWidget(container)
        layout.addWidget(scroll)
        dialog.show()
        dialog.raise_()
        self._history_dialog = dialog

    def _history_closed(self, _result: int) -> None:
        self._history_dialog = None

    def _view_history(self, message: Any, dialog: QDialog) -> None:
        """按消息对象回看，列表滚动淘汰旧消息后仍可查看打开窗口时的内容。"""
        self.owner._view_idx = next(
            (i for i, item in enumerate(self.owner._history) if item is message), -1
        )
        self.owner._render_message(message, record_history=False)
        self.owner.set_collapsed(False)
        dialog.close()

    def focus_chat(self) -> None:
        self.owner.set_collapsed(False)
        self.show()
        self.raise_()
        self.activateWindow()
        self.chat_entry.setFocus(Qt.FocusReason.ShortcutFocusReason)

    def _return_to_game(self) -> None:
        self.chat_entry.clearFocus()
        self.owner._return_focus_to_mtga()

    def closeEvent(self, event: Any) -> None:
        if not self.owner._shutting_down:
            event.ignore()
            self.owner.shutdown()
        else:
            event.accept()


def create_application() -> QApplication:
    """延迟创建 GUI 应用，使 MCP 服务无需加载 Qt。"""
    application = QApplication.instance() or QApplication([])
    application.setFont(QFont("Microsoft YaHei UI", 10))
    application.setQuitOnLastWindowClosed(False)
    return application
