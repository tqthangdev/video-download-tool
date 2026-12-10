import asyncio
import inspect
import os
import platform
import subprocess
import threading
from pathlib import Path

from qasync import asyncSlot

from PyQt6.QtGui import QAction, QActionGroup, QCursor, QIcon
from PyQt6.QtWidgets import (
    QSplitter,
    QApplication,
    QDialog,
    QFileDialog,
    QMenuBar,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)
from PyQt6.QtCore import QSettings, QTimer, Qt, QEvent

from gui.panels.ui_left import LeftPanel
from gui.panels.ui_right import RightPanel
from gui.dialogs.about_dialog import AboutDialog
from gui.dialogs.restore_dialog import RestoreDialog
from gui.dialogs.session_dialog import SessionDialog
from gui.dialogs.setting_dialog import SettingDialog
from gui.dialogs.extension_dialog import ExtensionDialog
from gui.dialogs.version_dialog import VersionDialog
from gui.dialogs.import_result_dialog import ImportResultDialog
from gui.common.cursor_utils import apply_pointer_cursors
from gui.common.theme import THEMES, apply_theme, current_theme
from gui.panels.video_preview import fetch_thumbnail_bytes
from core.logger import logger
from core.i18n import tr, add_listener, get_lang, set_lang
from core.download.format_selector import build_choices, select_audio_format, select_default_format
from core.storage.job_manager import STATUS_DONE, STATUS_INVALID, Job
from core.errors import ApplicationError
from core.updater.installer import spawn_updater
from core.utils import CONFIG, get_resource_path, save_config

# Importing is one extraction per link, so a file above this many links asks
# for confirmation before it starts.
IMPORT_CONFIRM_THRESHOLD = 0


class MainWindow(QWidget):

    def __init__(self, engine):
        super().__init__()

        icon_path = get_resource_path("assets/app/icon.png")
        if icon_path.exists():
            self.setWindowIcon(QIcon(str(icon_path)))

        logger.info("GUI INIT OK")

        self.engine = engine
        self.settings = QSettings("VideoDownloadTool", "VideoDownloadTool")

        set_lang(CONFIG.get("language", "vi"))

        self.setWindowTitle(tr("app_title"))
        self.setMinimumSize(760, 560)
        self.resize(900, 650)
        screen = self.screen().availableGeometry()
        window = self.frameGeometry()
        window.moveCenter(screen.center())
        self.move(window.topLeft())

        self._video_info = None
        self._choices = []
        self._pending_update = None
        self._closing = False
        self._quit_requested = False
        self._shutting_down = False
        self._shutdown_task = None
        self._cleanup_done = False
        self._shutdown_cancelled = False
        self._shutdown_seconds_left = 0
        self._background_start = False
        self._restore_pending = False
        self._restore_prompted = False
        self._restore_attempted = False
        # Filled by ApplicationRuntime.
        self.runtime = None
        self.bridge = None
        self.extension_service = None
        self.tray = None

        self.init_ui()
        # Otherwise Qt gives the first input (the URL box) the focus on startup.
        self.setFocus()
        self._update_buttons()
        self._update_session_label()

    # =========================
    # UI SETUP
    # =========================
    def init_ui(self):
        root = QVBoxLayout()
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        root.addWidget(self._build_menu_bar())

        splitter = QSplitter(Qt.Orientation.Horizontal)

        self.left = LeftPanel(self.settings)
        self.right = RightPanel()

        splitter.addWidget(self.left)
        splitter.addWidget(self.right)
        splitter.setChildrenCollapsible(False)
        splitter.setHandleWidth(8)
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([450, 450])
        root.addWidget(splitter, 1)
        self.setLayout(root)

        self.left.btn_paste.clicked.connect(self.on_paste_url)
        self.left.btn_add.clicked.connect(self.add_queue)
        self.left.auto_mp3_cb.toggled.connect(self._on_auto_mp3_toggled)

        self.right.btn_start.clicked.connect(self.start_engine)
        self.right.btn_resume.clicked.connect(self.toggle_resume_engine)
        self.right.btn_pause.clicked.connect(self.toggle_pause_engine)
        self.right.deleteRequested.connect(self.delete_job)
        self.right.queueChanged.connect(self._update_buttons)
        self.engine.progress.connect(self.right.update_progress)
        self.engine.finished.connect(self._update_buttons)
        self.engine.finished.connect(self._on_engine_finished)
        self.engine.tor_failed.connect(self._on_tor_failed)

        self._apply_cursors()
        add_listener(self._retranslate)

        QTimer.singleShot(100, self._start_restore)

    # =========================
    # MENU BAR
    # =========================
    def _build_menu_bar(self) -> QMenuBar:
        bar = QMenuBar()
        self.menu = bar.addMenu(tr("menu_title"))

        self.menu_queue = self.menu.addMenu(tr("queue"))

        self.act_import = QAction(tr("import_links"), self)
        self.act_import.setShortcut("Ctrl+I")
        self.act_import.triggered.connect(self.import_links)
        self.menu_queue.addAction(self.act_import)

        self.act_export = QAction(tr("export_links"), self)
        self.act_export.setShortcut("Ctrl+P")
        self.act_export.triggered.connect(self.export_links)
        self.menu_queue.addAction(self.act_export)

        self.act_clear_queue = QAction(tr("clear_queue"), self)
        self.act_clear_queue.setShortcut("Ctrl+L")
        self.act_clear_queue.triggered.connect(self.clear_queue)
        self.menu_queue.addAction(self.act_clear_queue)

        self.menu.addSeparator()

        self.menu_sessions = self.menu.addMenu(tr("sessions_title"))

        self.act_session_new = QAction(tr("session_new"), self)
        self.act_session_new.setShortcut("Ctrl+N")
        self.act_session_new.triggered.connect(self._on_session_new)
        self.menu_sessions.addAction(self.act_session_new)

        # Filled on demand so it always reflects the stored sessions.
        self.menu_session_list = self.menu_sessions.addMenu(tr("session_list"))
        self.menu_session_list.aboutToShow.connect(self._populate_session_menu)

        self.act_session_manage = QAction(tr("session_manage"), self)
        self.act_session_manage.setShortcut("Ctrl+M")
        self.act_session_manage.triggered.connect(self.open_sessions)
        self.menu_sessions.addAction(self.act_session_manage)

        self.menu_language = self.menu.addMenu(tr("language_label"))
        self.act_lang = {}
        for code in ("vi", "en"):
            action = QAction(tr(f"lang_{code}"), self)
            action.setCheckable(True)
            action.triggered.connect(lambda _checked=False, c=code: self._set_language(c))
            self.menu_language.addAction(action)
            self.act_lang[code] = action
        self._sync_language_checks()

        self.menu_theme = self.menu.addMenu(tr("theme"))
        self.act_theme = {}
        for name in THEMES:
            action = QAction(tr(f"theme_{name}"), self)
            action.setCheckable(True)
            action.triggered.connect(lambda _checked=False, n=name: self._set_theme(n))
            self.menu_theme.addAction(action)
            self.act_theme[name] = action
        self._sync_theme_checks()

        self.menu.addSeparator()

        self.menu_proxy = self.menu.addMenu(tr("proxy_label"))
        self.proxy_group = QActionGroup(self)
        self.proxy_group.setExclusive(True)
        self.act_proxy = {}
        for mode in ("auto", "on", "off"):
            action = QAction(tr(f"proxy_{mode}"), self)
            action.setCheckable(True)
            action.triggered.connect(
                lambda _checked=False, mode=mode: self._set_proxy_mode(mode)
            )
            self.proxy_group.addAction(action)
            self.menu_proxy.addAction(action)
            self.act_proxy[mode] = action
        self._sync_proxy_checks()

        self.menu_extension = self.menu.addMenu(tr("extension_menu"))
        self.act_extension_config = QAction(tr("extension_config"), self)
        self.act_extension_config.triggered.connect(self.open_extension_config)
        self.menu_extension.addAction(self.act_extension_config)

        self.act_settings = QAction(tr("settings"), self)
        self.act_settings.setShortcut("Ctrl+S")
        self.act_settings.triggered.connect(self.open_settings)
        self.menu.addAction(self.act_settings)

        self.menu.addSeparator()

        self.act_about = QAction(tr("about"), self)
        self.act_about.triggered.connect(self.open_about)
        self.menu.addAction(self.act_about)

        self.act_quit = QAction(tr("quit"), self)
        self.act_quit.setShortcut("Ctrl+Q")
        self.act_quit.triggered.connect(self.request_quit)
        self.menu.addAction(self.act_quit)

        return bar

    # =========================
    # IMPORT / EXPORT LINKS
    # =========================
    @asyncSlot()
    async def import_links(self):
        # DontUseNativeDialog: the GTK platform theme some Linux desktops ship
        # hands back an empty 100x30 window for the native dialog, so Qt's own
        # (themed) dialog is used instead.
        path, _ = QFileDialog.getOpenFileName(
            self,
            tr("file_pick_title"),
            "",
            f"{tr('all_files')} (*)",
            "",
            QFileDialog.Option.DontUseNativeDialog,
        )
        if path:
            await self.add_jobs_from_file(path)

    def export_links(self):
        urls = self.right.queue_urls()
        if not urls:
            self._show_message(tr("notify"), tr("export_empty"))
            return

        path, _ = QFileDialog.getSaveFileName(
            self,
            tr("export_dialog_title"),
            "export_queue_link.txt",
            f"{tr('all_files')} (*)",
            "",
            QFileDialog.Option.DontUseNativeDialog,
        )

        if not path:
            return

        if Path(path).suffix.lower() != ".txt":
            path += ".txt"

        try:
            Path(path).write_text("\n".join(urls) + "\n", encoding="utf-8")
        except OSError as exc:
            self._show_message(
                tr("error"), tr("export_failed").format(error=exc), critical=True
            )
            return

        self._show_message(tr("notify"), tr("export_done").format(count=len(urls)))

    # =========================
    # CLEAR QUEUE
    # =========================
    @asyncSlot()
    async def clear_queue(self):
        urls = self.right.queue_urls()
        if not urls:
            self._show_message(tr("notify"), tr("export_empty"))
            return

        box = QMessageBox(self)
        box.setWindowTitle(tr("clear_queue_confirm_title"))
        box.setText(tr("clear_queue_confirm_text"))
        box.setIcon(QMessageBox.Icon.Warning)
        btn_yes = box.addButton(tr("yes"), QMessageBox.ButtonRole.YesRole)
        btn_no = box.addButton(tr("no"), QMessageBox.ButtonRole.NoRole)
        box.setDefaultButton(btn_no)
        box.exec()

        if box.clickedButton() is not btn_yes:
            return

        await self.engine.clear_queue()
        self.right.clear_queue()
        self._update_buttons()

    # =========================
    # LANGUAGE
    # =========================
    def _set_language(self, code: str):
        if code == get_lang():
            return
        CONFIG["language"] = code
        save_config(CONFIG)
        set_lang(code)
        self._sync_language_checks()

    def _sync_language_checks(self):
        for code, action in self.act_lang.items():
            action.setChecked(get_lang() == code)

    # =========================
    # THEME
    # =========================
    def _set_theme(self, name: str):
        if name == current_theme():
            return
        CONFIG["theme"] = name
        save_config(CONFIG)
        apply_theme(name)
        self._sync_theme_checks()
        # The queue rows are painted by hand, so they need a repaint to pick up
        # the new palette.
        self.right.queue_list.viewport().update()
        self.left.preview.refresh_placeholder()

    def _sync_theme_checks(self):
        for name, action in self.act_theme.items():
            action.setChecked(current_theme() == name)

    # =========================
    # PROXY (TOR)
    # =========================
    def _set_proxy_mode(self, mode: str):
        mode = mode if mode in ("auto", "on", "off") else "auto"
        CONFIG["proxy_mode"] = mode
        if not save_config(CONFIG):
            self._show_message(tr("error"), tr("save_error"), critical=True)

        self.engine.set_proxy_mode(mode)
        self._sync_proxy_checks()

    def _on_tor_failed(self, _reason: str):
        if CONFIG.get("proxy_mode", "auto") == "off":
            return
        self._show_message(tr("proxy_label"), tr("proxy_tor_unavailable"))

    def _sync_proxy_checks(self):
        mode = str(CONFIG.get("proxy_mode", "auto")).lower()
        if mode not in self.act_proxy:
            mode = "auto"
        for key, action in self.act_proxy.items():
            action.setChecked(key == mode)

    # =========================
    # SETTINGS / ABOUT
    # =========================
    def open_settings(self):
        SettingDialog(self, self.engine.network).exec()
        self._on_network_settings_changed()
        self._sync_download_path()

    def open_extension_config(self):
        dialog = ExtensionDialog(self, runtime=self.runtime)
        accepted = dialog.exec() == QDialog.DialogCode.Accepted
        if accepted and self.runtime is not None and not self._shutting_down:
            asyncio.ensure_future(self._restart_extension_after_config())

    async def _restart_extension_after_config(self):
        runtime = self.runtime
        if runtime is None:
            return
        try:
            await runtime.restart_extension()
        except Exception:
            logger.exception("Failed to restart the extension bridge")
            self._show_message(
                tr("extension_config_title"),
                ExtensionDialog.status_text("stopped"),
                critical=True,
            )
            return
        status = runtime.status
        if status in ("listening", "disabled"):
            return
        self._show_message(
            tr("extension_config_title"),
            ExtensionDialog.status_text(status),
            critical=True,
        )

    def _sync_download_path(self):
        """Apply a path changed in Settings to the active left panel + queue."""
        new_path = str(CONFIG.get("download_path") or "").strip()
        if not new_path or new_path == self.left.path_input.text().strip():
            return
        self.left.set_path(new_path)
        asyncio.ensure_future(self.engine.sync_paths(new_path))

    def open_about(self):
        AboutDialog(self, on_check_version=self.open_version).exec()

    def open_version(self):
        """Check for a new build; once one is staged, apply it and restart."""
        dialog = VersionDialog(self)
        dialog.exec()
        if dialog.staged_root is not None:
            self._pending_update = (dialog.staged_root, dialog.staged_version)
            asyncio.ensure_future(self._apply_pending_update())

    def _start_restore(self):
        # The initial startup timer and the tray Show path can both reach this
        # method. Only one restore attempt is allowed per launch.
        if self._restore_attempted:
            return

        # A protocol/background launch must not be blocked by a modal. The
        # prompt is deferred until the user explicitly shows the window.
        if self._background_start and not self._restore_prompted:
            self._restore_pending = True
            return

        self._restore_attempted = True

        # Ask first: only run restore_session when the user wants the previous
        # session back (feedback.md #4). Nothing to ask when there is nothing
        # to restore.
        if not self.engine.db.get_restorable_jobs():
            return

        box = QMessageBox(self)
        box.setWindowTitle(tr("session_restore_confirm_title"))
        box.setText(tr("session_restore_confirm_text"))
        box.setIcon(QMessageBox.Icon.Question)
        btn_yes = box.addButton(tr("yes"), QMessageBox.ButtonRole.YesRole)
        btn_no = box.addButton(tr("no"), QMessageBox.ButtonRole.NoRole)
        box.setDefaultButton(btn_yes)
        box.exec()

        if box.clickedButton() is not btn_yes:
            # Declining starts a fresh session; the previous one stays saved and
            # can be picked from the sessions dialog (feedback.md #2).
            info = self.engine.create_session()
            self.engine.activate_session(info.id, self._base_path())
            self.right.clear_queue()
            self._update_session_label()
            return

        self.restore_modal = RestoreDialog(self)
        self.restore_modal.show()
        QTimer.singleShot(0, self._run_restore)

    def _run_restore(self):
        task = asyncio.ensure_future(self._restore_session())
        task.add_done_callback(self._restore_finished)

    def _restore_finished(self, future):
        try:
            future.result()
        except Exception:
            logger.exception("Failed to restore session")
        finally:
            if getattr(self, "restore_modal", None):
                self.restore_modal.done(QDialog.DialogCode.Accepted)
                self.restore_modal.deleteLater()
                self.restore_modal = None

    def _retranslate(self):
        self.setWindowTitle(tr("app_title"))
        self.menu.setTitle(tr("menu_title"))
        self.act_import.setText(tr("import_links"))
        self.act_export.setText(tr("export_links"))
        self.act_clear_queue.setText(tr("clear_queue"))
        self.menu_sessions.setTitle(tr("sessions_title"))
        self.act_session_new.setText(tr("session_new"))
        self.menu_session_list.setTitle(tr("session_list"))
        self.act_session_manage.setText(tr("session_manage"))
        self.menu_language.setTitle(tr("language_label"))
        for code, action in self.act_lang.items():
            action.setText(tr(f"lang_{code}"))
        self._sync_language_checks()
        self.menu_theme.setTitle(tr("theme"))
        for name, action in self.act_theme.items():
            action.setText(tr(f"theme_{name}"))
        self._sync_theme_checks()
        self.menu_proxy.setTitle(tr("proxy_label"))
        for key, action in self.act_proxy.items():
            action.setText(tr(f"proxy_{key}"))
        self._sync_proxy_checks()
        self.act_settings.setText(tr("settings"))
        self.menu_extension.setTitle(tr("extension_menu"))
        self.act_extension_config.setText(tr("extension_config"))
        self.act_about.setText(tr("about"))
        self.act_quit.setText(tr("quit"))
        self.left.retranslate()
        self.right.retranslate()
        if self.tray is not None:
            self.tray.retranslate()
        self._update_buttons()

    def _apply_cursors(self):
        apply_pointer_cursors(self, event_filter=self)

    def eventFilter(self, obj, event):
        if isinstance(obj, QPushButton) and event.type() == QEvent.Type.EnabledChange:
            cursor = (
                QCursor(Qt.CursorShape.ForbiddenCursor)
                if not obj.isEnabled()
                else QCursor(Qt.CursorShape.PointingHandCursor)
            )
            obj.setCursor(cursor)
        return super().eventFilter(obj, event)

    # =========================
    # PASTE URL -> PREVIEW
    # =========================
    @asyncSlot()
    async def on_paste_url(self):
        new_url = QApplication.clipboard().text().strip()
        if not new_url:
            return

        if not new_url.startswith(("http://", "https://")):
            self._show_message(
                tr("error"),
                f"{tr('clipboard_invalid')}:\n{new_url[:100]}",
                critical=True,
            )
            return

        old_url = self.left.url_input.text().strip()

        # Auto add the current preview to the queue before replacing it.
        should_auto_queue = (
            self.left.auto_queue_cb.isChecked()
            and old_url
            and old_url != new_url
            and self.left.btn_add.isEnabled()
        )
        if should_auto_queue:
            await self.add_queue()

        self.left.url_input.setText(new_url)
        await self.load_video(new_url)

    # =========================
    # LOAD VIDEO PREVIEW
    # =========================
    @asyncSlot()
    async def load_video(self, url: str):
        if not url:
            return

        self.left.on_loading(True)
        loop = asyncio.get_running_loop()

        try:
            info = await loop.run_in_executor(None, self.engine.client.extract, url)
        except ApplicationError as exc:
            self.left.on_loading(False)
            self._show_message(tr("error"), f"{tr('preview_error')}:\n{exc}", critical=True)
            return
        except Exception as exc:
            self.left.on_loading(False)
            logger.error(f"Preview failed for {url}: {exc}", exc_info=True)
            self._show_message(tr("error"), f"{tr('preview_error')}:\n{exc}", critical=True)
            return

        choices = build_choices(
            info.formats,
            self.engine.config,
            ffmpeg_available=self.engine.ffmpeg_available(),
            source_url=info.source_url,
            duration=info.duration,
        )

        if info.is_live:
            self.left.on_loading(False)
            self._show_message(tr("notify"), tr("live_unsupported"))
            return
        elif not choices:
            self.left.on_loading(False)
            self._show_message(tr("notify"), tr("no_formats"))
            return

        self._choices = choices
        self._video_info = info
        default = self._preview_default_choice()

        self.left.preview.set_video(info, choices, default=default, thumbnail=None)
        self.left.on_loading(False)
        self.left._update_add_button()

        if info.thumbnail:
            self._thumbnail_task = asyncio.create_task(
                self._load_thumbnail(info.thumbnail, info)
            )

    async def _load_thumbnail(self, url: str, info):
        """Fetch the thumbnail after the metadata is already on screen."""
        loop = asyncio.get_running_loop()
        data = await loop.run_in_executor(None, fetch_thumbnail_bytes, url)
        if data and self._video_info is info:
            self.left.preview.set_thumbnail(data)

    def _preview_default_choice(self):
        """Default radio selection, honouring "Auto convert to mp3"."""
        if self.left.auto_mp3_cb.isChecked():
            mp3 = select_audio_format(self._choices, self.engine.config)
            if mp3 is not None:
                return mp3
        return select_default_format(self._choices, self.engine.config)

    def _add_choice(self):
        """Format used when adding: whatever the preview currently shows.

        "Auto convert to mp3" only decides the *default* selection when a link
        is loaded (and when the checkbox is toggled); a format the user picked
        by hand in the preview must win over it.
        """
        return self.left.preview.selected_choice()

    def _on_auto_mp3_toggled(self, checked):
        # Keep the preview's radio selection in step with the checkbox.
        if not self._choices:
            return
        choice = self._preview_default_choice()
        if choice is not None:
            self.left.preview.select_choice(choice)

    def _clear_preview(self):
        """Empty the preview (and the URL bar) once an add has been handled."""
        self._video_info = None
        self._choices = []
        self.left.url_input.clear()
        self.left.preview.clear()
        self.left._update_add_button()

    # =========================
    # ADD QUEUE
    # =========================
    @asyncSlot()
    async def add_queue(self):
        url = self.left.url_input.text().strip()
        base_path = self.left.path_input.text().strip()
        choice = self._add_choice()

        if not url or not self._video_info or choice is None or not base_path:
            return

        self.left.btn_add.setDisabled(True)
        try:
            job = Job(
                url=url,
                title=self._video_info.title,
                save_path=Path(base_path),
                selected_format=choice.to_dict(),
                thumbnail=self._video_info.thumbnail,
                extractor=self._video_info.extractor,
            )

            result = await self.engine.add_job(job)
            status = "Waiting" if self.engine.running else ""

            if result in ("queued", "resume"):
                self.right.update_queue_item(job, status)
            elif result == "already_running":
                self._show_message(tr("notify"), tr("already_running"))
            elif result == "already_queued":
                self._show_message(tr("notify"), tr("already_queued"))
            elif result == "already_downloaded":
                self._show_message(tr("notify"), tr("already_downloaded"))

            # The URL has been dealt with, so leave the preview empty for the
            # next link instead of showing the one just added.
            self._clear_preview()
            self._update_buttons()
        except Exception as exc:
            self._show_message(tr("error"), str(exc), critical=True)
        finally:
            self.left._update_add_button()

    # =========================
    # ADD JOBS FROM FILE
    # =========================
    @asyncSlot(str)
    async def add_jobs_from_file(self, path: str):
        base_path = self.left.path_input.text().strip()
        if not base_path:
            self._show_message(tr("path_warning_title"), tr("path_empty"), critical=True)
            return

        if not path or not os.path.exists(path):
            self._show_message(tr("error"), tr("import_error_read"), critical=True)
            return

        from core.utils import parse_link_file

        links, error_code, error_detail = parse_link_file(path)
        if error_code is not None:
            message = tr(f"import_error_{error_code}")
            if error_detail:
                message = f"{message}\n\n{error_detail}"
            self._show_message(tr("import_error_title"), message, critical=True)
            return

        # A long list takes a while (each link is extracted first), so the user
        # gets to back out before anything starts.
        if len(links) > IMPORT_CONFIRM_THRESHOLD and not self._confirm_import(
            Path(path).name, len(links)
        ):
            return

        from gui.dialogs.add_jobs_dialog import AddJobsDialog

        modal = AddJobsDialog(self)
        modal.set_progress(0, len(links))
        modal.show()
        await asyncio.sleep(0)

        loop = asyncio.get_running_loop()
        semaphore = asyncio.Semaphore(self.engine.max_workers)
        db_lock = asyncio.Lock()
        ffmpeg = self.engine.ffmpeg_available()
        auto_mp3 = self.left.auto_mp3_cb.isChecked()
        reason_extract = tr("import_reason_extract")
        reason_no_format = tr("import_reason_no_format")
        state = {"completed": 0, "success": [], "live": [], "duplicate": [], "error": []}

        async def process(url):
            if modal.cancelled:
                return
            try:
                async with semaphore:
                    info = await loop.run_in_executor(None, self.engine.client.extract, url)
            except Exception as exc:
                logger.error(f"[add_from_file] Skipped {url}: {exc}")
                info = None
                if modal.cancelled:
                    return
                state["error"].append({"title": "", "url": url, "reason": reason_extract})

            if modal.cancelled:
                return

            if info is not None and info.is_live:
                # Live streams are recognized but not downloadable yet.
                state["live"].append({"title": info.title, "url": url})
                info = None

            if info is not None:
                choices = build_choices(
                    info.formats, self.engine.config, ffmpeg_available=ffmpeg,
                    source_url=info.source_url, duration=info.duration,
                )
                choice = select_default_format(choices, self.engine.config)
                if auto_mp3:
                    choice = select_audio_format(choices, self.engine.config) or choice
                if choice is None:
                    state["error"].append(
                        {"title": info.title, "url": url, "reason": reason_no_format}
                    )
                else:
                    job = Job(
                        url=url,
                        title=info.title,
                        save_path=Path(base_path),
                        selected_format=choice.to_dict(),
                        thumbnail=info.thumbnail,
                        extractor=info.extractor,
                    )
                    async with db_lock:
                        result = await self.engine.add_job(job)
                        status = "Waiting" if self.engine.running else ""
                        if result in ("queued", "resume"):
                            self.right.update_queue_item(job, status)
                            state["success"].append({"title": info.title, "url": url})
                        else:
                            state["duplicate"].append({"title": info.title, "url": url})

            state["completed"] += 1
            modal.set_progress(state["completed"], len(links))
            if state["completed"] % 5 == 0:
                await asyncio.sleep(0)

        try:
            await asyncio.gather(*(process(url) for url in links))
        finally:
            modal.finish()
            modal.deleteLater()

        self._update_buttons()
        result = {"file": Path(path).name, "total": len(links), **state}
        ImportResultDialog(result, self).exec()

    # =========================
    # MESSAGE BOXES
    # =========================
    def _confirm_import(self, name: str, count: int) -> bool:
        """Ask before importing a file whose list will take a while."""
        box = QMessageBox(self)
        box.setWindowTitle(tr("import_confirm_title"))
        box.setText(tr("import_confirm_text").format(name=name, count=count))
        box.setIcon(QMessageBox.Icon.Question)
        btn_yes = box.addButton(tr("yes"), QMessageBox.ButtonRole.YesRole)
        btn_no = box.addButton(tr("no"), QMessageBox.ButtonRole.NoRole)
        box.setDefaultButton(btn_no)
        box.exec()
        return box.clickedButton() is btn_yes

    def _show_message(self, title, text, critical=False):
        # While a modal dialog is open (e.g. the sessions manager), a box
        # parented to the main window would be hidden behind it, so attach to
        # the modal instead.
        parent = QApplication.activeModalWidget() or self
        box = QMessageBox(parent)
        box.setWindowTitle(title)
        box.setText(text)
        box.setIcon(QMessageBox.Icon.Critical if critical else QMessageBox.Icon.Information)
        box.setModal(False)
        box.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)

        if not hasattr(self, "_active_message_boxes"):
            self._active_message_boxes = []
        self._active_message_boxes.append(box)
        box.finished.connect(lambda _: self._active_message_boxes.remove(box))
        box.show()

    # =========================
    # CHECK SAVE PATH
    # =========================
    def _check_save_path_exists(self) -> bool:
        path_str = self.left.path_input.text().strip()
        if not path_str:
            QMessageBox.warning(self, tr("path_warning_title"), tr("path_empty"))
            return False

        path = Path(path_str)
        if not path.is_absolute():
            QMessageBox.warning(
                self, tr("path_invalid_title"), f"{tr('path_invalid')}:\n{path}"
            )
            return False
        if not path.exists():
            QMessageBox.warning(
                self, tr("path_not_found_title"), f"{tr('path_not_found')}:\n{path}"
            )
            return False
        return True

    # =========================
    # SESSION RESTORE
    # =========================
    @asyncSlot()
    async def _restore_session(self):
        base_path = self.left.path_input.text().strip()

        self.right.clear_queue()
        queue = self.right.queue_list
        queue.setUpdatesEnabled(False)
        try:
            async for current, total, job in self.engine.restore_session(base_path):
                self.right.update_queue_item(job, "Waiting")
                if getattr(self, "restore_modal", None):
                    self.restore_modal.set_progress(current, total)
                if current % 10 == 0:
                    await asyncio.sleep(0)
        finally:
            queue.setUpdatesEnabled(True)
            queue.viewport().update()

        self._update_buttons()

    # =========================
    # SESSIONS
    # =========================
    def _base_path(self) -> str | None:
        return self.left.path_input.text().strip() or None

    def _update_session_label(self):
        info = self.engine.current_session()
        self.left.set_session_name(info.name if info else "")

    def _populate_queue(self, jobs):
        """Fill the queue for a session that is being switched to.

        Jobs that are already done stay in the session's database (so the same
        link is still recognised as downloaded) but are left out of the queue.
        """
        for job in jobs:
            if job.status in (STATUS_DONE, STATUS_INVALID):
                continue
            self.right.update_queue_item(job, "Waiting")

    def open_sessions(self):
        dialog = SessionDialog(self.engine, self)
        dialog.newRequested.connect(self._on_session_new)
        dialog.selectRequested.connect(self._on_session_select)
        dialog.removeRequested.connect(self._on_session_remove)
        dialog.removeAllRequested.connect(self._on_session_remove_all)
        dialog.exec()
        # Renames / switches happen inside the dialog, so resync the label.
        self._update_session_label()
        self._update_buttons()

    def _populate_session_menu(self):
        """List the stored sessions by name; picking one switches to it."""
        self.menu_session_list.clear()
        current = self.engine.session_id
        for session in self.engine.list_sessions():
            action = self.menu_session_list.addAction(session.name)
            action.setCheckable(True)
            action.setChecked(session.id == current)
            action.setEnabled(session.id != current)
            action.triggered.connect(
                lambda _checked=False, sid=session.id: self._on_session_select(sid)
            )

    async def _stop_for_session_change(self):
        """Selecting/removing a session must not fight an active download."""
        if not self.engine.is_idle:
            await self.engine.stop()

    @asyncSlot()
    async def _on_session_new(self):
        """Start a fresh empty session; the previous one stays saved."""
        await self._stop_for_session_change()
        info = self.engine.create_session()
        self.engine.activate_session(info.id, self._base_path())
        self.right.clear_queue()
        self._update_session_label()
        self._update_buttons()

    @asyncSlot(str)
    async def _on_session_select(self, session_id):
        await self._stop_for_session_change()
        self.right.clear_queue()
        jobs = self.engine.activate_session(session_id, self._base_path())
        self._populate_queue(jobs)
        self._update_session_label()
        self._update_buttons()

    @asyncSlot(str)
    async def _on_session_remove(self, session_id):
        await self._stop_for_session_change()
        was_current = session_id == self.engine.session_id
        new_current = self.engine.delete_session(session_id)
        if was_current:
            self.right.clear_queue()
            jobs = self.engine.activate_session(new_current, self._base_path())
            self._populate_queue(jobs)
        self._update_session_label()
        self._update_buttons()

    @asyncSlot()
    async def _on_session_remove_all(self):
        await self._stop_for_session_change()
        self.engine.delete_all_sessions()
        self.right.clear_queue()
        self._update_session_label()
        self._update_buttons()

    @asyncSlot()
    async def start_engine(self):
        if not self.engine.is_idle:
            return
        if self.right.queue_list.count() == 0:
            self._show_message(tr("notify"), tr("queue_empty"))
            return
        if not self._check_save_path_exists():
            return
        self.right.set_all_status("Waiting")
        await self.engine.sync_paths(self.left.path_input.text().strip())
        await self.engine.start()
        self._update_buttons()

    @asyncSlot()
    async def toggle_pause_engine(self):
        if self.engine.running:
            # Update the queue immediately; stopping a running yt-dlp thread
            # can take a moment and must not delay the visible status.
            self.right.set_all_status("Paused")
            await self.engine.pause()
        self._update_buttons()

    @asyncSlot()
    async def toggle_resume_engine(self):
        if not self.engine.running:
            if self.right.queue_list.count() == 0:
                return
            if not self._check_save_path_exists():
                return
            if self.engine.is_paused:
                self.right.set_all_status("Starting...")
                await self.engine.sync_paths(self.left.path_input.text().strip())
                await self.engine.resume()
            elif self.engine.is_idle:
                self.right.set_all_status("Starting...")
                await self.engine.sync_paths(self.left.path_input.text().strip())
                await self.engine.start()
        self._update_buttons()

    def _update_buttons(self):
        can_resume = self.right.has_status("Paused")
        self.right.btn_start.setEnabled(self.engine.is_idle and self.right.has_items())
        if self.engine.running:
            self.right.btn_resume.setEnabled(False)
            self.right.btn_pause.setEnabled(True)
        elif can_resume:
            self.right.btn_resume.setEnabled(True)
            self.right.btn_pause.setEnabled(False)
        else:
            self.right.btn_resume.setEnabled(False)
            self.right.btn_pause.setEnabled(False)

    # =========================
    # DELETE JOB (TRASH ICON)
    # =========================
    @asyncSlot(str)
    async def delete_job(self, key: str):
        try:
            await self.engine.del_job(key)
            self.right.remove_queue_item(key)
            self._update_buttons()
        except Exception as exc:
            logger.error(f"Failed to delete job {key}: {exc}", exc_info=True)
            self._show_message(tr("error"), tr("delete_failed"), critical=True)

    # =========================
    # AUTO SHUTDOWN
    # =========================
    def _on_engine_finished(self):
        if not self.left.shutdown_cb.isChecked():
            return
        if not self.right.all_finished():
            return
        self._confirm_shutdown()

    def _confirm_shutdown(self):
        self._shutdown_cancelled = False
        self._shutdown_seconds_left = self.left.shutdown_delay_seconds

        box = QMessageBox(self)
        box.setWindowTitle(tr("shutdown_confirm_title"))
        box.setIcon(QMessageBox.Icon.Warning)
        box.setModal(False)

        def _update_text():
            box.setText(
                f"{tr('shutdown_confirm_text')}\n\n"
                f"{tr('shutdown_countdown')} {self._shutdown_seconds_left}s"
            )

        _update_text()

        btn_cancel = box.addButton(tr("cancel"), QMessageBox.ButtonRole.RejectRole)
        btn_now = box.addButton(tr("shutdown_now"), QMessageBox.ButtonRole.AcceptRole)
        box.setDefaultButton(btn_cancel)

        timer = QTimer(self)
        timer.setInterval(1000)

        def _tick():
            self._shutdown_seconds_left -= 1
            if self._shutdown_seconds_left <= 0:
                timer.stop()
                box.done(0)
                if not self._shutdown_cancelled:
                    self._shutdown_system()
                return
            _update_text()

        timer.timeout.connect(_tick)
        timer.start()

        def _on_clicked(btn):
            if btn is btn_cancel:
                self._shutdown_cancelled = True
                timer.stop()
            elif btn is btn_now:
                timer.stop()
                box.done(0)
                self._shutdown_system()

        box.buttonClicked.connect(_on_clicked)
        box.show()

    def _shutdown_system(self):
        system = platform.system()
        logger.info(f"Auto-shutdown triggered on {system} after all downloads finished")

        try:
            if system == "Windows":
                subprocess.run(["shutdown", "/s", "/t", "5"], check=False)
            elif system == "Linux":
                try:
                    subprocess.run(["systemctl", "poweroff"], check=True)
                except Exception:
                    subprocess.run(["shutdown", "-h", "now"], check=False)
            elif system == "Darwin":
                subprocess.run(
                    ["osascript", "-e", 'tell app "System Events" to shut down'],
                    check=False,
                )
            else:
                logger.warning(f"Unsupported OS for auto-shutdown: {system}")
        except Exception:
            logger.exception("Failed to shut down the system")
            self._show_message(tr("error"), tr("shutdown_failed"), critical=True)

    # =========================
    # NETWORK FALLBACK SETTINGS
    # =========================
    def _on_network_settings_changed(self):
        """The Settings dialog may have toggled the fallback; apply it now."""
        self.engine.apply_network_settings()

    # =========================
    # APPLY A STAGED UPDATE
    # =========================
    async def _apply_pending_update(self):
        """Stop the engine, hand the swap to the updater, then exit.

        The staged build is already downloaded and verified; the updater waits
        for this process to end before replacing any file.
        """
        pending, self._pending_update = self._pending_update, None
        if not pending:
            return

        source, version = pending
        self._closing = True
        self._shutting_down = True
        self.engine.begin_shutdown()

        try:
            if not self.engine.is_idle:
                await self.engine.stop()
            runtime = getattr(self, "runtime", None)
            if runtime is not None:
                await runtime.shutdown_extension()
                runtime.stop()
        except Exception:
            logger.exception("Failed to stop the engine before updating")

        try:
            spawn_updater(source, version)
        except Exception as exc:
            logger.exception("Failed to start the updater")
            self._closing = False
            self._show_message(
                tr("error"), tr("update_failed").format(error=exc), critical=True
            )
            return

        QApplication.instance().quit()

    # =========================
    # TRAY / BACKGROUND
    # =========================
    def mark_background_launch(self):
        self._background_start = True
        self._restore_pending = True
        self._restore_prompted = False
        self._restore_attempted = False

    def show_from_tray(self):
        if self.isMinimized():
            self.showNormal()
        else:
            self.show()
        self.raise_()
        self.activateWindow()
        if (
            self._restore_pending
            and not self._restore_prompted
            and not self._restore_attempted
        ):
            self._restore_prompted = True
            self._restore_pending = False
            QTimer.singleShot(0, self._start_restore)

    def hide_to_tray(self):
        if self.tray is not None:
            self.hide()

    def _close_to_tray_enabled(self) -> bool:
        runtime = self.runtime
        return bool(runtime is not None and runtime.close_to_tray_enabled)

    def on_external_job(self, job, status):
        self.right.update_queue_item(job, status)
        self._update_buttons()

    # =========================
    # CLOSE EVENT CONFIRMATION
    # =========================
    def closeEvent(self, event):
        if self._closing:
            event.accept()
            return
        if self._quit_requested or self._shutting_down:
            event.ignore()
            return
        if self._close_to_tray_enabled():
            event.ignore()
            self.hide_to_tray()
            return

        # Jobs are saved to the current session's file as they are added, so
        # there is nothing to save on exit -- only the exit confirmation.
        msg = tr("close_confirm_running") if self.engine.running else tr("close_confirm_idle")

        box = QMessageBox(self)
        box.setWindowTitle(tr("close_confirm_title"))
        box.setText(msg)
        box.setIcon(QMessageBox.Icon.Question)

        btn_yes = box.addButton(tr("yes"), QMessageBox.ButtonRole.YesRole)
        btn_no = box.addButton(tr("no"), QMessageBox.ButtonRole.NoRole)
        box.setDefaultButton(btn_no)
        box.exec()

        if box.clickedButton() != btn_yes:
            event.ignore()
            return

        event.ignore()
        self.request_quit()

    def request_quit(self):
        """Start the one-shot async shutdown; safe to call from a UI action."""
        if self._closing:
            return
        if self._shutdown_task is not None and not self._shutdown_task.done():
            return
        self._quit_requested = True
        self._shutting_down = True
        self.engine.begin_shutdown()
        runtime = getattr(self, "runtime", None)
        if runtime is not None:
            runtime.stop_accepting()
        self._shutdown_task = asyncio.ensure_future(self._shutdown())

    async def _stop_bridge_accepting(self):
        """Stop accepting new bridge requests before cancelling work."""
        runtime = getattr(self, "runtime", None)
        if runtime is not None and hasattr(runtime, "stop_accepting"):
            runtime.stop_accepting()
            return
        bridge = getattr(self, "bridge", None)
        if bridge is not None:
            result = bridge.stop_accepting()
            if asyncio.iscoroutine(result):
                await result

    async def _cancel_resolve_tasks(self):
        """Cancel/cleanup extension resolve tasks before stopping the engine."""
        runtime = getattr(self, "runtime", None)
        if runtime is not None and hasattr(runtime, "cancel_resolves"):
            await runtime.cancel_resolves()
            return
        service = getattr(self, "extension_service", None)
        if service is not None:
            await service.cancel_all()

    async def _shutdown_bridge(self):
        # ApplicationRuntime stops the blocking HTTP server on a dedicated
        # thread while qasync keeps servicing in-flight handlers.
        runtime = getattr(self, "runtime", None)
        if runtime is not None and hasattr(runtime, "shutdown_extension"):
            await runtime.shutdown_extension()
            return
        bridge = getattr(self, "bridge", None)
        if bridge is not None:
            if inspect.iscoroutinefunction(bridge.stop):
                await bridge.stop()
            else:
                loop = asyncio.get_running_loop()
                future = loop.create_future()

                def deliver(exc=None):
                    if future.done():
                        return
                    if exc is not None:
                        future.set_exception(exc)
                    else:
                        future.set_result(None)

                def run_stop():
                    try:
                        bridge.stop()
                    except BaseException as exc:  # noqa: BLE001
                        loop.call_soon_threadsafe(deliver, exc)
                    else:
                        loop.call_soon_threadsafe(deliver)

                thread = threading.Thread(
                    target=run_stop,
                    name="vdt-bridge-shutdown-fallback",
                    daemon=True,
                )
                thread.start()
                try:
                    await asyncio.wait_for(future, timeout=10.0)
                except asyncio.TimeoutError:
                    logger.warning("Bridge shutdown timed out")
                finally:
                    thread.join(timeout=2.0)
        service = getattr(self, "extension_service", None)
        if service is not None:
            await service.shutdown()

    async def _shutdown(self):
        loop = asyncio.get_running_loop()
        self._shutting_down = True
        self.engine.begin_shutdown()
        try:
            # 1) Stop accepting requests, 2) cancel resolve work, 3) stop
            # downloads, 4) close the bridge, 5) join network threads off-loop.
            await self._stop_bridge_accepting()
            await self._cancel_resolve_tasks()
            if not self.engine.is_idle:
                await self.engine.stop()
            await self._shutdown_bridge()
            # NetworkManager/Tor own blocking threads; never join them on the
            # qasync loop. Executor shutdown belongs to aboutToQuit/run.py and
            # shutdown(wait=False) only requests it -- it is not a completion
            # guarantee.
            await loop.run_in_executor(None, self.engine.stop_network)
            runtime = getattr(self, "runtime", None)
            if runtime is not None:
                runtime.stop()
        except Exception:
            logger.exception("Failed during shutdown")
        finally:
            self._closing = True
            app = QApplication.instance()
            if app is not None:
                app.quit()

    def final_cleanup(self):
        """Idempotent last-resort cleanup, called from aboutToQuit/run.py."""
        if self._cleanup_done:
            return
        self._cleanup_done = True
        try:
            runtime = getattr(self, "runtime", None)
            if runtime is not None:
                runtime.stop()
        except Exception:
            logger.exception("Final runtime cleanup failed")
        try:
            self.engine.stop_network()
        except Exception:
            logger.exception("Final network cleanup failed")
