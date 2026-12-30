"""Hilos de trabajo de la ventana: hablan con ella solo por señales Qt.

La cola de clases vive aparte, en ``queue_worker.py``."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

from PySide6.QtCore import QThread, Signal

from zoom2txt.blackboard import weeks as wk
from zoom2txt.config import Settings
from zoom2txt.workflow import LOCAL_ZONE, WorkLedger


class ScanWorker(QThread):
    """Lee las grabaciones publicadas en cada curso y las guarda en el inventario."""

    log = Signal(str)
    needs_login = Signal()
    courses_loaded = Signal(object)
    done = Signal(list)  # lo que no se pudo revisar; vacío si todo salió bien
    failed = Signal(str)

    PARALLEL = 3  # cursos a la vez; cada uno con su propia sesión de Zoom

    def __init__(self, settings, parent=None, *, course_id=None):
        super().__init__(parent)
        self._settings = settings
        self._course_id = course_id
        self.cancel_event = threading.Event()

    def cancel(self):
        self.cancel_event.set()

    def run(self):
        from zoom2txt.security import redact

        try:
            courses = self._courses()
            if courses is None:
                self.needs_login.emit()
                return
            self.log.emit(f"[+] Revisando {len(courses)} curso(s) del ciclo.")
            with ThreadPoolExecutor(max_workers=self.PARALLEL) as pool:
                problems = [text for text in pool.map(self._scan_course, courses) if text]
            for text in problems:
                self.log.emit("[!] Revisión parcial: " + text)
            if self.cancel_event.is_set():
                self.log.emit("[i] Búsqueda cancelada. Se conserva lo que ya se había revisado.")
                return
            self.done.emit(problems)
        except Exception as exc:  # noqa: BLE001 — la ventana muestra el motivo
            self.failed.emit(redact(exc))

    def _courses(self) -> list[dict] | None:
        """Cursos del ciclo por revisar; None si hay que iniciar sesión."""
        from zoom2txt.blackboard.client import BlackboardClient

        client = BlackboardClient(self._settings.blackboard_url, self.log.emit)
        try:
            if not client.is_logged_in():
                return None
            courses = client.get_current_courses()
        finally:
            client.session.close()
        WorkLedger(self._settings).remember_courses(courses)
        self.courses_loaded.emit(courses)
        if self._course_id is None:
            return courses
        chosen = [course for course in courses if course["id"] == self._course_id]
        if not chosen:
            raise RuntimeError(
                "El curso elegido ya no está disponible en el ciclo detectado. "
                "Actualiza los cursos y elige uno de la lista."
            )
        return chosen

    def _scan_course(self, course: dict) -> str:
        """Guarda en el inventario las grabaciones de un curso. Devuelve el problema, si hubo."""
        from zoom2txt.blackboard.client import BlackboardClient
        from zoom2txt.security import redact

        if self.cancel_event.is_set():
            return ""
        course_id, name = course["id"], course["name"]
        ledger = WorkLedger(self._settings)
        # Cada entrada a Zoom cambia las cookies del curso: nunca se comparte la sesión.
        client = BlackboardClient(self._settings.blackboard_url, self.log.emit)
        try:
            content_id = client.find_zoom_content(course_id)
            if not content_id:
                ledger.course_error(course_id, name, "Módulo Zoom no disponible")
                if any(row.get("course_id") == course_id for row in ledger.store.list("catalog")):
                    return f"{name}: su módulo de Zoom ya no aparece"
                self.log.emit(f"[i] {name}: no usa Zoom en Blackboard.")
                return ""
            portal = client.open_zoom_portal(course_id, content_id)
            recordings = client.list_recordings(*portal, course_id, name)
            dated = [self._observed(course_id, name, item) for item in recordings]
            observed = [row for row in dated if row]
            complete = len(observed) == len(dated)
            ledger.remember_course(course_id, name, observed, complete=complete)
            self._explain_same_day(name, observed)
            return "" if complete else f"{name}: hay grabaciones sin una fecha válida"
        except Exception as exc:  # noqa: BLE001 — un curso con problemas no detiene a los demás
            ledger.course_error(course_id, name, redact(exc))
            return f"{name}: {redact(exc)}"
        finally:
            client.session.close()

    def _observed(self, course_id: str, course_name: str, recording) -> dict | None:
        """Una grabación como se guarda en el inventario; None si no trae una fecha válida."""
        from zoom2txt.blackboard.registry import recording_key, short_name_for

        try:
            stamp = datetime.fromisoformat(
                str(recording.extra.get("startTime", "")).replace("Z", "+00:00")
            )
        except ValueError:
            return None
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=UTC)  # Zoom entrega UTC aunque no lo diga
        start = stamp.astimezone(LOCAL_ZONE).strftime("%Y-%m-%d %H:%M:%S")
        try:
            duration = float(recording.extra.get("duration") or 0)
        except (TypeError, ValueError):
            duration = 0.0
        monday = wk.parse_start(self._settings.term_start)
        week = wk.week_of_str(monday, start) if monday else None
        label = f"Semana{week:02d}" if week else "Clase"
        key = recording_key(course_id, recording.meeting_id)
        return {
            "meeting_id": recording.meeting_id,
            "start_time": start,
            "duration": duration,
            "name": f"{short_name_for(course_name)}_{label}_{start[:10]}_{key[:8]}",
        }

    def _explain_same_day(self, course_name: str, observed: list[dict]) -> None:
        if not self._settings.longest_per_day:
            return
        days = [row["start_time"][:10] for row in observed]
        repeated = sorted({day for day in days if days.count(day) > 1})
        if repeated:
            self.log.emit(
                f"[i] {course_name}: hubo varias grabaciones el mismo día ({', '.join(repeated)}) "
                "y se propone la más larga. Puedes ver todas desde Ajustes."
            )


class MaintenanceWorker(QThread):
    """Reintenta en segundo plano las copias y subidas que quedaron pendientes."""

    log = Signal(str)
    done = Signal(int)

    def __init__(self, settings, parent=None):
        super().__init__(parent)
        self._settings = settings
        self.cancel_event = threading.Event()

    def cancel(self):
        self.cancel_event.set()

    def run(self):
        from zoom2txt.core.pipeline import retry_pending_copies
        from zoom2txt.security import redact

        completed = 0
        try:
            completed = retry_pending_copies(self._settings, self.log.emit, self.cancel_event)
        except Exception as exc:  # noqa: BLE001 — se volverá a intentar más tarde
            self.log.emit("[!] Copias pendientes: " + redact(exc))
        self.done.emit(completed)


class MaterialScanWorker(QThread):
    """Compara los archivos publicados en cada curso con los que ya están en esta PC."""

    log = Signal(str)
    needs_login = Signal()
    progress = Signal(int, int)  # cursos revisados y total
    found = Signal(list, list)  # (un resumen por curso, los archivos que faltan)
    failed = Signal(str)

    PARALLEL = 3

    def __init__(self, settings, parent=None):
        super().__init__(parent)
        self._settings = settings
        self.cancel_event = threading.Event()

    def cancel(self):
        self.cancel_event.set()

    def run(self):
        from zoom2txt.blackboard.client import BlackboardClient
        from zoom2txt.security import redact

        try:
            client = BlackboardClient(self._settings.blackboard_url, self.log.emit)
            try:
                if not client.is_logged_in():
                    self.needs_login.emit()
                    return
                courses = client.get_current_courses()
            finally:
                client.session.close()
            rows, missing = [], []
            with ThreadPoolExecutor(max_workers=self.PARALLEL) as pool:
                for row, files in pool.map(self._scan_course, courses):
                    rows.append(row)
                    missing.extend(files)
                    self.progress.emit(len(rows), len(courses))
            if self.cancel_event.is_set():
                self.log.emit("[i] Revisión del material cancelada.")
                return
            self.found.emit(rows, missing)
        except Exception as exc:  # noqa: BLE001 — la ventana muestra el motivo
            self.failed.emit(redact(exc))

    def _scan_course(self, course: dict) -> tuple[dict, list[dict]]:
        """El resumen de un curso y los archivos que hay que bajar."""
        from zoom2txt.blackboard.client import BlackboardClient
        from zoom2txt.blackboard.registry import short_name_for
        from zoom2txt.security import redact
        from zoom2txt.storage import StateStore, file_ok

        course_id, name = course["id"], course["name"]
        row = {"course": name, "total": 0, "missing": 0, "note": "", "error": False}
        if self.cancel_event.is_set():
            return row, []
        store = StateStore(self._settings)
        folder = (
            self._settings.materials_dir
            / store.namespace
            / f"{short_name_for(name)}_{course_id.strip('_')}"
        )
        missing = []
        client = BlackboardClient(self._settings.blackboard_url, self.log.emit)
        try:
            files = client.list_course_materials(course_id, name)
            for file in files:
                dest = _material_path(folder, file.rel_path)
                key = f"{course_id}:{file.content_id}:{file.attachment_id}"
                saved = store.get("material", key)
                if saved.get("version") != file.version or not file_ok(dest, saved.get("checksum", "")):
                    missing.append({"mf": file, "dest": dest, "key": key})
        except Exception as exc:  # noqa: BLE001 — un curso con problemas no detiene a los demás
            self.log.emit(f"[!] Material de {name}: {redact(exc)}")
            return {**row, "note": redact(exc), "error": True}, []
        finally:
            client.session.close()
        for issue in client.material_issues:
            self.log.emit(f"[!] Material de {name}: {issue}")
        notes = [f"No se pudo revisar: {issue}" for issue in client.material_issues]
        if client.coverage:
            notes.append(f"{len(client.coverage)} recursos sin archivos para descargar")
        return {
            "course": name,
            "total": len(files),
            "missing": len(missing),
            "note": "\n".join(notes),
            "error": bool(client.material_issues),
        }, missing


def _material_path(folder: Path, rel_path: str) -> Path:
    """Dónde se guarda un adjunto. Windows no admite rutas de más de 260 caracteres."""
    from zoom2txt.storage import safe_name

    dest = folder / rel_path
    if len(str(dest.resolve())) > 235:
        dest = folder / (safe_name(dest.stem, 60) + dest.suffix)
    if not dest.resolve().is_relative_to(folder.resolve()):
        raise ValueError("Ruta de material fuera de la carpeta permitida.")
    return dest


class MaterialDownloadWorker(QThread):
    """Baja los archivos que faltan y los deja listos para el asistente."""

    log = Signal(str)
    progress = Signal(int, int)
    finished_all = Signal(int, int)

    def __init__(self, settings, missing, parent=None):
        super().__init__(parent)
        self._settings = settings
        self._missing = missing
        self.cancel_event = threading.Event()

    def cancel(self):
        self.cancel_event.set()

    def run(self):
        from zoom2txt.blackboard.client import BlackboardClient
        from zoom2txt.security import redact
        from zoom2txt.storage import StateStore

        ok = failed = 0
        store = StateStore(self._settings)
        client = BlackboardClient(self._settings.blackboard_url, self.log.emit)
        try:
            for index, item in enumerate(self._missing, start=1):
                if self.cancel_event.is_set():
                    break
                name = item["mf"].filename
                try:
                    self._download(client, store, item)
                    ok += 1
                    self.log.emit(f"[+] Material descargado: {name}")
                except InterruptedError:
                    break
                except Exception as exc:  # noqa: BLE001 — se sigue con el siguiente archivo
                    failed += 1
                    self.log.emit(f"[!] {name}: {redact(exc)}")
                self.progress.emit(index, len(self._missing))
        finally:
            client.session.close()
        self.finished_all.emit(ok, failed)

    def _download(self, client, store, item: dict) -> None:
        from zoom2txt.rag_engine import SUPPORTED_EXTENSIONS, ingest_file
        from zoom2txt.security import redact
        from zoom2txt.storage import digest

        file, dest = item["mf"], item["dest"]
        size = client.download_attachment(file, dest, cancel=self.cancel_event)
        store.put(
            "material",
            item["key"],
            path=str(dest),
            version=file.version,
            size=size,
            checksum=digest(dest),
        )
        if dest.suffix.lower() not in SUPPORTED_EXTENSIONS:
            return
        try:
            ingest_file(
                self._settings,
                dest,
                course_id=file.course_id,
                course_name=file.course_name,
                title=file.filename,
                store=store,
            )
        except Exception as exc:  # noqa: BLE001 — el archivo ya está guardado
            self.log.emit(f"[i] {file.filename} no se pudo leer para el asistente: {redact(exc)}")


class RagSyncWorker(QThread):
    """Sincroniza e indexa transcripciones y materiales locales en un hilo secundario."""

    progress = Signal(int, int, str)
    done = Signal(dict)
    failed = Signal(str)

    def __init__(self, settings: Settings, parent=None):
        super().__init__(parent)
        self._settings = settings
        self.cancel_event = threading.Event()

    def cancel(self) -> None:
        self.cancel_event.set()

    def _cancelled(self) -> bool:
        return self.cancel_event.is_set()

    def run(self) -> None:
        from zoom2txt.rag_engine import sync_existing_materials, sync_existing_transcripts
        from zoom2txt.security import redact

        try:
            t_stats = sync_existing_transcripts(
                self._settings,
                progress_callback=lambda i, t, name: self.progress.emit(i, max(1, t), name),
                cancelled=self._cancelled,
            )
            if self._cancelled():
                return
            m_stats = sync_existing_materials(
                self._settings,
                progress_callback=lambda i, t, name: self.progress.emit(i, max(1, t), name),
                cancelled=self._cancelled,
            )
            if self._cancelled():
                return
            self.done.emit(
                {
                    "transcripts_indexed": t_stats["indexed"],
                    "materials_indexed": m_stats["indexed"],
                    "total_scanned": t_stats["total"] + m_stats["total"],
                }
            )
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(redact(exc))


class RagIngestFilesWorker(QThread):
    """Importa e indexa archivos adicionales (.pdf, .pptx, .docx, .txt, .md) para un curso."""

    progress = Signal(int, int, str)
    done = Signal(int, int)  # (ok_count, failed_count)
    failed = Signal(str)

    def __init__(
        self,
        settings: Settings,
        files: list[Path],
        course_id: str,
        course_name: str,
        parent=None,
    ):
        super().__init__(parent)
        self._settings = settings
        self._files = files
        self._course_id = course_id
        self._course_name = course_name
        self.cancel_event = threading.Event()

    def cancel(self) -> None:
        self.cancel_event.set()

    def run(self) -> None:
        from zoom2txt.rag_engine import ingest_file
        from zoom2txt.security import redact
        from zoom2txt.storage import StateStore

        ok = failed = 0
        try:
            store = StateStore(self._settings)
            total = len(self._files)
            for idx, fpath in enumerate(self._files, start=1):
                if self.cancel_event.is_set() or self.isInterruptionRequested():
                    break
                self.progress.emit(idx, total, fpath.name)
                try:
                    sid = ingest_file(
                        self._settings,
                        fpath,
                        course_id=self._course_id,
                        course_name=self._course_name,
                        store=store,
                    )
                    if sid is not None:
                        ok += 1
                    else:
                        failed += 1
                except Exception:  # noqa: BLE001
                    failed += 1
            self.done.emit(ok, failed)
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(redact(exc))


class RagQueryWorker(QThread):
    """Consulta al asistente en segundo plano, con respuesta en streaming."""

    chunk_received = Signal(str)
    reset = Signal()  # el modelo cambió a mitad de respuesta: descartar lo parcial
    done = Signal(object)  # RAGResponse
    rate_limited = Signal(int, str)  # (retry_after_seconds, message)
    failed = Signal(str)
    cancelled = Signal()

    def __init__(
        self,
        engine,
        question: str,
        course_id: str | None = None,
        all_courses: bool = False,
        active_source_ids: list[int] | None = None,
        preferred_model: str | None = None,
        stream: bool = False,
        parent=None,
        *,
        history: list[dict] | None = None,
        grounding: str = "strict",
        context_mode: str = "auto",
        task: str = "chat",
        instruction: str = "",
    ):
        super().__init__(parent)
        self._engine = engine
        self._question = question
        self._course_id = course_id
        self._all_courses = all_courses
        self._active_source_ids = active_source_ids
        self._preferred_model = preferred_model
        self._stream = stream
        self._history = history
        self._grounding = grounding
        self._context_mode = context_mode
        self._task = task
        self._instruction = instruction
        self.cancel_event = threading.Event()

    def cancel(self) -> None:
        self.cancel_event.set()

    def run(self) -> None:
        from zoom2txt.rag_engine import RateLimitExceededError
        from zoom2txt.security import redact

        try:
            resp = self._engine.ask(
                question=self._question,
                course_id=self._course_id,
                all_courses=self._all_courses,
                active_source_ids=self._active_source_ids,
                preferred_model=self._preferred_model,
                on_chunk=self.chunk_received.emit if self._stream else None,
                on_reset=self.reset.emit if self._stream else None,
                history=self._history,
                grounding=self._grounding,
                context_mode=self._context_mode,
                cancel=self.cancel_event,
                task=self._task,
                instruction=self._instruction,
            )
            if self.cancel_event.is_set() or self.isInterruptionRequested():
                self.cancelled.emit()
            else:
                self.done.emit(resp)
        except InterruptedError:
            self.cancelled.emit()
        except RateLimitExceededError as exc:
            self.rate_limited.emit(exc.retry_after, redact(str(exc)))
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(redact(str(exc)))


class StudyWorker(QThread):
    """Genera tarjetas o un simulacro con las fuentes marcadas."""

    done = Signal(object)  # study.StudyResult
    rate_limited = Signal(int, str)
    failed = Signal(str)
    cancelled = Signal()

    def __init__(self, engine, tool_key: str, parent=None, **scope):
        super().__init__(parent)
        self._engine = engine
        self._tool_key = tool_key
        self._scope = scope
        self.cancel_event = threading.Event()

    def cancel(self) -> None:
        self.cancel_event.set()

    def run(self) -> None:
        from zoom2txt.rag_engine import RateLimitExceededError
        from zoom2txt.security import redact

        try:
            result = self._engine.generate_study(
                self._tool_key, cancel=self.cancel_event, **self._scope
            )
            if self.cancel_event.is_set() or self.isInterruptionRequested():
                self.cancelled.emit()
            else:
                self.done.emit(result)
        except InterruptedError:
            self.cancelled.emit()
        except RateLimitExceededError as exc:
            self.rate_limited.emit(exc.retry_after, redact(str(exc)))
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(redact(str(exc)))


class ModelRefreshWorker(QThread):
    """Pregunta a Google qué modelos admite la clave del usuario."""

    done = Signal(object)  # list[str]
    failed = Signal(str)

    def __init__(self, engine, parent=None):
        super().__init__(parent)
        self._engine = engine

    def cancel(self) -> None:
        """Nada que cortar: la consulta tiene su propio plazo y es breve."""

    def run(self) -> None:
        from zoom2txt.security import redact

        try:
            self.done.emit(self._engine.gateway.refresh_models())
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(redact(str(exc)))


class GeminiConnectionTestWorker(QThread):
    """Prueba la conexión con la API de Gemini en segundo plano."""

    finished_test = Signal(bool, str)

    def __init__(self, api_key: str, model: str | None = None, parent=None):
        super().__init__(parent)
        self._api_key = api_key
        self._model = model
        self._cancel = threading.Event()

    def cancel(self) -> None:
        self._cancel.set()

    def run(self) -> None:
        from zoom2txt import background
        from zoom2txt.config import test_gemini_connection

        try:
            result = background.call(
                lambda: test_gemini_connection(self._api_key, self._model), cancel=self._cancel
            )
        except InterruptedError:
            return  # cerraron la ventana: nadie espera la respuesta
        self.finished_test.emit(*result)
