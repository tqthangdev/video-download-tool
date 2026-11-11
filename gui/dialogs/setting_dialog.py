"""Settings dialog: edits the values stored in config.json."""

from __future__ import annotations

import asyncio

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from core.i18n import tr
from core.ipc.protocol import (
    is_protocol_registered,
    register_protocol,
    unregister_protocol,
)
from core.utils import (
    CONFIG,
    ensure_extension_token,
    is_valid_extension_id,
    regenerate_extension_token,
    save_config,
)
from gui.common.cursor_utils import apply_pointer_cursors
from gui.dialogs.help_dialog import HelpDialog
from gui.common.widgets import make_checkbox, make_combo, make_help_button

# Options offered by the Settings dropdowns.
WORKER_OPTIONS = tuple(range(1, 11))
CONNECTION_OPTIONS = (1, 2, 4, 8, 16)
VIDEO_QUALITY_OPTIONS = ("360p", "480p", "720p", "1080p", "1440p", "2160p")
AUDIO_BITRATE_OPTIONS = ("128k", "192k", "320k")

# Free-form settings whose empty value is meaningful (proxy off).
CLEARABLE_KEYS = {"proxy_url"}
PLACEHOLDERS = {"proxy_url": "socks5h://127.0.0.1:9050"}


def _combo_options(key: str):
    """Choices for a settings key, or None when the field stays a text box."""
    if key == "max_workers":
        return [(str(value), value) for value in WORKER_OPTIONS]
    if key == "download_connections":
        return [(str(value), value) for value in CONNECTION_OPTIONS]
    if key == "default_video_quality":
        return [(value, value) for value in VIDEO_QUALITY_OPTIONS]
    if key == "default_audio_bitrate":
        return [(value, value) for value in AUDIO_BITRATE_OPTIONS]
    return None


class SettingDialog(QDialog):
    """Modal to edit the values in config.json."""

    # (i18n label key, config key, i18n description key)
    FIELDS = [
        ("field_max_workers", "max_workers", "field_max_workers_desc"),
        ("field_download_connections", "download_connections", "field_download_connections_desc"),
        ("field_download_path", "download_path", "field_download_path_desc"),
        ("field_proxy_url", "proxy_url", "field_proxy_url_desc"),
        ("field_video_quality", "default_video_quality", "field_video_quality_desc"),
        ("field_audio_bitrate", "default_audio_bitrate", "field_audio_bitrate_desc"),
    ]

    def __init__(self, parent=None, network=None, runtime=None):
        super().__init__(parent)
        self.setWindowTitle(tr("settings_title"))
        self.setModal(True)
        self.setMinimumWidth(560)

        self.network = network
        self.runtime = runtime
        self._inputs = {}
        self._token = str(CONFIG.get("extension_token") or "")

        layout = QVBoxLayout(self)
        form = QFormLayout()

        for label_key, key, desc_key in self.FIELDS:
            label = tr(label_key)
            desc = tr(desc_key)
            value = CONFIG.get(key, "")

            options = _combo_options(key)
            if options is None:
                # Free-form value (the download folder) stays a text box.
                widget = QLineEdit(str(value))
                widget.setPlaceholderText(PLACEHOLDERS.get(key, ""))
            else:
                widget = make_combo()
                # Keep an unrecognised stored value selectable instead of
                # silently replacing it with the first option.
                if value not in [option_value for _, option_value in options]:
                    options = [(str(value), value), *options]
                for option_label, option_value in options:
                    widget.addItem(option_label, option_value)
                index = widget.findData(value)
                if index >= 0:
                    widget.setCurrentIndex(index)

            self._inputs[key] = widget

            btn_help = make_help_button(
                lambda _=False, t=label, d=desc: HelpDialog(t, d, self).exec()
            )

            row = QWidget()
            row.setFixedHeight(26)
            row_layout = QHBoxLayout(row)
            row_layout.setContentsMargins(0, 0, 0, 0)
            row_layout.setSpacing(4)
            row_layout.addWidget(widget, 1)
            row_layout.addWidget(btn_help)

            form.addRow(label, row)

        layout.addLayout(form)

        # ===== NETWORK (automatic fallback) =====
        self.network_cb = None
        self.browser_cb = None
        self.browser_ads_cb = None
        if self.network is not None:
            self.network_cb = make_checkbox(tr("network_fallback"))
            self.network_cb.setChecked(bool(CONFIG.get("network_enabled", True)))
            form.addRow(tr("network_label"), self.network_cb)

            self.browser_cb = make_checkbox(tr("browser_fallback"))
            self.browser_cb.setChecked(bool(CONFIG.get("browser_fallback", True)))
            self.browser_cb.setToolTip(tr("browser_fallback_hint"))
            form.addRow("", self.browser_cb)

            self.browser_ads_cb = make_checkbox(tr("browser_block_ads"))
            self.browser_ads_cb.setChecked(bool(CONFIG.get("browser_block_ads", True)))
            self.browser_ads_cb.setToolTip(tr("browser_block_ads_hint"))
            self.browser_ads_cb.setEnabled(self.browser_cb.isChecked())
            self.browser_cb.toggled.connect(self.browser_ads_cb.setEnabled)
            form.addRow("", self.browser_ads_cb)

            layout.addWidget(QLabel(tr("network_learned")))
            self.network_list = QListWidget()
            self.network_list.setFixedHeight(72)
            self.network_list.setSelectionMode(
                QAbstractItemView.SelectionMode.NoSelection
            )
            layout.addWidget(self.network_list)

            self.btn_clear_network = QPushButton(tr("network_clear"))
            self.btn_clear_network.clicked.connect(self._clear_network)
            layout.addWidget(self.btn_clear_network, 0, Qt.AlignmentFlag.AlignLeft)
            self._refresh_network_list()

        # ===== EXTENSION / PROTOCOL =====
        layout.addWidget(QLabel(tr("extension_label")))
        extension_form = QFormLayout()
        self.extension_cb = make_checkbox(tr("extension_enable"))
        self.extension_cb.setChecked(bool(CONFIG.get("extension_enabled", False)))
        extension_form.addRow("", self.extension_cb)

        self.extension_id_input = QLineEdit(str(CONFIG.get("extension_id") or ""))
        self.extension_id_input.setPlaceholderText("a" * 32)
        self.extension_id_input.setMaxLength(32)
        self.extension_id_input.setToolTip(tr("extension_id_hint"))
        extension_form.addRow(tr("extension_id"), self.extension_id_input)

        self.port_input = QLineEdit(str(CONFIG.get("extension_port", 47821)))
        self.port_input.setReadOnly(True)
        extension_form.addRow(tr("extension_port"), self.port_input)

        token_row = QWidget()
        token_layout = QHBoxLayout(token_row)
        token_layout.setContentsMargins(0, 0, 0, 0)
        token_layout.setSpacing(4)
        self.token_input = QLineEdit(self._token)
        self.token_input.setReadOnly(True)
        self.token_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.btn_copy_token = QPushButton(tr("extension_copy_token"))
        self.btn_regenerate_token = QPushButton(tr("extension_regenerate"))
        self.btn_copy_token.clicked.connect(self._copy_token)
        self.btn_regenerate_token.clicked.connect(self._regenerate_token)
        token_layout.addWidget(self.token_input, 1)
        token_layout.addWidget(self.btn_copy_token)
        token_layout.addWidget(self.btn_regenerate_token)
        extension_form.addRow(tr("extension_token"), token_row)

        self.extension_status_label = QLabel(self._status_text())
        self.extension_status_label.setObjectName("meta_label")
        extension_form.addRow(tr("extension_status"), self.extension_status_label)

        self.close_to_tray_cb = make_checkbox(tr("extension_close_to_tray"))
        self.close_to_tray_cb.setChecked(
            bool(CONFIG.get("extension_close_to_tray", True))
        )
        extension_form.addRow("", self.close_to_tray_cb)

        protocol_row = QWidget()
        protocol_layout = QHBoxLayout(protocol_row)
        protocol_layout.setContentsMargins(0, 0, 0, 0)
        protocol_layout.setSpacing(4)
        self.protocol_status_label = QLabel(self._protocol_text())
        self.protocol_status_label.setObjectName("meta_label")
        self.btn_register_protocol = QPushButton(tr("protocol_register"))
        self.btn_unregister_protocol = QPushButton(tr("protocol_unregister"))
        self.btn_register_protocol.clicked.connect(self._register_protocol)
        self.btn_unregister_protocol.clicked.connect(self._unregister_protocol)
        protocol_layout.addWidget(self.protocol_status_label, 1)
        protocol_layout.addWidget(self.btn_register_protocol)
        protocol_layout.addWidget(self.btn_unregister_protocol)
        extension_form.addRow(tr("protocol_label"), protocol_row)
        layout.addLayout(extension_form)

        if self.runtime is not None:
            self.runtime.statusChanged.connect(self._on_runtime_status)

        buttons = QDialogButtonBox()
        btn_apply = buttons.addButton(tr("apply"), QDialogButtonBox.ButtonRole.AcceptRole)
        btn_cancel = buttons.addButton(tr("cancel"), QDialogButtonBox.ButtonRole.RejectRole)
        btn_apply.clicked.connect(self._on_apply)
        btn_cancel.clicked.connect(self.reject)
        layout.addWidget(buttons)

        apply_pointer_cursors(self)
        self.setFocus()

    def _refresh_network_list(self):
        self.network_list.clear()
        hosts = self.network.learned_hosts() if self.network else {}
        if not hosts:
            self.network_list.addItem(tr("network_empty"))
            return
        for host, route in sorted(hosts.items()):
            expires = (route.expires_at or "")[:10]
            self.network_list.addItem(
                f"{host}   {route.transport}/{route.strategy or '-'}   "
                f"{tr('network_expires').format(date=expires)}"
            )

    def _clear_network(self):
        if self.network is not None:
            self.network.clear_learned()
            self._refresh_network_list()

    def _on_runtime_status(self, _status: str):
        self.extension_status_label.setText(self._status_text())

    def _status_text(self) -> str:
        status = getattr(self.runtime, "status", "disabled") if self.runtime else "disabled"
        keys = {
            "disabled": "extension_status_disabled",
            "origin_not_configured": "extension_status_origin_missing",
            "listening": "extension_status_listening",
            "running": "extension_status_listening",
            "port_in_use": "extension_status_port_in_use",
            "stopped": "extension_status_stopped",
        }
        return tr(keys.get(status, "extension_status_stopped"))

    def _protocol_text(self) -> str:
        try:
            registered = is_protocol_registered()
        except Exception:
            registered = False
        return tr("protocol_registered" if registered else "protocol_not_registered")

    def _copy_token(self):
        QApplication.clipboard().setText(self._token)

    def _regenerate_token(self):
        self._token = regenerate_extension_token(CONFIG)
        self.token_input.setText(self._token)
        if self.runtime is not None:
            self.runtime.stop_accepting()
            asyncio.ensure_future(self.runtime.restart_extension())

    def _register_protocol(self):
        ok, error = register_protocol()
        if not ok:
            QMessageBox.critical(
                self,
                tr("error"),
                f"{tr('protocol_failed')}:\n{error}",
            )
        self.protocol_status_label.setText(self._protocol_text())

    def _unregister_protocol(self):
        ok, error = unregister_protocol()
        if not ok:
            QMessageBox.critical(
                self,
                tr("error"),
                f"{tr('protocol_failed')}:\n{error}",
            )
        self.protocol_status_label.setText(self._protocol_text())

    def _on_apply(self):
        new_config = dict(CONFIG)
        for key, widget in self._inputs.items():
            if isinstance(widget, QComboBox):
                new_config[key] = widget.currentData()
            else:
                text = widget.text().strip()
                if text or key in CLEARABLE_KEYS:
                    new_config[key] = text

        if self.network_cb is not None:
            new_config["network_enabled"] = self.network_cb.isChecked()

        if self.browser_cb is not None:
            new_config["browser_fallback"] = self.browser_cb.isChecked()
            new_config["browser_block_ads"] = self.browser_ads_cb.isChecked()

        extension_enabled = self.extension_cb.isChecked()
        extension_id = self.extension_id_input.text().strip()
        new_config["extension_enabled"] = extension_enabled
        new_config["extension_id"] = extension_id
        new_config["extension_close_to_tray"] = self.close_to_tray_cb.isChecked()
        try:
            new_config["extension_port"] = int(self.port_input.text().strip())
        except ValueError:
            new_config["extension_port"] = int(CONFIG.get("extension_port", 47821))
        if extension_enabled:
            new_config["extension_token"] = self._token or ensure_extension_token(
                new_config
            )
        elif self._token:
            new_config["extension_token"] = self._token

        if extension_enabled and extension_id and not is_valid_extension_id(extension_id):
            self.extension_status_label.setText(
                tr("extension_status_origin_missing")
            )
        if save_config(new_config):
            CONFIG.clear()
            CONFIG.update(new_config)
            self.accept()
        else:
            QMessageBox.critical(self, tr("error"), tr("save_error"))
