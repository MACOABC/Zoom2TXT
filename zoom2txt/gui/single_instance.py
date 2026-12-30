"""Una sola copia de la app por perfil: al abrirla otra vez, la que ya estaba pasa al frente."""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

from PySide6.QtCore import QLockFile, QObject, Signal
from PySide6.QtNetwork import QLocalServer, QLocalSocket

from zoom2txt.local_media import is_media

WAIT_MS = 2_000


class SingleInstance(QObject):
    activated = Signal(list)  # archivos (Path) con los que se abrió la otra copia

    def __init__(self, data_dir: Path, parent=None):
        super().__init__(parent)
        profile = hashlib.sha256(str(Path(data_dir).resolve()).casefold().encode()).hexdigest()
        self._name = f"zoom2txt-gemini-{profile[:16]}"
        self._lock = QLockFile(str(Path(data_dir) / "application.lock"))
        self._server = QLocalServer(self)
        self._server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        self._server.newConnection.connect(self._on_connection)

    def acquire(self) -> bool:
        """True si no hay otra copia abierta con estos datos."""
        if not self._lock.tryLock(0):
            return False
        QLocalServer.removeServer(self._name)  # en Linux un cierre brusco deja el canal
        self._server.listen(self._name)
        return True

    def release(self) -> None:
        self._server.close()
        self._lock.unlock()

    def call_first(self, files: list[Path]) -> bool:
        """Pide a la copia abierta que pase al frente con estos archivos; False si no responde."""
        if sys.platform == "win32":
            import ctypes

            # Sin este permiso Windows solo hace parpadear la otra ventana en la barra de tareas.
            ctypes.windll.user32.AllowSetForegroundWindow(-1)
        socket = QLocalSocket()
        socket.connectToServer(self._name)
        if not socket.waitForConnected(WAIT_MS):
            return False
        socket.write(json.dumps([str(path.resolve()) for path in files]).encode() + b"\n")
        return socket.waitForReadyRead(WAIT_MS)

    def _on_connection(self) -> None:
        socket = self._server.nextPendingConnection()
        socket.disconnected.connect(socket.deleteLater)
        socket.readyRead.connect(lambda: self._receive(socket))
        self._receive(socket)  # el pedido pudo llegar junto con la conexión

    def _receive(self, socket: QLocalSocket) -> None:
        if not socket.canReadLine():
            return
        try:
            names = json.loads(bytes(socket.readLine()).decode())
            files = [path for path in map(Path, names) if is_media(path)]
        except (ValueError, TypeError, OSError):
            files = []
        socket.write(b"ok\n")
        socket.flush()
        self.activated.emit(files)
