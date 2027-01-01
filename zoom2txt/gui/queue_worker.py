"""La cola: procesa las clases de una en una y se recupera sola de los cortes."""

from __future__ import annotations

import threading
import time
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QThread, Signal

from zoom2txt.ai_models import next_pacific_midnight
from zoom2txt.blackboard.access import LoginNeeded, zoom_access
from zoom2txt.blackboard.registry import Registry
from zoom2txt.config import Settings
from zoom2txt.core.pipeline import has_partial_transcription, local_completion_ready, run_pipeline
from zoom2txt.google_errors import is_network_error
from zoom2txt.keep_awake import allow_sleep, keep_awake
from zoom2txt.progress import ProgressLog
from zoom2txt.security import redact
from zoom2txt.storage import StateStore, resolve_course_name
from zoom2txt.transcription.gemini_client import GeminiAuthError, GeminiUnavailable
from zoom2txt.transcription.quota import GeminiDailyQuota, quota_resume_time

# Segundos antes de cada nuevo intento; el último valor se repite.
OFFLINE_PAUSES = (30, 60, 120, 300)
BUSY_PAUSES = (300, 600, 900)
MAX_WAIT = 6 * 3600  # sin ningún avance en este tiempo, la tanda se detiene
SAVED_FIELDS = ("course_id", "meeting_id", "course_name", "source", "video")


@dataclass(frozen=True)
class _Outcome:
    state: str  # done, failed o pending
    text: str = ""  # la ruta del TXT, el problema o por qué espera
    stop: str = ""  # si ya no se puede seguir: paused, quota, login, auth u offline


class QueueWorker(QThread):
    """Todas las clases pasan por aquí: las de Blackboard, un enlace pegado, un archivo
    propio o una que se retoma desde Historial.

    Si falta Internet o Google está saturado, espera y reintenta la misma clase. Si se agota
    la cuota, termina lo que no necesita red y devuelve el resto para seguir después.

    Cada entrada es un ``dict`` con ``job_key`` y ``name``; según su origen lleva también
    ``course_id``/``meeting_id``, ``play_url``/``password`` o ``source="local"``/``video``."""

    log = Signal(str)
    stage = Signal(int)
    progress = Signal(int, float, str)  # (paso, fracción 0-1 o -1, detalle)
    item_started = Signal(int)
    item_finished = Signal(int, str, str)  # (posición, done|failed|pending, ruta o motivo)
    waiting = Signal(int, str)  # segundos para reintentar y motivo; (0, "") cuando sigue
    quota_paused = Signal(list, float)
    login_needed = Signal(list)
    all_done = Signal(int, int)

    def __init__(self, items: list[dict], settings: Settings, parent=None):
        super().__init__(parent)
        self._settings = settings
        self._work = list(items)
        self._skipped: set[int] = set()
        self._position = 0
        self._accepting = True
        self._lock = threading.Lock()
        self._retry_now = threading.Event()
        self.cancel_event = threading.Event()

    # ── Desde la ventana ──────────────────────────────────────────
    def cancel(self) -> None:
        self.cancel_event.set()
        self._retry_now.set()

    def retry_now(self) -> None:
        """Acorta la espera actual: el estudiante ya recuperó la conexión."""
        self._retry_now.set()

    def enqueue(self, items: list[dict]) -> bool:
        """Agrega clases al final de la tanda. False si la tanda ya no admite más."""
        with self._lock:
            if self._accepting:
                self._work.extend(items)
            return self._accepting

    def skip(self, index: int) -> None:
        """La clase en esta posición ya no se procesa, si todavía no le llegó su turno."""
        self._skipped.add(index)

    # ── Tanda ─────────────────────────────────────────────────────
    def _take(self) -> tuple[int, dict] | None:
        """La siguiente clase, o None; desde entonces la tanda no admite más."""
        with self._lock:
            if self._position == len(self._work):
                self._accepting = False
                return None
            self._position += 1
            return self._position - 1, self._work[self._position - 1]

    def run(self) -> None:
        ok = failed = 0
        try:
            self._store = StateStore(self._settings)
            self._registry = Registry(self._settings, self._store)
            with keep_awake():
                ok, failed = self._run_all()
        except Exception as exc:  # noqa: BLE001 — la ventana siempre debe saber que terminó
            self.log.emit(f"[!] La cola se detuvo: {redact(exc)}")
        self.all_done.emit(ok, failed)

    def _run_all(self) -> tuple[int, int]:
        seen: dict[str, _Outcome] = {}
        held: dict[str, dict] = {}  # clases que esperan la cuota o el inicio de sesión
        stop = ""  # por qué ya no se empiezan más clases
        while (entry := self._take()) is not None:
            index, item = entry
            key = item["job_key"]
            if index in self._skipped:
                self.item_finished.emit(index, "pending", "")
                continue
            # Una que falló y se volvió a añadir se intenta otra vez: quizá ya está corregida.
            if key not in seen or seen[key].state != "done":
                if self._must_skip(stop, key):
                    seen[key] = _Outcome("pending")
                else:
                    seen[key] = self._attempt(index, item)
                    stop = seen[key].stop or stop
                if seen[key].state == "pending" and stop in ("quota", "login"):
                    held[key] = item
            self.item_finished.emit(index, seen[key].state, seen[key].text)
        if held and not self.cancel_event.is_set():
            if stop == "quota":
                self.quota_paused.emit(list(held.values()), self._quota_resume_at())
            else:
                self.login_needed.emit(list(held.values()))
        states = [outcome.state for outcome in seen.values()]
        return states.count("done"), states.count("failed")

    def _must_skip(self, stop: str, key: str) -> bool:
        if self.cancel_event.is_set():
            return True
        # Sin cuota todavía se termina una clase que ya tiene todos sus tramos en esta PC.
        return bool(stop) and not (
            stop == "quota" and local_completion_ready(self._settings, key, self._store)
        )

    def _attempt(self, index: int, item: dict) -> _Outcome:
        """Procesa una clase y convierte cualquier fallo en lo que la tanda debe hacer."""
        try:
            return _Outcome("done", self._process(index, item))
        except InterruptedError:
            return _Outcome("pending", "En pausa.", "paused")
        except GeminiDailyQuota as exc:
            self.log.emit(f"[i] {redact(exc)}")
            return _Outcome("pending", redact(exc), "quota")
        except LoginNeeded as exc:
            self.log.emit(f"[!] {redact(exc)}")
            return _Outcome("pending", redact(exc), "login")
        except GeminiAuthError as exc:
            self.log.emit(f"[!] {redact(exc)} La tanda se detiene.")
            return _Outcome("failed", redact(exc), "auth")
        except Exception as exc:  # noqa: BLE001 — una clase con problemas no frena a las demás
            if self._pauses_for(exc):
                self.log.emit(f"[!] {redact(exc)} La tanda se detiene; continúala más tarde.")
                return _Outcome("pending", redact(exc), "offline")
            self.log.emit(f"[!] {item['name']}: {redact(exc)}")
            return _Outcome("failed", redact(exc))

    def _quota_resume_at(self) -> float:
        now = time.time()
        use_fallback = bool(self._settings.transcribe_fallback)
        resume = quota_resume_time(self._store, use_fallback, now=now)
        return float(resume or next_pacific_midnight(now) + 120)

    # ── Una clase ─────────────────────────────────────────────────
    def _process(self, index: int, item: dict) -> str:
        """Termina una clase y devuelve la ruta de su TXT, reintentando lo que haga falta."""
        self.log.emit(f"[i] Clase {index + 1} de {len(self._work)}: {item['name']}")
        self.item_started.emit(index)
        attempt = 0
        waited = 0.0
        while True:
            had_pieces = self._has_pieces(item)
            try:
                txt = self._run_class(item)
            except Exception as exc:
                pauses = self._pauses_for(exc)
                if not pauses:
                    raise
                if not had_pieces and self._has_pieces(item):
                    attempt, waited = 0, 0.0  # hubo avance: se empieza a contar de nuevo
                pause = pauses[min(attempt, len(pauses) - 1)]
                if waited + pause > MAX_WAIT:
                    raise
                attempt += 1
                waited += pause
                self.log.emit(f"[i] {redact(exc)}")
                self._wait(pause, offline=pauses is OFFLINE_PAUSES)
                continue
            if txt is None:
                raise InterruptedError("Clase en pausa.")
            return str(txt)

    def _has_pieces(self, item: dict) -> bool:
        return has_partial_transcription(self._settings, item["job_key"], self._store)

    @staticmethod
    def _pauses_for(exc: Exception) -> tuple[int, ...]:
        """Esperas para un fallo pasajero; vacío si reintentar no lo arregla."""
        if isinstance(exc, GeminiUnavailable):
            return OFFLINE_PAUSES if exc.offline else BUSY_PAUSES
        return OFFLINE_PAUSES if is_network_error(exc) else ()

    def _wait(self, seconds: float, *, offline: bool) -> None:
        """Espera con cuenta atrás. Se acorta con ``retry_now`` y termina con ``cancel``."""
        reason = "Sin conexión" if offline else "Google está saturado"
        self.log.emit(f"[i] {reason}: la app sigue sola en {seconds:.0f} s.")
        self._retry_now.clear()
        until = time.monotonic() + seconds
        with allow_sleep() if offline else nullcontext():
            while (left := until - time.monotonic()) > 0 and not self.cancel_event.is_set():
                self.waiting.emit(int(left + 0.999), reason)
                if self._retry_now.wait(min(1.0, left)):
                    break
        self.waiting.emit(0, "")
        if self.cancel_event.is_set():
            raise InterruptedError("Clase en pausa.")

    def _run_class(self, item: dict) -> Path | None:
        key = item["job_key"]
        known = self._store.get("catalog", key)
        course_id = str(item.get("course_id") or known.get("course_id") or "")
        meeting_id = str(item.get("meeting_id") or known.get("meeting_id") or "")
        from_blackboard = bool(course_id and meeting_id) and item.get("source") != "local"
        if from_blackboard:
            done = self._store.get("recording", key)
            if done.get("status") == "done" and self._registry.is_processed(course_id, meeting_id):
                return Path(done["path"])
        fields = {name: item[name] for name in SAVED_FIELDS if item.get(name)}
        name = resolve_course_name(self._store, course_id, key, fields.get("course_name", ""))
        if name:
            fields["course_name"] = name
        self._store.put("job", key, **fields)
        txt = run_pipeline(
            item.get("play_url", ""),
            self._password(item, from_blackboard),
            item["name"],
            self._settings,
            ProgressLog(self.log.emit, self.progress.emit),
            self.stage.emit,
            self.cancel_event,
            job_key=key,
            access=(
                (lambda: zoom_access(self._settings, course_id, meeting_id, key, self.log.emit))
                if from_blackboard
                else None
            ),
        )
        if txt is not None and from_blackboard:
            self._registry.mark_done(course_id, meeting_id, item["name"], txt)
        return txt

    def _password(self, item: dict, from_blackboard: bool) -> str:
        """La de la grabación o, en un enlace suelto, la que está guardada en esta PC."""
        if item.get("password"):
            return item["password"]
        if (
            from_blackboard
            or item.get("source") == "local"
            or local_completion_ready(self._settings, item["job_key"], self._store)
        ):
            return ""
        from zoom2txt.auth.credentials import get_zoom_password

        return get_zoom_password(self._settings.zoom_user) or ""
