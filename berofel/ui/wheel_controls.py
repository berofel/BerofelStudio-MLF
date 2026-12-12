"""Restrict wheel input to scrolling the editor's content."""

from PySide6.QtCore import QEvent, QObject, QPoint, QPointF, Qt
from PySide6.QtGui import QWheelEvent
from PySide6.QtWidgets import (
    QAbstractButton, QAbstractScrollArea, QAbstractSlider, QAbstractSpinBox,
    QApplication, QComboBox, QGraphicsView, QLineEdit, QMenu, QMenuBar,
    QTabBar, QWidget,
)


_CONTROLS = (QAbstractButton, QAbstractSlider, QAbstractSpinBox, QComboBox,
             QLineEdit, QMenu, QMenuBar, QTabBar)


def _over_control(widget):
    while widget is not None:
        if isinstance(widget, _CONTROLS):
            return True
        widget = widget.parentWidget()
    return False


def _scroll_area(widget, horizontal):
    while widget is not None:
        if isinstance(widget, QAbstractScrollArea):
            area = getattr(widget, '_wheel_scroll_target', widget)
            bar = area.horizontalScrollBar() if horizontal else area.verticalScrollBar()
            if bar.isEnabled() and bar.maximum() > bar.minimum():
                return area, bar
        widget = widget.parentWidget()
    return None, None


def _delta(point, horizontal):
    return (point.x() or point.y()) if horizontal else (point.y() or point.x())


class _WheelNavigationFilter(QObject):
    def eventFilter(self, receiver, event):
        if event.type() != QEvent.Type.Wheel or not isinstance(receiver, QWidget):
            return False
        event.accept()
        hovered = QApplication.widgetAt(event.globalPosition().toPoint())
        if _over_control(receiver) or _over_control(hovered):
            return True
        modifiers = event.modifiers()
        if modifiers & (Qt.KeyboardModifier.AltModifier | Qt.KeyboardModifier.MetaModifier):
            return True
        horizontal = bool(modifiers & Qt.KeyboardModifier.ControlModifier)
        area, bar = _scroll_area(hovered or receiver, horizontal)
        if bar is None:
            return True
        pixels = _delta(event.pixelDelta(), horizontal)
        angle = _delta(event.angleDelta(), horizontal)
        if isinstance(area, QGraphicsView):
            # The timeline's scrollbars use scene pixels.
            bar.setValue(bar.value() - (pixels or angle))
        elif pixels:
            extent = area.viewport().width() if horizontal else area.viewport().height()
            units = round(pixels * bar.pageStep() / max(1, extent))
            bar.setValue(bar.value() - (units or (1 if pixels > 0 else -1)))
        elif angle:
            # Let Qt apply the platform's wheel speed and accumulate partial notches.
            position = QPointF(bar.mapFromGlobal(event.globalPosition().toPoint()))
            delta = QPoint(angle, 0) if horizontal else QPoint(0, angle)
            scroll = QWheelEvent(position, event.globalPosition(), QPoint(), delta,
                                 event.buttons(), Qt.KeyboardModifier.NoModifier,
                                 event.phase(), event.inverted())
            bar.wheelEvent(scroll)
        return True


def install_wheel_policy(app):
    """Install once for all windows, panels and dialogs owned by the editor."""
    if not hasattr(app, '_editor_wheel_filter'):
        app._editor_wheel_filter = _WheelNavigationFilter(app)
        app.installEventFilter(app._editor_wheel_filter)
