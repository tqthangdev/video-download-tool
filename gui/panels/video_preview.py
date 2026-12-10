"""Video preview: thumbnail, metadata and the format picker (flow.md #12).

The selected object is always the full FormatChoice — the GUI never rebuilds a
format id from the label text (flow.md #13).

The picker is a Video/Audio switch plus a combo box listing that type's
formats (`MP4 — 720p — 1.05 GB`).
"""

from __future__ import annotations

from PyQt6.QtCore import QRect, QSize, Qt, pyqtSignal
from PyQt6.QtGui import QColor, QMovie, QPixmap
from PyQt6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from core.download.format_selector import (
    AUDIO,
    VIDEO,
    FormatChoice,
    select_default_format,
)
from core.i18n import tr
from core.utils import format_size, get_resource_path
from gui.common.widgets import make_combo, make_radio_button

THUMB_W = 160
THUMB_H = 90
LOADING_ICON_SIZE = 48
TITLE_MAX_LINES = 4


class ElidedLabel(QLabel):
    """A word-wrapped label that stops after N lines and ends with "...".

    The full text is always kept as the tooltip.
    """

    def __init__(self, text: str = "", max_lines: int = TITLE_MAX_LINES, parent=None):
        super().__init__("", parent)
        self._full_text = ""
        self._max_lines = max_lines
        self.setWordWrap(True)
        if text:
            self.setText(text)

    def setText(self, text: str):
        self._full_text = text or ""
        self.setToolTip(self._full_text)
        self._relayout()

    def clear(self):
        self.setText("")

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._relayout()

    def _relayout(self):
        if not self._full_text:
            super().setText("")
            return

        width = max(1, self.contentsRect().width())
        metrics = self.fontMetrics()
        max_height = metrics.lineSpacing() * self._max_lines

        def fits(value: str) -> bool:
            rect = metrics.boundingRect(
                QRect(0, 0, width, 100000),
                Qt.TextFlag.TextWordWrap,
                value,
            )
            return rect.height() <= max_height

        text = self._full_text
        if fits(text):
            display = text
        else:
            words = text.split()
            low, high = 0, len(words)
            display = "..."
            while low <= high:
                middle = (low + high) // 2
                candidate = " ".join(words[:middle]) + "..."
                if fits(candidate):
                    display = candidate
                    low = middle + 1
                else:
                    high = middle - 1

        super().setText(display)


def format_duration(seconds) -> str:
    try:
        total = int(seconds)
    except (TypeError, ValueError):
        return ""
    if total <= 0:
        return ""
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours:d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


class VideoPreview(QWidget):
    """Metadata + format picker for the currently previewed URL."""

    formatChanged = pyqtSignal(object)  # FormatChoice | None

    def __init__(self, config: dict | None = None, parent=None):
        super().__init__(parent)

        # The config decides which format is pre-selected per type (the
        # configured video quality / audio bitrate).
        self._config = config or {}
        self._choices: list[FormatChoice] = []
        self._index_by_key: dict[str, int] = {}
        self._selected: FormatChoice | None = None
        self._is_live = False
        self._updating = False
        self._has_thumbnail = False
        self._showing_video = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)

        self.placeholder = QLabel(tr("preview_hint"))
        self.placeholder.setObjectName("meta_label")
        self.placeholder.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.placeholder.setWordWrap(True)

        layout.addWidget(self.placeholder, 1)
        layout.addWidget(self._build_preview(), 1)
        layout.addWidget(self._build_loading(), 1)
        self.set_loading(False)

    # ------------------------------------------------------------------
    # UI
    # ------------------------------------------------------------------

    def _build_preview(self) -> QWidget:
        self.preview_panel = QWidget()

        outer = QVBoxLayout(self.preview_panel)
        outer.setContentsMargins(2, 0, 2, 2)
        outer.setSpacing(2)

        # ===== METADATA =====
        meta = QWidget()
        meta_layout = QVBoxLayout(meta)
        meta_layout.setContentsMargins(2, 2, 2, 2)
        meta_layout.setSpacing(2)

        line1 = QHBoxLayout()
        line1.setSpacing(12)
        self.thumb = QLabel()
        self.thumb.setFixedSize(THUMB_W, THUMB_H)
        self.thumb.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.title_label = ElidedLabel("", max_lines=TITLE_MAX_LINES)
        self.title_label.setObjectName("video_title")
        # Same height as the thumbnail so the two line up in the row.
        self.title_label.setFixedHeight(THUMB_H)
        self.title_label.setAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        )
        self.title_label.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

        line1.addWidget(self.thumb)
        line1.addWidget(self.title_label, 1)

        line2 = QHBoxLayout()
        self.live_label = QLabel(tr("live_badge"))
        self.live_label.setObjectName("live_badge")
        self.live_label.setVisible(False)
        self.uploader_label = QLabel("")
        self.uploader_label.setObjectName("meta_label")
        self.duration_label = QLabel("")
        self.duration_label.setObjectName("meta_label")
        line2.addWidget(self.live_label)
        line2.addWidget(self.uploader_label)
        line2.addStretch()
        line2.addWidget(self.duration_label)

        meta_layout.addLayout(line1)
        meta_layout.addLayout(line2)
        outer.addWidget(meta)

        # ===== FORMAT PICKER (hidden until there is something to pick) =====
        self.format_area = QWidget()
        formats_layout = QVBoxLayout(self.format_area)
        formats_layout.setContentsMargins(2, 2, 2, 2)
        formats_layout.setSpacing(4)

        # ===== TYPE (Video / Audio) =====
        type_row = QHBoxLayout()
        type_row.setContentsMargins(0, 0, 0, 0)
        type_row.setSpacing(6)

        self.type_label = QLabel(tr("formats_label"))
        self.type_label.setObjectName("meta_label")
        self.rb_video = make_radio_button(tr("format_video"))
        self.rb_audio = make_radio_button(tr("format_audio"))
        self.rb_video.toggled.connect(self._on_type_toggled)
        self.rb_audio.toggled.connect(self._on_type_toggled)

        type_row.addWidget(self.type_label)
        type_row.addWidget(self.rb_video)
        type_row.addWidget(self.rb_audio)
        type_row.addStretch()

        # ===== FORMATS OF THE CHOSEN TYPE =====
        self.combo = make_combo()
        self.combo.setPlaceholderText(tr("formats_empty"))
        self.combo.setCurrentIndex(-1)
        self.combo.currentIndexChanged.connect(self._on_combo_changed)

        self.empty_label = QLabel(tr("no_formats"))
        self.empty_label.setWordWrap(True)
        self.empty_label.setObjectName("meta_label")
        self.empty_label.hide()

        formats_layout.addLayout(type_row)
        formats_layout.addWidget(self.combo)
        formats_layout.addWidget(self.empty_label)
        outer.addWidget(self.format_area)
        outer.addStretch(1)
        self.format_area.hide()

        return self.preview_panel

    def _build_loading(self) -> QWidget:
        """Centered spinner shown while a URL is being extracted."""
        self.loading_panel = QWidget()

        outer = QVBoxLayout(self.loading_panel)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addStretch()

        self.loading_icon = QLabel()
        self.loading_icon.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.movie = QMovie(str(get_resource_path("assets/images/loading.gif")))
        self.movie.setScaledSize(QSize(LOADING_ICON_SIZE, LOADING_ICON_SIZE))
        self.loading_icon.setMovie(self.movie)

        self.loading_text = QLabel(tr("loading_preview"))
        self.loading_text.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.loading_text.setObjectName("meta_label")

        outer.addWidget(self.loading_icon)
        outer.addWidget(self.loading_text)
        outer.addStretch()

        return self.loading_panel

    # ------------------------------------------------------------------
    # LOADING STATE
    # ------------------------------------------------------------------

    def set_loading(self, on: bool):
        """Show/hide the loading spinner, replacing the preview content."""
        if on:
            self.clear()
            self.placeholder.hide()
            self.preview_panel.hide()
            self.loading_text.setText(tr("loading_preview"))
            self.loading_panel.show()
            self.movie.start()
        else:
            self.movie.stop()
            self.loading_panel.hide()
            self._show_content()

    def _show_content(self):
        """The preview when there is a video, otherwise the hint."""
        self.placeholder.setVisible(not self._showing_video)
        self.preview_panel.setVisible(self._showing_video)

    # ------------------------------------------------------------------
    # POPULATION
    # ------------------------------------------------------------------

    def set_video(self, video_info, choices: list[FormatChoice], default=None, thumbnail=None):
        self.title_label.setText(video_info.title or "")

        self._is_live = bool(getattr(video_info, "is_live", False))
        self.live_label.setVisible(self._is_live)

        duration = format_duration(video_info.duration)
        self.duration_label.setText(
            f"{tr('duration_label')}: {duration}" if duration else ""
        )
        self.uploader_label.setText(
            f"{tr('uploader_label')}: {video_info.uploader}" if video_info.uploader else ""
        )
        self._showing_video = True
        self._show_content()
        self.set_thumbnail(thumbnail)

        self._choices = list(choices)
        self._selected = None

        self._updating = True
        try:
            self.rb_video.setEnabled(bool(self._choices_of(VIDEO)))
            self.rb_audio.setEnabled(bool(self._choices_of(AUDIO)))
        finally:
            self._updating = False

        self.combo.setVisible(bool(self._choices))
        self.empty_label.setVisible(not self._choices)
        self.format_area.setVisible(bool(self._choices))

        if default is not None:
            target = default
        elif self._choices:
            target = self._default_of(self._choices[0].type)
        else:
            target = None
        if target is not None:
            self.select_choice(target)
        else:
            self._clear_combo()
            self.formatChanged.emit(None)

    def select_choice(self, choice: FormatChoice | None):
        if choice is None or choice not in self._choices:
            return

        self._updating = True
        try:
            if choice.type == AUDIO:
                self.rb_audio.setChecked(True)
            else:
                self.rb_video.setChecked(True)
            self._selected = None
            self._populate_combo(choice.type, choice)
        finally:
            self._updating = False

        self.formatChanged.emit(choice)

    def selected_choice(self) -> FormatChoice | None:
        return self._selected

    def is_live(self) -> bool:
        """True when the previewed URL is a stream that is broadcasting now."""
        return self._is_live

    def clear(self):
        self.title_label.clear()
        self.duration_label.clear()
        self.uploader_label.clear()
        self.live_label.setVisible(False)
        self._is_live = False
        self._has_thumbnail = False
        self._showing_video = False
        self.thumb.clear()
        self._choices = []
        self._selected = None

        self._updating = True
        try:
            self.rb_video.setEnabled(False)
            self.rb_audio.setEnabled(False)
            self._clear_combo()
        finally:
            self._updating = False

        self.empty_label.hide()
        self.format_area.hide()
        if self.loading_panel.isHidden():
            self._show_content()
        self.formatChanged.emit(None)

    def retranslate(self):
        self.placeholder.setText(tr("preview_hint"))
        self.type_label.setText(tr("formats_label"))
        self.rb_video.setText(tr("format_video"))
        self.rb_audio.setText(tr("format_audio"))
        self.empty_label.setText(tr("no_formats"))
        self.loading_text.setText(tr("loading_preview"))
        self.live_label.setText(tr("live_badge"))

    # ------------------------------------------------------------------
    # INTERNALS
    # ------------------------------------------------------------------

    @staticmethod
    def _key(choice: FormatChoice) -> str:
        return f"{choice.group}|{choice.label}|{choice.format_id}"

    @staticmethod
    def _label(choice: FormatChoice) -> str:
        size = format_size(choice.filesize)
        if size:
            return f"{choice.group} — {choice.label} — {size}"
        return f"{choice.group} — {choice.label}"

    def _choices_of(self, type_: str) -> list[FormatChoice]:
        return [c for c in self._choices if c.type == type_]

    def _default_of(self, type_: str) -> FormatChoice | None:
        """The format matching the configured default for this type."""
        candidates = self._choices_of(type_)
        if not candidates:
            return None
        return select_default_format(candidates, self._config) or candidates[0]

    def _clear_combo(self):
        self.combo.clear()
        self._index_by_key = {}

    def _populate_combo(self, type_: str, target: FormatChoice | None):
        self.combo.clear()
        self._index_by_key = {}
        for index, choice in enumerate(self._choices_of(type_)):
            self.combo.addItem(self._label(choice), choice)
            self._index_by_key[self._key(choice)] = index
        if target is not None:
            index = self._index_by_key.get(self._key(target), -1)
            if index >= 0:
                self.combo.setCurrentIndex(index)
                self._selected = target

    def _on_type_toggled(self, checked: bool):
        if not checked or self._updating:
            return
        type_ = VIDEO if self.sender() is self.rb_video else AUDIO
        candidates = self._choices_of(type_)
        if not candidates:
            return

        target = self._default_of(type_)
        self._updating = True
        try:
            self._selected = None
            self._populate_combo(type_, target)
        finally:
            self._updating = False

        self.formatChanged.emit(target)

    def _on_combo_changed(self, index: int):
        if self._updating or index < 0:
            return
        choice = self.combo.itemData(index)
        if choice is not None:
            self._selected = choice
            self.formatChanged.emit(choice)

    def set_thumbnail(self, data):
        """Set the thumbnail, or the placeholder when no image is available."""
        pixmap = pixmap_from_bytes(data)
        self._has_thumbnail = pixmap is not None
        if pixmap is None:
            pixmap = thumbnail_placeholder_pixmap()
        self.thumb.setPixmap(pixmap)

    def refresh_placeholder(self):
        """Re-render the placeholder after a theme change."""
        if self._showing_video and not self._has_thumbnail:
            self.thumb.setPixmap(thumbnail_placeholder_pixmap())


def _fit_thumbnail(pixmap: QPixmap) -> QPixmap:
    """Cover the preview slot and centre-crop to exactly THUMB_W x THUMB_H."""
    scaled = pixmap.scaled(
        THUMB_W,
        THUMB_H,
        Qt.AspectRatioMode.KeepAspectRatioByExpanding,
        Qt.TransformationMode.SmoothTransformation,
    )
    x = max(0, (scaled.width() - THUMB_W) // 2)
    y = max(0, (scaled.height() - THUMB_H) // 2)
    return scaled.copy(x, y, THUMB_W, THUMB_H)


def thumbnail_placeholder_pixmap() -> QPixmap:
    """The themed "no thumbnail" image, scaled to the preview slot."""
    from gui.common import theme

    pixmap = QPixmap(theme.asset("images/thumbnail-placeholder.svg"))
    if pixmap.isNull():
        pixmap = QPixmap(THUMB_W, THUMB_H)
        pixmap.fill(QColor(theme.color("surface")))
    return _fit_thumbnail(pixmap)


def pixmap_from_bytes(data):
    """Scale raw image bytes into a preview pixmap, or None on failure."""
    if not data:
        return None

    pixmap = QPixmap()
    if not pixmap.loadFromData(data):
        return None
    return _fit_thumbnail(pixmap)


def fetch_thumbnail_bytes(url) -> bytes | None:
    """Blocking thumbnail fetch; callers run it in a worker thread."""
    if not url:
        return None
    try:
        import requests

        response = requests.get(url, timeout=8)
        response.raise_for_status()
        return response.content
    except Exception:
        return None
