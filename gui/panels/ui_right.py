from PyQt6.QtWidgets import (
    QGroupBox,
    QLabel,
    QStackedWidget,
    QWidget,
    QVBoxLayout,
    QHBoxLayout,
    QListWidget,
    QListWidgetItem,
    QPushButton,
)
from PyQt6.QtCore import QSize, Qt, pyqtSignal
from PyQt6.QtGui import QKeySequence, QShortcut

from gui.panels.queue_delegate import QueueDelegate
from core.i18n import tr
from core.utils import format_size

ROW_HEIGHT = 48

TERMINAL_STATUSES = ("Done", "Invalid stream", "Credential expired")


class RightPanel(QWidget):
    """
    Right side of the main window:
    - Start / Resume / Pause / Clear Done buttons (top)
    - Queue list (bottom)
    """

    # Emitted when the user clicks the trash icon on a job in the queue list.
    # MainWindow connects this signal to call engine.del_job(key).
    deleteRequested = pyqtSignal(str)
    # Emitted whenever jobs are added to or removed from the visible queue.
    queueChanged = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.init_ui()

    def init_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 8, 8)

        # ================= BUTTON ROW (top) =================
        self.btn_start = QPushButton(tr("start"))
        self.btn_start.setObjectName("primary")
        self.btn_resume = QPushButton(tr("resume"))
        self.btn_pause = QPushButton(tr("pause"))
        self.btn_clear = QPushButton(tr("clear_done"))

        # Keyboard focus only: when a clicked Start gets disabled, Qt would hand
        # its focus to the next button (Clear Done).
        for button in (self.btn_start, self.btn_resume, self.btn_pause, self.btn_clear):
            button.setFocusPolicy(Qt.FocusPolicy.TabFocus)

        btn_row = QHBoxLayout()
        btn_row.setContentsMargins(0, 0, 0, 0)
        btn_row.setSpacing(8)
        btn_row.addWidget(self.btn_start)
        btn_row.addWidget(self.btn_resume)
        btn_row.addWidget(self.btn_pause)
        btn_row.addWidget(self.btn_clear)

        # ================= QUEUE LIST =================
        self.queue_list = QListWidget()
        self.queue_list.setObjectName("queue_list")
        self._delegate = QueueDelegate(self.queue_list)
        self.queue_list.setItemDelegate(self._delegate)
        self._delegate.deleteRequested.connect(self.deleteRequested)
        self.queue_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        delete_key = QShortcut(QKeySequence(QKeySequence.StandardKey.Delete), self.queue_list)
        delete_key.setContext(Qt.ShortcutContext.WidgetShortcut)
        delete_key.activated.connect(self._delete_current)

        self.empty_label = QLabel(tr("queue_empty_hint"))
        self.empty_label.setObjectName("meta_label")
        self.empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_label.setWordWrap(True)

        self.queue_stack = QStackedWidget()
        self.queue_stack.addWidget(self.empty_label)
        self.queue_stack.addWidget(self.queue_list)

        self.row_buttons = QWidget()
        self.row_buttons.setLayout(btn_row)

        # The group title doubles as the queue header (it carries the count).
        self.queue_group = QGroupBox(tr("queue"))
        group_layout = QVBoxLayout(self.queue_group)
        group_layout.setSpacing(4)
        group_layout.addWidget(self.row_buttons)
        group_layout.addSpacing(8)
        group_layout.addWidget(self.queue_stack)

        layout.addWidget(self.queue_group)

        self.btn_clear.clicked.connect(self.clear_done)
        self._update_queue_label()

    def retranslate(self):
        self.btn_start.setText(tr("start"))
        self.btn_resume.setText(tr("resume"))
        self.btn_pause.setText(tr("pause"))
        self.btn_clear.setText(tr("clear_done"))
        self.empty_label.setText(tr("queue_empty_hint"))
        self._update_queue_label()

    def _update_queue_label(self):
        count = self.queue_list.count()
        self.queue_stack.setCurrentWidget(self.queue_list if count else self.empty_label)
        self.queueChanged.emit()
        if count:
            self.queue_group.setTitle(tr("queue_with_count").format(count=count))
        else:
            self.queue_group.setTitle(tr("queue"))

    def has_items(self) -> bool:
        return self.queue_list.count() > 0

    def _delete_current(self):
        item = self.queue_list.currentItem()
        data = item.data(Qt.ItemDataRole.UserRole) if item else None
        if data and data.get("key"):
            self.deleteRequested.emit(data["key"])

    def _find(self, key):
        for i in range(self.queue_list.count()):
            item = self.queue_list.item(i)
            data = item.data(Qt.ItemDataRole.UserRole)
            if data and data.get("key") == key:
                return i, item, data
        return None, None, None

    def add_queue_item(self, job, status="Waiting"):
        index, _item, _data = self._find(job.key)
        if index is not None:
            return

        item = QListWidgetItem(job.title)
        item.setSizeHint(QSize(0, ROW_HEIGHT))
        item.setData(
            Qt.ItemDataRole.UserRole,
            {
                "key": job.key,
                "url": job.url,
                "title": job.title,
                "format": job.format_label,
                "size": format_size(job.size_bytes),
                "status": status,
                "path": str(job.save_path),
            },
        )
        self.queue_list.addItem(item)
        self._update_queue_label()

    def update_queue_item(self, job, status):
        index, _item, data = self._find(job.key)
        if index is None:
            self.add_queue_item(job, status)
            return

        data["status"] = status
        data["format"] = job.format_label
        data["size"] = format_size(job.size_bytes)
        self.queue_list.item(index).setData(Qt.ItemDataRole.UserRole, data)
        self.queue_list.viewport().update()

    def update_progress(self, key, status):
        index, item, data = self._find(key)
        if index is None:
            return
        data["status"] = status
        item.setData(Qt.ItemDataRole.UserRole, data)
        self.queue_list.viewport().update()

    def remove_queue_item(self, key):
        index, _item, _data = self._find(key)
        if index is not None:
            self.queue_list.takeItem(index)
            self._update_queue_label()

    def clear_queue(self):
        """Empty the visible queue (the jobs themselves stay in the database)."""
        self.queue_list.clear()
        self._update_queue_label()

    def set_all_status(self, status):
        """Set every non-finished item to the given status."""
        for i in range(self.queue_list.count()):
            item = self.queue_list.item(i)
            data = item.data(Qt.ItemDataRole.UserRole)
            if data and data.get("status") not in TERMINAL_STATUSES:
                data["status"] = status
                item.setData(Qt.ItemDataRole.UserRole, data)
        self.queue_list.viewport().update()

    def has_status(self, status) -> bool:
        for i in range(self.queue_list.count()):
            item = self.queue_list.item(i)
            data = item.data(Qt.ItemDataRole.UserRole)
            if data and data.get("status") == status:
                return True
        return False

    def all_finished(self) -> bool:
        count = self.queue_list.count()
        if count == 0:
            return False
        for i in range(count):
            item = self.queue_list.item(i)
            data = item.data(Qt.ItemDataRole.UserRole) or {}
            if data.get("status") not in TERMINAL_STATUSES:
                return False
        return True

    def queue_urls(self) -> list[str]:
        """URLs currently in the queue, in order and without duplicates."""
        urls = []
        for i in range(self.queue_list.count()):
            data = self.queue_list.item(i).data(Qt.ItemDataRole.UserRole) or {}
            url = data.get("url")
            if url and url not in urls:
                urls.append(url)
        return urls

    def clear_done(self):
        for i in range(self.queue_list.count() - 1, -1, -1):
            item = self.queue_list.item(i)
            data = item.data(Qt.ItemDataRole.UserRole)
            if data and data.get("status") in TERMINAL_STATUSES:
                self.queue_list.takeItem(i)
        self._update_queue_label()
