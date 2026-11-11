"""System tray presentation; all actions delegate to MainWindow."""

from __future__ import annotations

from PyQt6.QtCore import QObject, QTimer
from PyQt6.QtGui import QAction, QIcon
from PyQt6.QtWidgets import QMenu, QSystemTrayIcon

from core.engine import STATE_PAUSED, STATE_RUNNING
from core.i18n import tr
from core.utils import get_resource_path


class TrayController(QObject):
    """A thin tray icon wrapper around the existing window/engine APIs."""

    def __init__(self, window, engine, parent=None):
        super().__init__(parent)
        self.window = window
        self.engine = engine
        icon_path = get_resource_path("assets/app/icon.png")
        icon = QIcon(str(icon_path)) if icon_path.exists() else QIcon()
        self.tray = QSystemTrayIcon(icon, self)
        self.tray.setToolTip(tr("app_title"))

        self.menu = QMenu()
        self.act_title = QAction(tr("app_title"), self.menu)
        self.act_title.setEnabled(False)
        self.act_show = QAction(tr("tray_show"), self.menu)
        self.act_pause = QAction(tr("tray_pause"), self.menu)
        self.act_resume = QAction(tr("tray_resume"), self.menu)
        self.act_quit = QAction(tr("tray_quit"), self.menu)
        self.act_show.triggered.connect(self.window.show_from_tray)
        self.act_pause.triggered.connect(self.window.toggle_pause_engine)
        self.act_resume.triggered.connect(self.window.toggle_resume_engine)
        self.act_quit.triggered.connect(self.window.request_quit)
        self.menu.addAction(self.act_title)
        self.menu.addSeparator()
        self.menu.addAction(self.act_show)
        self.menu.addAction(self.act_pause)
        self.menu.addAction(self.act_resume)
        self.menu.addSeparator()
        self.menu.addAction(self.act_quit)
        self.tray.setContextMenu(self.menu)
        self.tray.activated.connect(self._on_activated)

        self._timer = QTimer(self)
        self._timer.setInterval(500)
        self._timer.timeout.connect(self.refresh)
        self._timer.start()
        self.refresh()

    @staticmethod
    def available() -> bool:
        return QSystemTrayIcon.isSystemTrayAvailable()

    def show(self) -> None:
        self.tray.show()

    def hide(self) -> None:
        self.tray.hide()

    def stop(self) -> None:
        self._timer.stop()
        self.tray.hide()
        self.tray.deleteLater()

    def retranslate(self) -> None:
        self.tray.setToolTip(tr("app_title"))
        self.act_title.setText(tr("app_title"))
        self.act_show.setText(tr("tray_show"))
        self.act_pause.setText(tr("tray_pause"))
        self.act_resume.setText(tr("tray_resume"))
        self.act_quit.setText(tr("tray_quit"))

    def refresh(self) -> None:
        state = getattr(self.engine, "state", "idle")
        self.act_pause.setEnabled(state == STATE_RUNNING)
        self.act_resume.setEnabled(state == STATE_PAUSED)

    def _on_activated(self, reason):
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self.window.show_from_tray()
