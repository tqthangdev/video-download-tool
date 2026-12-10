"""Configuration dialog for the optional Chrome Extension Bridge."""

from __future__ import annotations

import asyncio

from PyQt6.QtWidgets import (
    QApplication,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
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
from gui.common.widgets import make_checkbox


class ExtensionDialog(QDialog):
    """Edits extension bridge and URL protocol settings."""

    def __init__(self, parent=None, runtime=None):
        super().__init__(parent)

        self.setWindowTitle(tr("extension_config_title"))
        self.setMinimumWidth(660)
        self.setSizeGripEnabled(True)

        self.runtime = runtime
        self._token = str(CONFIG.get("extension_token") or "")
        self._label_width = max(
            QLabel(tr(key)).sizeHint().width()
            for key in (
                "extension_id",
                "extension_port",
                "extension_status",
                "extension_token",
            )
        )

        # Main layout
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)

        description = QLabel(tr("extension_config_description"))
        description.setObjectName("meta_label")
        description.setWordWrap(True)
        layout.addWidget(description)

        # --------------------------------------------------
        # 1. Connection
        # --------------------------------------------------
        connection_group = QGroupBox(tr("extension_connection_section"))
        connection_form = QFormLayout(connection_group)
        connection_form.setContentsMargins(12, 16, 12, 12)
        connection_form.setHorizontalSpacing(14)
        connection_form.setVerticalSpacing(10)
        connection_form.setFieldGrowthPolicy(
            QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow
        )

        self.extension_cb = make_checkbox(tr("extension_enable"))
        self.extension_cb.setChecked(
            bool(CONFIG.get("extension_enabled", False))
        )
        connection_form.addRow(self.extension_cb)

        self.extension_id_input = QLineEdit(
            str(CONFIG.get("extension_id") or "")
        )
        self.extension_id_input.setPlaceholderText("a" * 32)
        self.extension_id_input.setMaxLength(32)
        self.extension_id_input.setToolTip(tr("extension_id_hint"))
        connection_form.addRow(
            self._form_label("extension_id"),
            self.extension_id_input
        )

        self.port_input = QLineEdit(
            str(CONFIG.get("extension_port", 47821))
        )
        self.port_input.setMaxLength(5)
        connection_form.addRow(
            self._form_label("extension_port"),
            self.port_input
        )

        self.extension_status_label = QLabel(self._status_text())
        self.extension_status_label.setObjectName("meta_label")
        self.extension_status_label.setWordWrap(True)
        connection_form.addRow(
            self._form_label("extension_status"),
            self.extension_status_label
        )

        layout.addWidget(connection_group)

        # --------------------------------------------------
        # 2. Authentication
        # --------------------------------------------------
        token_group = QGroupBox(tr("extension_security_section"))
        token_form = QFormLayout(token_group)
        token_form.setContentsMargins(12, 16, 12, 12)
        token_form.setHorizontalSpacing(14)
        token_form.setVerticalSpacing(10)
        token_form.setFieldGrowthPolicy(
            QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow
        )

        token_description = QLabel(tr("extension_token_hint"))
        token_description.setObjectName("meta_label")
        token_description.setWordWrap(True)
        token_form.addRow(token_description)

        self.token_input = QLineEdit(self._token)
        self.token_input.setReadOnly(True)
        self.token_input.setEchoMode(
            QLineEdit.EchoMode.Password
        )
        self.token_input.setMinimumHeight(32)

        self.btn_copy_token = QPushButton(
            tr("extension_copy_token")
        )
        self.btn_regenerate_token = QPushButton(
            tr("extension_regenerate")
        )

        self.btn_copy_token.clicked.connect(self._copy_token)
        self.btn_regenerate_token.clicked.connect(
            self._regenerate_token
        )

        token_field = QWidget()
        token_row = QHBoxLayout(token_field)
        token_row.setContentsMargins(0, 0, 0, 0)
        token_row.setSpacing(8)
        token_row.addWidget(self.token_input, 1)
        token_row.addWidget(self.btn_copy_token)
        token_row.addWidget(self.btn_regenerate_token)
        token_form.addRow(self._form_label("extension_token"), token_field)
        layout.addWidget(token_group)

        # --------------------------------------------------
        # 3. Application behavior
        # --------------------------------------------------
        behavior_group = QGroupBox(
            tr("extension_behavior_section")
        )
        behavior_layout = QVBoxLayout(behavior_group)
        behavior_layout.setContentsMargins(12, 12, 12, 10)
        behavior_layout.setSpacing(6)

        self.close_to_tray_cb = make_checkbox(
            tr("extension_close_to_tray")
        )
        self.close_to_tray_cb.setChecked(
            bool(CONFIG.get("extension_close_to_tray", True))
        )

        behavior_layout.addWidget(self.close_to_tray_cb)

        behavior_hint = QLabel(tr("extension_close_to_tray_hint"))
        behavior_hint.setObjectName("meta_label")
        behavior_hint.setWordWrap(True)
        behavior_layout.addWidget(behavior_hint)

        layout.addWidget(behavior_group)

        # --------------------------------------------------
        # 4. URL Protocol
        # --------------------------------------------------
        protocol_group = QGroupBox(
            tr("extension_protocol_section")
        )
        protocol_form = QFormLayout(protocol_group)
        protocol_form.setContentsMargins(12, 16, 12, 12)
        protocol_form.setHorizontalSpacing(14)
        protocol_form.setVerticalSpacing(10)
        protocol_form.setFieldGrowthPolicy(
            QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow
        )

        self.protocol_status_label = QLabel(
            self._protocol_text()
        )
        self.protocol_status_label.setObjectName("meta_label")
        self.protocol_status_label.setWordWrap(True)

        self.btn_register_protocol = QPushButton(
            tr("protocol_register")
        )
        self.btn_unregister_protocol = QPushButton(
            tr("protocol_unregister")
        )

        self.btn_register_protocol.clicked.connect(
            self._register_protocol
        )
        self.btn_unregister_protocol.clicked.connect(
            self._unregister_protocol
        )

        protocol_field = QWidget()
        protocol_row = QHBoxLayout(protocol_field)
        protocol_row.setContentsMargins(0, 0, 0, 0)
        protocol_row.setSpacing(8)
        protocol_row.addWidget(self.protocol_status_label, 1)
        protocol_row.addWidget(self.btn_register_protocol)
        protocol_row.addWidget(self.btn_unregister_protocol)
        protocol_form.addRow(self._form_label("extension_status"), protocol_field)

        protocol_hint = QLabel(tr("extension_protocol_hint"))
        protocol_hint.setObjectName("meta_label")
        protocol_hint.setWordWrap(True)
        protocol_form.addRow(protocol_hint)

        layout.addWidget(protocol_group)

        # --------------------------------------------------
        # Runtime status
        # --------------------------------------------------
        if self.runtime is not None:
            self.runtime.statusChanged.connect(
                self._on_runtime_status
            )

        # --------------------------------------------------
        # Dialog actions
        # --------------------------------------------------
        buttons = QDialogButtonBox()

        btn_apply = buttons.addButton(
            tr("apply"),
            QDialogButtonBox.ButtonRole.AcceptRole
        )
        btn_cancel = buttons.addButton(
            tr("cancel"),
            QDialogButtonBox.ButtonRole.RejectRole
        )

        btn_apply.setDefault(True)
        btn_apply.setObjectName("primary")

        btn_apply.clicked.connect(self._on_apply)
        btn_cancel.clicked.connect(self.reject)

        layout.addWidget(buttons)

        apply_pointer_cursors(self)
        self.setFocus()

    def _form_label(self, key: str) -> QLabel:
        label = QLabel(tr(key))
        label.setMinimumWidth(self._label_width)
        return label

    def _on_runtime_status(self, _status: str):
        self.extension_status_label.setText(self._status_text())

    @staticmethod
    def status_text(status: str) -> str:
        keys = {
            "disabled": "extension_status_disabled",
            "origin_not_configured": "extension_status_origin_missing",
            "listening": "extension_status_listening",
            "running": "extension_status_listening",
            "port_in_use": "extension_status_port_in_use",
            "stopped": "extension_status_stopped",
        }
        return tr(keys.get(status, "extension_status_stopped"))

    def _status_text(self) -> str:
        status = (
            getattr(self.runtime, "status", "disabled")
            if self.runtime is not None
            else "disabled"
        )
        return self.status_text(status)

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
        extension_enabled = self.extension_cb.isChecked()
        extension_id = self.extension_id_input.text().strip()

        if extension_id and not is_valid_extension_id(extension_id):
            QMessageBox.critical(
                self,
                tr("error"),
                tr("extension_id_invalid"),
            )
            self.extension_id_input.setFocus()
            return
        if extension_enabled and not extension_id:
            QMessageBox.critical(
                self,
                tr("error"),
                tr("extension_status_origin_missing"),
            )
            self.extension_id_input.setFocus()
            return

        try:
            extension_port = int(self.port_input.text().strip())
        except ValueError:
            extension_port = 0
        if not 1 <= extension_port <= 65535:
            QMessageBox.critical(
                self,
                tr("error"),
                tr("extension_port_invalid"),
            )
            self.port_input.setFocus()
            return

        new_config = dict(CONFIG)
        new_config["extension_enabled"] = extension_enabled
        new_config["extension_id"] = extension_id
        new_config["extension_port"] = extension_port
        new_config["extension_close_to_tray"] = self.close_to_tray_cb.isChecked()
        if extension_enabled:
            new_config["extension_token"] = self._token or ensure_extension_token(
                new_config
            )
        elif self._token:
            new_config["extension_token"] = self._token

        if save_config(new_config):
            CONFIG.clear()
            CONFIG.update(new_config)
            self.accept()
        else:
            QMessageBox.critical(self, tr("error"), tr("save_error"))
