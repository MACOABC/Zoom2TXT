"""La cola vista desde la ventana: qué clases lleva, cómo va cada una y cuándo sigue sola."""

from __future__ import annotations

import copy
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QObject, QTimer, Signal

from zoom2txt import config
from zoom2txt.ai_models import next_pacific_midnight
from zoom2txt.blackboard.registry import Registry
from zoom2txt.config import Settings
from zoom2txt.gui.queue_worker import QueueWorker
from zoom2txt.security import read_private_json, write_private_json
from zoom2txt.storage import StateStore, file_ok
from zoom2txt.transcription.quota import quota_available, quota_resume_time
from zoom2txt.work_items import missing_setup
from zoom2txt.workflow import LOCAL_ZONE

STEPS = ("Obteniendo el video", "Preparando el audio", "Transcribiendo", "Verificando el texto")
STEP_SHARE = (0.35, 0.10, 0.50, 0.05)  # parte aproximada del tiempo de una clase
RESUME_CHECK_MS = 30_000


@dataclass(eq=False)  # dos intentos de la misma clase son entradas distintas
class Entry:
    """Una clase de la cola. ``state``: queued, running, done, failed o paused."""

    item: dict
    state: str = "queued"
    detail: str = ""  # por qué falló o por qué espera
    txt: str = ""

    @property
    def key(self) -> str:
        return self.item["job_key"]

    @property
    def name(self) -> str:
        return self.item["name"]


def entry_status(entry: Entry, step: int) -> tuple[str, str]:
    """Cómo se muestra una clase de la cola: (texto, tono)."""
    if entry.state == "running":
        return STEPS[step], "info"
    return {
        "queued": ("En cola", "neutral"),
        "done": ("TXT listo", "success"),
        "failed": ("Por resolver", "error"),
        "paused": ("En pausa", "warning"),
    }[entry.state]


class QueueController(QObject):
    """Dueña de la tanda: la arranca, la amplía, la pausa y la retoma al volver la cuota.

    Lo que falta se guarda cifrado en disco en cada cambio. Si la app se cierra a medias,
    al abrirla de nuevo la cola sigue ahí, en pausa."""

    log = Signal(str)
    changed = Signal()  # algo cambió: volver a pintar la barra y la lista
    entry_changed = Signal(str)  # la clase con esta clave cambió de estado
    class_ready = Signal(str, str)  # (nombre, ruta del TXT)
    finished = Signal(int, int)  # (terminadas, con problemas) al detenerse la tanda
    login_needed = Signal(list)

    def __init__(
        self,
        settings: Settings,
        parent: QObject | None = None,
        make_worker: Callable[..., QueueWorker] = QueueWorker,
    ):
        super().__init__(parent)
        self._settings = settings
        self._make_worker = make_worker
        self._worker: QueueWorker | None = None
        self._batch: list[Entry] = []  # en el orden en que las procesa el hilo
        self._late: list[dict] = []  # llegaron cuando la tanda ya cerraba
        self._namespace = StateStore(settings).namespace
        self.entries: list[Entry] = []
        self.current: Entry | None = None
        self.step = 0
        self.fraction = -1.0
        self.step_detail = ""
        self.waiting: tuple[int, str] | None = None  # (segundos, motivo) de un reintento
        self.pausing = False
        self.resume_at = 0.0  # hora en que se retoma sola; 0 si no está programado
        self.on_hold = False  # con Ajustes abierto no empieza nada por su cuenta
        self._timer = QTimer(self)
        self._timer.setInterval(RESUME_CHECK_MS)
        self._timer.timeout.connect(self.check_resume)

    # ── Consultas ─────────────────────────────────────────────────
    def running(self) -> bool:
        return self._worker is not None

    def find(self, key: str) -> Entry | None:
        return next((entry for entry in self.entries if entry.key == key), None)

    def active(self, key: str) -> bool:
        """¿Está en la tanda en marcha, por empezar o en proceso?"""
        entry = self.find(key)
        return entry is not None and entry.state in ("queued", "running")

    def unfinished(self) -> list[dict]:
        """Lo que quedó sin terminar y se puede continuar o reintentar."""
        return [entry.item for entry in self.entries if entry.state in ("paused", "failed")]

    def _counted(self) -> list[Entry]:
        """La tanda sin las clases que se quitaron ni los intentos ya repetidos."""
        return [entry for entry in self._batch if entry in self.entries]

    def position(self) -> tuple[int, int]:
        """(número de la clase en curso, total de la tanda)."""
        batch = self._counted()
        return batch.index(self.current) + 1 if self.current in batch else 0, len(batch)

    def batch_progress(self) -> float:
        """Avance de toda la tanda, de 0 a 1."""
        batch = self._counted()
        if not batch:
            return 0.0
        done = float(sum(entry.state not in ("queued", "running") for entry in batch))
        if self.current is not None:
            done += sum(STEP_SHARE[: self.step])
            done += STEP_SHARE[self.step] * max(0.0, self.fraction)
        return done / len(batch)

    # ── Órdenes ───────────────────────────────────────────────────
    def add(self, items: list[dict]) -> int:
        """Procesa estas clases ahora o al final de la tanda en marcha. Devuelve cuántas
        entraron: una que ya está en la cola no se repite."""
        fresh: dict[str, dict] = {}
        for item in items:
            if not self.active(item["job_key"]):
                fresh.setdefault(item["job_key"], item)
        new = list(fresh.values())
        if not new:
            return 0
        if self.running():
            if not self._worker.enqueue(new):
                self._late.extend(new)  # la tanda está cerrando: salen en la siguiente
        else:
            self._start(new)
            return len(new)
        self._batch.extend(self._place(new))
        self._save()
        self.changed.emit()
        return len(new)

    def _place(self, items: list[dict]) -> list[Entry]:
        """Pone estas clases en la lista, en el lugar de una entrada anterior si la había."""
        placed = []
        for item in items:
            entry = Entry(item)
            old = self.find(entry.key)
            if old is None:
                self.entries.append(entry)
            else:
                self.entries[self.entries.index(old)] = entry
            placed.append(entry)
            self.entry_changed.emit(entry.key)
        return placed

    def _start(self, items: list[dict]) -> None:
        self.cancel_resume()
        self.entries = [entry for entry in self.entries if entry.state in ("paused", "failed")]
        self._batch = self._place(items)
        self.pausing = False
        # Con su propia copia, cambiar los ajustes no afecta a la tanda en marcha.
        worker = self._make_worker(items, copy.copy(self._settings), self)
        self._worker = worker
        worker.log.connect(self.log)
        worker.stage.connect(self._on_stage)
        worker.progress.connect(self._on_progress)
        worker.waiting.connect(self._on_waiting)
        worker.item_started.connect(self._on_started)
        worker.item_finished.connect(self._on_finished)
        worker.quota_paused.connect(self._on_quota)
        worker.login_needed.connect(self.login_needed)
        worker.all_done.connect(self._on_all_done)
        self._save()
        worker.start()
        self.changed.emit()

    def pause(self) -> None:
        """Detiene la tanda en cuanto sea seguro; lo hecho se conserva."""
        self.cancel_resume()
        if self.running():
            self.pausing = True
            self._worker.cancel()
            self.log.emit("[i] Pausando… Se conserva todo lo ya descargado y transcrito.")
            self.changed.emit()

    def retry_now(self) -> None:
        if self._worker is not None:
            self._worker.retry_now()

    def discard(self, key: str) -> None:
        """Quita de la lista una clase que no se está procesando. No borra nada de lo hecho."""
        entry = self.find(key)
        if entry is None or entry.state == "running":
            return
        if entry.item in self._late:
            self._late.remove(entry.item)
        elif entry.state == "queued" and self._worker is not None:
            self._worker.skip(self._batch.index(entry))
        self.entries.remove(entry)
        if not any(other.state == "paused" for other in self.entries):
            self.cancel_resume()
        self._save()
        self.entry_changed.emit(key)
        self.changed.emit()

    # ── Avisos del hilo ───────────────────────────────────────────
    def _set(self, entry: Entry, state: str, detail: str = "", txt: str = "") -> None:
        entry.state, entry.detail, entry.txt = state, detail, txt
        self.entry_changed.emit(entry.key)

    def _on_started(self, index: int) -> None:
        self.current = self._batch[index]
        self.step, self.fraction, self.step_detail = 0, -1.0, ""
        self._set(self.current, "running")
        self.changed.emit()

    def _on_stage(self, step: int) -> None:
        self.step, self.fraction, self.step_detail = step, -1.0, ""
        if self.current is not None:
            self.entry_changed.emit(self.current.key)
        self.changed.emit()

    def _on_progress(self, step: int, fraction: float, detail: str) -> None:
        if step == self.step:  # un aviso atrasado del paso anterior no retrocede la barra
            self.fraction, self.step_detail = fraction, detail
            self.changed.emit()

    def _on_waiting(self, seconds: int, reason: str) -> None:
        self.waiting = (seconds, reason) if seconds else None
        self.changed.emit()

    def _on_finished(self, index: int, state: str, text: str) -> None:
        entry = self._batch[index]
        if state == "done":
            self._set(entry, "done", txt=text)
            self.class_ready.emit(entry.name, text)
        else:
            self._set(entry, "failed" if state == "failed" else "paused", text)
        self.current = None
        self._save()
        self.changed.emit()

    def _on_quota(self, items: list[dict], resume_at: float) -> None:
        if not self._settings.auto_resume_quota:
            self.log.emit("[i] Pulsa «Continuar» cuando Google renueve la cuota.")
            return
        self.schedule_resume(resume_at)
        self.log.emit(
            f"[i] Si dejas la app abierta, la cola sigue sola a las {self.resume_time()} (Lima)."
        )

    def _on_all_done(self, ok: int, failed: int) -> None:
        worker, self._worker = self._worker, None
        worker.wait()  # avisa justo antes de terminar: es cosa de milisegundos
        worker.deleteLater()
        for entry in self._batch:
            if entry.state in ("queued", "running") and entry.item not in self._late:
                self._set(entry, "paused")  # el hilo se detuvo por un fallo inesperado
        self.current = None
        self.waiting = None
        self.pausing = False
        late, self._late = self._late, []
        if late:
            self._start(late)
            return
        self._save()
        self.finished.emit(ok, failed)
        self.changed.emit()
        self.settings_changed()

    # ── Reanudación al volver la cuota ────────────────────────────
    def schedule_resume(self, when: float) -> None:
        self.resume_at = float(when)
        self._timer.start()
        self.changed.emit()

    def resume_time(self) -> str:
        return datetime.fromtimestamp(self.resume_at, LOCAL_ZONE).strftime("%H:%M")

    def cancel_resume(self) -> None:
        self._timer.stop()
        if self.resume_at:
            self.resume_at = 0.0
            self.changed.emit()

    def check_resume(self, now: float | None = None) -> bool:
        """Retoma la cola si ya hay cuota. Devuelve True si la arrancó."""
        now = time.time() if now is None else float(now)
        if not self.resume_at or now < self.resume_at or self.running() or self.on_hold:
            return False
        store = StateStore(self._settings)
        use_fallback = bool(self._settings.transcribe_fallback)
        if not quota_available(store, use_fallback):
            renewal = quota_resume_time(store, use_fallback, now=now)
            self.resume_at = max(renewal or next_pacific_midnight(now) + 120, now + 60)
            self.changed.emit()
            return False
        from zoom2txt.health import pipeline_blockers

        self.cancel_resume()
        items = [entry.item for entry in self.entries if entry.state == "paused"]
        if not items:
            return False
        if missing_setup(self._settings, items) or pipeline_blockers(self._settings):
            self.log.emit(
                "[!] Ya hay cuota, pero falta corregir algo antes de seguir: míralo en Estado."
            )
            return False
        self.log.emit("[+] Google renovó la cuota de Gemini: la cola continúa.")
        self._start(items)
        return True

    # ── Cola guardada ─────────────────────────────────────────────
    def _file(self) -> Path:
        return config.DATA_DIR / "queue" / f"{self._namespace}.json"

    def _save(self) -> None:
        """Guarda lo que falta. Va cifrado: un enlace puede llevar su contraseña."""
        items = [entry.item for entry in self.entries if entry.state != "done"]
        path = self._file()
        try:
            if items:
                write_private_json(path, {"items": items})
            else:
                path.unlink(missing_ok=True)
        except (OSError, RuntimeError):
            pass  # sin copia en disco la cola funciona igual mientras la app esté abierta

    def settings_changed(self) -> None:
        """Con otra cuenta de Blackboard, muestra la cola de esa cuenta."""
        if not self._settings.auto_resume_quota:
            self.cancel_resume()
        if not self.running() and StateStore(self._settings).namespace != self._namespace:
            self.cancel_resume()
            self.restore()

    def restore(self) -> None:
        """Recupera, en pausa, lo que quedó pendiente la última vez."""
        store = StateStore(self._settings)
        self._namespace = store.namespace
        self.entries, self._batch = [], []
        path = self._file()
        try:
            items = read_private_json(path)["items"] if path.is_file() else []
        except (OSError, ValueError, KeyError, TypeError, RuntimeError):
            items = []
        processed = Registry(self._settings, store).processed_keys()
        for item in items:
            job = store.get("job", item["job_key"])
            ready = job.get("status") == "done" and file_ok(job.get("txt"))
            if not ready and item["job_key"] not in processed:
                self.entries.append(Entry(item, "paused", str(job.get("error") or "")))
        use_fallback = bool(self._settings.transcribe_fallback)
        if (
            self.entries
            and self._settings.auto_resume_quota
            and not quota_available(store, use_fallback)
        ):
            self.schedule_resume(quota_resume_time(store, use_fallback))
        self.changed.emit()
