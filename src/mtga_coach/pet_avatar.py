"""使用 Qt 直接合成带 Alpha 的白龙立绘，支持平滑缩放、眨眼与拖动。"""

from __future__ import annotations

import math
import time
from collections import OrderedDict
from typing import Any

from PIL import Image
from PySide6.QtCore import QPoint, QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QImage, QPainter, QPixmap
from PySide6.QtWidgets import QWidget

from mtga_coach.pet_states import ASSET_DIR, PET_STATES, SPRITE_HEIGHT, SPRITE_WIDTH


class PetAvatar(QWidget):
    """独立的透明角色控件，边缘直接与桌面合成，不使用颜色键或底色。"""

    clicked = Signal()
    drag_started = Signal(QPoint)
    dragged = Signal(QPoint)
    drag_finished = Signal()
    context_requested = Signal(QPoint)

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        self.setToolTip("点击收起或展开对白 · 拖动移动 · 右键设置")
        self.sources: dict[str, Image.Image] = {}
        for name in (
            "neutral",
            "thinking",
            "warning",
            "happy",
            "wink",
            "determined",
            "blink",
            "sleep",
        ):
            with Image.open(ASSET_DIR / f"{name}.png") as source:
                self.sources[name] = source.convert("RGBA")
        self._scaled_cache: OrderedDict[tuple[str, int, int, float], QPixmap] = OrderedDict()
        self.scale = 1.0
        self.state = "INFO"
        self._started_at = time.monotonic()
        self._state_started_at = self._started_at
        self._pressed: QPoint | None = None
        self._moved = False
        self._timer = QTimer(self)
        self._timer.timeout.connect(self.update)
        self._timer.start(80)
        self.set_scale(1.0)

    def set_scale(self, value: float) -> None:
        """按逻辑尺寸缩放，绘制时使用高分辨率图片和平滑插值。"""
        self.scale = max(0.5, min(2.0, float(value)))
        self.setFixedSize(
            round(SPRITE_WIDTH * self.scale) + 20, round(SPRITE_HEIGHT * self.scale) + 22
        )
        self.update()

    def set_state(self, badge: str) -> None:
        """切换表情，保留真实消息状态，未知类型回到待机。"""
        state = badge if badge in PET_STATES else "INFO"
        if self.state != state:
            self.state = state
            self._state_started_at = time.monotonic()
        self.update()

    def _scaled_frame(self, name: str) -> QPixmap:
        """按实际屏幕像素预采样，避免直接缩小绘制造成发丝和细线闪烁。"""
        ratio = self.devicePixelRatioF()
        width = max(1, round(SPRITE_WIDTH * self.scale * ratio))
        height = max(1, round(SPRITE_HEIGHT * self.scale * ratio))
        key = name, width, height, round(ratio, 3)
        if key in self._scaled_cache:
            self._scaled_cache.move_to_end(key)
            return self._scaled_cache[key]
        # 预乘 Alpha 后进行面积预滤波与 Lanczos 采样，保留边缘颜色。
        image = (
            self.sources[name]
            .convert("RGBa")
            .resize((width, height), Image.Resampling.LANCZOS, reducing_gap=1.0)
            .convert("RGBA")
        )
        buffer = image.tobytes()
        raster = QImage(buffer, width, height, width * 4, QImage.Format.Format_RGBA8888).copy()
        pixmap = QPixmap.fromImage(raster)
        pixmap.setDevicePixelRatio(ratio)
        self._scaled_cache[key] = pixmap
        while len(self._scaled_cache) > 16:
            self._scaled_cache.popitem(last=False)
        return pixmap

    def paintEvent(self, _event: Any) -> None:
        """直接绘制原始 RGBA 图像，保持边缘半透明和柔和的待机动画。"""
        now = time.monotonic()
        elapsed = now - self._started_at
        expression, accent = PET_STATES[self.state]
        blink = (now - self._state_started_at) % 4.8 > 4.66
        frame = "blink" if blink and expression not in ("happy", "sleep") else expression
        painter = QPainter(self)
        painter.setRenderHints(
            QPainter.RenderHint.Antialiasing | QPainter.RenderHint.SmoothPixmapTransform
        )
        pixmap = self._scaled_frame(frame)
        ratio = self.devicePixelRatioF()
        width, height = pixmap.width() / ratio, pixmap.height() / ratio
        y = self.height() - height - 9 + math.sin(elapsed * 1.6) * 1.2 * self.scale
        x = round((self.width() - width) / 2 * ratio) / ratio
        y = round(y * ratio) / ratio
        painter.drawPixmap(QPointF(x, y), pixmap)
        color = QColor(accent)
        color.setAlpha(105)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(color)
        for index, (x, y_offset, radius) in enumerate(((15, 78, 1.8), (205, 126, 1.2))):
            y_offset += math.sin(elapsed * 1.2 + index) * 3
            painter.drawEllipse(
                QRectF(x * self.scale, y + y_offset * self.scale, radius * 2, radius * 2)
            )

    def mousePressEvent(self, event: Any) -> None:
        if event.button() == Qt.MouseButton.RightButton:
            self._pressed = None
            self.context_requested.emit(event.globalPosition().toPoint())
            return
        if event.button() == Qt.MouseButton.LeftButton:
            self._pressed = event.globalPosition().toPoint()
            self._moved = False
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            self.drag_started.emit(self._pressed)

    def mouseMoveEvent(self, event: Any) -> None:
        if self._pressed is not None and event.buttons() & Qt.MouseButton.LeftButton:
            point = event.globalPosition().toPoint()
            self._moved |= (point - self._pressed).manhattanLength() > 5
            self.dragged.emit(point)

    def mouseReleaseEvent(self, event: Any) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._pressed is not None:
            self.drag_finished.emit()
            if not self._moved:
                self.clicked.emit()
            self._pressed = None
            self.setCursor(Qt.CursorShape.OpenHandCursor)
