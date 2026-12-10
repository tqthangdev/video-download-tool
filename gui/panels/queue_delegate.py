from PyQt6.QtWidgets import QStyle, QStyledItemDelegate
from PyQt6.QtGui import QColor, QFont, QFontMetrics, QPixmap
from PyQt6.QtCore import Qt, QRect, QEvent, pyqtSignal

from gui.common import theme


class QueueDelegate(QStyledItemDelegate):
    # Emits the job key when the user clicks the trash icon, so MainWindow
    # can call engine.del_job(key).
    deleteRequested = pyqtSignal(str)

    # Row layout: [trash] title (left) + format (right) / [trash] status
    LEFT_PADDING = 5
    GAP = 12  # gap between the title and the format label

    TRASH_SIZE = 16
    TRASH_GAP = 6
    TRASH_TOP_PADDING = 2

    # The whole download status line (progress, speed, ETA, connections and
    # size) uses the smallest font the theme already has, fixed at 12px.
    STATUS_FONT_PX = theme.FONT_SM

    # Long status text is elided; its font is never resized to fit.


    def __init__(self, parent=None):
        super().__init__(parent)

        self.trash_pixmap = QPixmap(theme.asset("icons/trash.svg"))

        # `parent` must be the view so we can grab its viewport, enable mouse
        # tracking, and install an event filter on it.
        self._view = parent
        if self._view is not None:
            self._view.setMouseTracking(True)
            self._view.viewport().setMouseTracking(True)
            self._view.viewport().installEventFilter(self)
            self._view.destroyed.connect(self._on_view_destroyed)

    def _on_view_destroyed(self, *_):
        self._view = None

    def _trash_rect(self, row_rect: QRect) -> QRect:
        """Return the area occupied by the trash icon.

        The icon is aligned with the title line (the top line), not centered
        on the whole row.
        """
        title_height = row_rect.height() // 2 + 2
        top = (
            row_rect.top()
            + self.TRASH_TOP_PADDING
            + max(0, (title_height - self.TRASH_SIZE) // 2)
        )
        return QRect(
            row_rect.left() + self.LEFT_PADDING,
            top,
            self.TRASH_SIZE,
            self.TRASH_SIZE,
        )

    def eventFilter(self, obj, event):
        # Switch to a pointing-hand cursor while hovering over the trash icon.
        try:
            if self._view is not None and obj is self._view.viewport():
                if event.type() == QEvent.Type.MouseMove:
                    index = self._view.indexAt(event.pos())
                    if index.isValid() and self._trash_rect(self._view.visualRect(index)).contains(event.pos()):
                        self._view.viewport().setCursor(Qt.CursorShape.PointingHandCursor)
                    else:
                        self._view.viewport().unsetCursor()
                elif event.type() == QEvent.Type.Leave:
                    self._view.viewport().unsetCursor()
        except RuntimeError:
            self._view = None

        return super().eventFilter(obj, event)

    def paint(self, painter, option, index):
        data = index.data(Qt.ItemDataRole.UserRole)
        if not data:
            return

        title = data.get("title", "")
        fmt = data.get("format", "")
        size = data.get("size", "")
        status = data.get("status", "")

        painter.save()
        rect = option.rect

        if option.state & (QStyle.StateFlag.State_Selected | QStyle.StateFlag.State_MouseOver):
            painter.fillRect(rect, QColor(theme.color("menu_hover")))

        # ================= TRASH ICON =================
        trash_rect = self._trash_rect(rect)
        if not self.trash_pixmap.isNull():
            painter.drawPixmap(trash_rect, self.trash_pixmap)

        # ================= TEXT AREA (left) =================
        # Layout: [trash] title format  /  [trash] status
        # The trash icon is centered vertically, so both lines start to its right.
        text_left = trash_rect.right() + self.TRASH_GAP
        text_width = max(0, rect.right() - theme.SPACE_SM - text_left)
        text_rect = QRect(
            text_left,
            rect.top() + self.TRASH_TOP_PADDING,
            text_width,
            rect.height(),
        )

        metrics = QFontMetrics(painter.font())
        half = text_rect.height() // 2
        title_rect = QRect(text_rect.left(), text_rect.top(), text_rect.width(), half + 2)
        status_text_rect = QRect(text_rect.left(), text_rect.top() + half, text_rect.width(), half)

        # ---- line 1: title (left) + format (right) ----
        format_width = metrics.horizontalAdvance(fmt) if fmt else 0
        title_width = max(0, title_rect.width() - format_width - self.GAP)

        painter.setPen(QColor(theme.color("text_strong")))
        painter.drawText(
            QRect(title_rect.left(), title_rect.top(), title_width, title_rect.height()),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            metrics.elidedText(title, Qt.TextElideMode.ElideRight, title_width),
        )

        if fmt:
            painter.setPen(QColor(theme.color("text_dim")))
            painter.drawText(
                title_rect,
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                fmt,
            )

        # ================= line 2: fixed 12px status + size =================
        line_font = QFont(painter.font())
        line_font.setPixelSize(self.STATUS_FONT_PX)
        line_metrics = QFontMetrics(line_font)
        # The size label is always visible; the status line never steals it.
        size_width = line_metrics.horizontalAdvance(size) if size else 0
        reserved = size_width + self.GAP if size_width else 0
        status_rect = QRect(
            status_text_rect.left(),
            status_text_rect.top(),
            max(0, status_text_rect.width() - reserved),
            status_text_rect.height(),
        )

        painter.setFont(line_font)
        painter.setPen(QColor(_status_color(status)))
        painter.drawText(
            status_rect,
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            line_metrics.elidedText(
                status, Qt.TextElideMode.ElideRight, status_rect.width()
            ),
        )

        if size:
            size_rect = QRect(
                status_text_rect.right() - size_width,
                status_text_rect.top(),
                size_width,
                status_text_rect.height(),
            )
            painter.setPen(QColor(theme.color("text_dim")))
            painter.drawText(
                size_rect,
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                size,
            )

        painter.restore()

    def editorEvent(self, event, model, option, index):
        if event.type() == QEvent.Type.MouseButtonRelease:
            if event.button() == Qt.MouseButton.LeftButton:
                if self._trash_rect(option.rect).contains(event.pos()):
                    data = index.data(Qt.ItemDataRole.UserRole)
                    key = data.get("key") if data else None
                    if key:
                        self.deleteRequested.emit(key)
                    return True
        return super().editorEvent(event, model, option, index)


def _status_color(status: str) -> str:
    if status in ("Done", "Finished"):
        return theme.color("status_done")
    if status == "Waiting":
        return theme.color("status_waiting")
    if status in ("Error", "Failed", "Invalid stream"):
        return theme.color("status_error")
    if status == "Paused":
        return theme.color("status_paused")
    if status.startswith(("Downloading", "Processing", "Starting")):
        return theme.color("status_active")
    return theme.color("text_strong")
