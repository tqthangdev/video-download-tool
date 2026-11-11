"""Single-instance handoff over a user-scoped QLocalServer socket."""

from __future__ import annotations

import hashlib
import json
import logging
from typing import Optional

from PyQt6.QtCore import QObject, pyqtSignal
from PyQt6.QtNetwork import QLocalServer, QLocalSocket

from core.ipc.protocol import parse_protocol_url
from core.utils import BASE_DIR

logger = logging.getLogger(__name__)

MAX_MESSAGE_BYTES = 4096
CONNECT_TIMEOUT_MS = 500
WRITE_TIMEOUT_MS = 500


def socket_name() -> str:
    identity = hashlib.sha1(str(BASE_DIR).encode("utf-8")).hexdigest()[:16]
    return f"VideoDownloadTool-{identity}"


class SingleInstance(QObject):
    """Owns the first-instance server and sends validated commands to it."""

    messageReceived = pyqtSignal(dict)

    def __init__(self, name: Optional[str] = None, parent=None):
        super().__init__(parent)
        self.name = name or socket_name()
        self.server: Optional[QLocalServer] = None
        self._socket_buffers: dict[QLocalSocket, bytearray] = {}

    def acquire(self) -> bool:
        """Return True when this process owns the instance server."""
        probe = self._connect()
        if probe is not None:
            probe.disconnectFromServer()
            probe.deleteLater()
            return False

        server = QLocalServer(self)
        try:
            server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        except AttributeError:
            pass
        server.newConnection.connect(self._on_new_connection)
        if server.listen(self.name):
            self.server = server
            return True

        # Another process may have won the start race. If it is reachable, do
        # not touch its socket; otherwise recover a stale one and retry.
        probe = self._connect()
        if probe is not None:
            probe.disconnectFromServer()
            probe.deleteLater()
            server.deleteLater()
            return False
        QLocalServer.removeServer(self.name)
        if server.listen(self.name):
            self.server = server
            return True
        logger.error("[single-instance] could not listen on %s: %s", self.name, server.errorString())
        server.deleteLater()
        return False

    def send(self, payload: dict) -> bool:
        """Send one validated command to the owning instance."""
        if not self._validate_message(payload):
            return False
        try:
            raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        except (TypeError, ValueError):
            return False
        if len(raw) > MAX_MESSAGE_BYTES:
            return False
        socket = self._connect()
        if socket is None:
            return False
        try:
            socket.write(raw)
            if not socket.waitForBytesWritten(WRITE_TIMEOUT_MS):
                return False
            socket.disconnectFromServer()
            socket.waitForDisconnected(WRITE_TIMEOUT_MS)
            return True
        finally:
            socket.deleteLater()

    def stop(self) -> None:
        if self.server is not None:
            self.server.close()
            self.server = None
        QLocalServer.removeServer(self.name)
        for socket in list(self._socket_buffers):
            socket.deleteLater()
        self._socket_buffers.clear()

    def _connect(self) -> Optional[QLocalSocket]:
        socket = QLocalSocket(self)
        socket.connectToServer(self.name)
        if socket.waitForConnected(CONNECT_TIMEOUT_MS):
            return socket
        socket.deleteLater()
        return None

    def _on_new_connection(self) -> None:
        server = self.server
        if server is None:
            return
        while server.hasPendingConnections():
            socket = server.nextPendingConnection()
            if socket is None:
                return
            self._socket_buffers[socket] = bytearray()
            socket.readyRead.connect(lambda s=socket: self._read_socket(s))
            socket.disconnected.connect(lambda s=socket: self._drop_socket(s))

    def _read_socket(self, socket: QLocalSocket) -> None:
        buffer = self._socket_buffers.get(socket)
        if buffer is None:
            return
        chunk = bytes(socket.readAll())
        if len(buffer) + len(chunk) > MAX_MESSAGE_BYTES:
            self._drop_socket(socket)
            return
        buffer.extend(chunk)
        if chunk:
            try:
                payload = json.loads(buffer.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                return
            if self._validate_message(payload):
                self.messageReceived.emit(payload)
            self._drop_socket(socket)

    def _drop_socket(self, socket: QLocalSocket) -> None:
        self._socket_buffers.pop(socket, None)
        socket.disconnectFromServer()
        socket.deleteLater()

    @staticmethod
    def _validate_message(payload) -> bool:
        if not isinstance(payload, dict):
            return False
        action = payload.get("action")
        if action == "show":
            return set(payload) <= {"action"}
        if action == "background_open":
            url = payload.get("url")
            if url is None:
                return set(payload) <= {"action"}
            return (
                set(payload) <= {"action", "url"}
                and isinstance(url, str)
                and parse_protocol_url(url) == "open"
            )
        return False
