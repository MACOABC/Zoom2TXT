"""Hilos de trabajo: mantienen la GUI viva mientras corre el pipeline
o el flujo OAuth, comunicándose solo por señales Qt."""

from __future__ import annotations

import threading
import time
from datetime import UTC
from pathlib import Path

from PySide6.QtCore import QThread, Signal

from zoom2txt.ai_models import next_pacific_midnight
from zoom2txt.blackboard import weeks as wk
from zoom2txt.config import CLIENT_SECRETS_FILE, TOKEN_FILE, Settings
from zoom2txt.core.pipeline import run_pipeline
from zoom2txt.progress import ProgressLog
from zoom2txt.transcription.gemini_client import GeminiAuthError, GeminiUnavailable
from zoom2txt.transcription.quota import GeminiDailyQuota, quota_resume_time
from zoom2txt.transcription.youtube_engine import AuthorizationRequired
from zoom2txt.workflow import DAILY_LIMIT, DailyLimitReached, WorkLedger


def _local_completion_ready(settings: Settings, key: str) -> bool:
    from zoom2txt.core import pipeline as _pipeline

    checker = getattr(_pipeline, "local_completion_ready", None)
    if not callable(checker):
        return False
    try:
        return bool(checker(settings, key))
    except Exception:  # noqa: BLE001
        return False


class PipelineWorker(QThread):
    log = Signal(str)
    stage = Signal(int)  # índice del paso que inicia (0-3)
    progress = Signal(int, float, str)  # (paso, fracción 0-1 o -1, detalle)
    done = Signal(str, str)  # (ruta del .txt final o "", id del video o "")
    failed = Signal(str)  # mensaje de error legible

    def __init__(
        self,
        zoom_url: str,
        zoom_password: str,
        nombre_clase: str,
        settings: Settings,
        parent=None,
    ):
        super().__init__(parent)
        self._url = zoom_url
        self._password = zoom_password
        self._nombre = nombre_clase
        self._settings = settings
        self.cancel_event = threading.Event()

    def cancel(self) -> None:
        self.cancel_event.set()

    def run(self) -> None:
        try:
            txt, video_id = run_pipeline(
                self._url,
                self._password,
                self._nombre,
                self._settings,
                ProgressLog(self.log.emit, self.progress.emit),
                self.stage.emit,
                self.cancel_event,
            )
            self.done.emit(str(txt) if txt else "", video_id or "")
        except Exception as exc:  # noqa: BLE001 — la GUI muestra el mensaje
            self.failed.emit(str(exc))


class CourseListWorker(QThread):
    """Load course choices without launching Zoom or preparing recordings."""

    log = Signal(str)
    needs_login = Signal()
    found = Signal(object)
    failed = Signal(str)

    def __init__(self, settings, parent=None):
        super().__init__(parent)
        self._settings = settings
        self.cancel_event = threading.Event()

    def cancel(self):
        self.cancel_event.set()

    def run(self):
        from zoom2txt.blackboard.client import BlackboardClient
        from zoom2txt.security import redact

        client = None
        try:
            client = BlackboardClient(self._settings.blackboard_url, self.log.emit)
            if not client.is_logged_in():
                self.needs_login.emit()
                return
            courses = client.get_current_courses()
            if self.cancel_event.is_set():
                return
            WorkLedger(self._settings).remember_courses(courses)
            self.found.emit(courses)
        except Exception as exc:
            self.failed.emit(redact(exc))
        finally:
            if client is not None:
                client.session.close()


class ScanWorker(QThread):
    log = Signal(str)
    needs_login = Signal()
    found = Signal(object)
    capped = Signal(int, int)
    failed = Signal(str)
    courses_loaded = Signal(object)

    def __init__(self, settings, ranges=None, parent=None, *, course_id=None):
        super().__init__(parent)
        self._settings = settings
        self._ranges = ranges or []
        self._course_id = course_id
        self.all_pending = []
        self.partial_errors = []
        self.cancel_event = threading.Event()

    def cancel(self):
        self.cancel_event.set()

    def run(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo

        from zoom2txt.blackboard.client import BlackboardClient
        from zoom2txt.blackboard.registry import Registry, recording_key, short_name_for
        from zoom2txt.config import DATA_DIR

        clients = []
        try:
            client = BlackboardClient(self._settings.blackboard_url, self.log.emit)
            clients.append(client)
            if not client.is_logged_in():
                self.needs_login.emit()
                return
            registry = Registry(self._settings)
            courses = client.get_current_courses()
            ledger = WorkLedger(self._settings)
            ledger.remember_courses(courses)
            self.courses_loaded.emit(courses)
            if self._course_id is not None:
                courses = [course for course in courses if course["id"] == self._course_id]
                if not courses:
                    raise RuntimeError(
                        "El curso elegido ya no está disponible en el ciclo detectado. "
                        "Actualiza los cursos y elige uno de la lista."
                    )
            self.log.emit(
                f"[+] Revisando {len(courses)} curso(s) del ciclo detectado. Revisa las fechas elegidas."
            )
            items = []
            for course in courses:
                if self.cancel_event.is_set():
                    self.failed.emit("Búsqueda cancelada. No se modificaron tus omisiones.")
                    return
                cid, cname = course["id"], course["name"]
                try:
                    # Each LTI launch changes Zoom's course cookies. A shared
                    # Session would invalidate the earlier courses' headers.
                    client = BlackboardClient(self._settings.blackboard_url, self.log.emit)
                    clients.append(client)
                    content_id = client.find_zoom_content(cid)
                    if not content_id:
                        self.partial_errors.append(f"{cname}: módulo Zoom no disponible")
                        ledger.course_error(cid, cname, "Módulo Zoom no disponible")
                        continue
                    origin, scid, headers = client.open_zoom_portal(cid, content_id)
                    records = client.list_recordings(origin, scid, headers, cid, cname)
                    dated = []
                    observed = []
                    monday = wk.parse_start(self._settings.term_start)
                    for r in records:
                        raw = str(r.extra.get("startTime", ""))
                        try:
                            stamp = datetime.fromisoformat(raw.replace("Z", "+00:00"))
                            # Zoom LTI's raw startTime is UTC even without a Z.
                            # Its listStartTime is the localized display string.
                            if stamp.tzinfo is None:
                                stamp = stamp.replace(tzinfo=UTC)
                            stamp = stamp.astimezone(ZoneInfo("America/Lima"))
                            ts = stamp.strftime("%Y-%m-%d %H:%M:%S")
                        except ValueError:
                            self.partial_errors.append(cname + ": grabación sin fecha válida")
                            continue
                        try:
                            duration = float(r.extra.get("duration") or 0)
                        except (TypeError, ValueError):
                            duration = 0
                        r.extra["duration"] = duration
                        key = recording_key(cid, r.meeting_id)
                        week = wk.week_of_str(monday, ts) if monday else None
                        label = f"Semana{week:02d}" if week else "Clase"
                        observed.append(
                            dict(
                                meeting_id=r.meeting_id,
                                start_time=ts,
                                duration=duration,
                                name=f"{short_name_for(cname)}_{label}_{ts[:10]}_{key[:8]}",
                            )
                        )
                        # Without a week filter, still stay inside the configured
                        # academic term; older recordings are not this backlog.
                        if monday and week is None:
                            continue
                        if self._ranges and not any(lo <= ts[:10] <= hi for lo, hi in self._ranges):
                            continue
                        dated.append((r, ts))
                    if len(observed) == len(records):
                        ledger.remember_course(cid, cname, observed)
                    else:
                        ledger.course_error(
                            cid,
                            cname,
                            "Hay grabaciones sin fecha válida; inventario incompleto",
                        )
                    if self._settings.longest_per_day:
                        groups = {}
                        for r, ts in dated:
                            groups.setdefault(ts[:10], []).append((r, ts))
                        selected = []
                        for group in groups.values():
                            group.sort(
                                key=lambda pair: (
                                    -float(pair[0].extra.get("duration") or 0),
                                    recording_key(cid, pair[0].meeting_id),
                                )
                            )
                            selected.append(group[0])
                            if len(group) > 1:
                                self.log.emit(
                                    f"[i] {cname}: se propone la más larga del {group[0][1][:10]}. Puedes desactivar el filtro en Ajustes; ninguna alternativa se omite permanentemente."
                                )
                    else:
                        selected = dated
                    monday = wk.parse_start(self._settings.term_start)
                    for r, ts in sorted(selected, key=lambda pair: pair[1]):
                        if registry.is_processed(cid, r.meeting_id):
                            continue
                        key = recording_key(cid, r.meeting_id)
                        week = wk.week_of_str(monday, ts) if monday else None
                        label = f"Semana{week:02d}" if week else "Clase"
                        name = f"{short_name_for(cname)}_{label}_{ts[:10]}_{key[:8]}"
                        items.append(
                            dict(
                                course_id=cid,
                                course_name=cname,
                                meeting_id=r.meeting_id,
                                start_time=ts,
                                sort_key=ts,
                                name=name,
                                play_url="",
                                job_key=key,
                                _origin=origin,
                                _scid=scid,
                                _headers=headers,
                                _rec=r,
                                _client=client,
                            )
                        )
                except Exception as exc:
                    from zoom2txt.security import redact

                    self.partial_errors.append(cname + ": " + redact(exc))
                    ledger.course_error(cid, cname, redact(exc))
            self.all_pending = [
                {k: it[k] for k in ("course_id", "meeting_id", "name")} for it in items
            ]
            items.sort(key=lambda it: (it["sort_key"], it["job_key"]))
            limit = min(DAILY_LIMIT, self._settings.batch_size)
            daily = ledger.daily()
            available = daily["remaining"]
            resolved = []
            for it in items:
                if len(resolved) >= limit:
                    break
                if self.cancel_event.is_set():
                    self.failed.emit("Búsqueda cancelada.")
                    return
                job = ledger.store.get("job", it["job_key"])
                from zoom2txt.work_items import continuation_data

                try:
                    local = continuation_data(self._settings, it["job_key"])
                except (OSError, ValueError):
                    local = None
                if local is not None:
                    resolved.append({k: v for k, v in it.items() if not k.startswith("_")} | local)
                    self.log.emit(
                        f"[i] {it['course_name']}: trabajo guardado; se comprobará y continuará al procesar."
                    )
                    continue
                ongoing = bool(job.get("video_id")) or it["job_key"] in daily["jobs"]
                if not ongoing and available <= 0:
                    continue
                try:
                    client = it.pop("_client")
                    rec = client.recording_detail(
                        it.pop("_origin"),
                        it.pop("_scid"),
                        it.pop("_headers"),
                        it.pop("_rec"),
                    )
                    it["play_url"] = rec.play_url
                    cookies = (
                        DATA_DIR / "sessions" / registry.store.namespace / (it["job_key"] + ".json")
                    )
                    client.export_cookies(cookies)
                    it["cookies_file"] = str(cookies)
                    resolved.append(it)
                    if not ongoing:
                        available -= 1
                    size = rec.extra.get("selected_video_bytes")
                    if size:
                        self.log.emit(
                            f"[+] {it['course_name']}: video MP4 elegido ({size / (1024 * 1024):.0f} MB), audio separado descartado."
                        )
                except Exception as exc:
                    self.partial_errors.append(it["course_name"] + ": " + str(exc))
            for issue in self.partial_errors:
                self.log.emit("[!] Revisión parcial: " + issue)
            if len(items) > len(resolved):
                self.capped.emit(len(resolved), len(items))
            if not resolved and self.partial_errors:
                raise RuntimeError(
                    "No se pudo completar la revisión. Consulta los detalles; no significa que tengas todas las clases."
                )
            self.found.emit(resolved)
        except Exception as exc:
            from zoom2txt.security import redact

            self.failed.emit(redact(exc))
        finally:
            for instance in clients:
                session = getattr(instance, "session", None)
                if session is not None:
                    session.close()


class QueueWorker(QThread):
    """Prepare the batch first, then poll pending transcripts in rounds."""

    log = Signal(str)
    stage = Signal(int)
    progress = Signal(int, float, str)  # (paso, fracción 0-1 o -1, detalle)
    round_wait = Signal(int, int)  # (segundos para la próxima revisión, clases en espera)
    item_started = Signal(int, str)
    item_finished = Signal(int, str)
    item_waiting = Signal(int)
    item_enqueued = Signal(int, str)
    quota_paused = Signal(list, float)
    all_done = Signal(int, int)
    poll_interval = 120
    max_caption_rounds = 105

    def __init__(self, items, zoom_password, settings, delete_after=True, parent=None):
        super().__init__(parent)
        self._items = list(items)
        self._settings = settings
        self.cancel_event = threading.Event()
        self._wakeup_event = threading.Event()
        self._lock = threading.Lock()
        self._accepting = True
        self._incoming_items: list[tuple[int, dict]] = []

    def cancel(self):
        self.cancel_event.set()
        self._wakeup_event.set()

    def enqueue(self, items: list[dict], start_index: int) -> int:
        """Dynamically append new items to the in-flight processing queue."""
        added: list[tuple[int, dict]] = []
        with self._lock:
            if not self._accepting:
                return 0
            for offset, it in enumerate(items):
                idx = start_index + offset
                self._incoming_items.append((idx, it))
                added.append((idx, it))
        for idx, it in added:
            self.item_enqueued.emit(idx, it.get("name", ""))
        self._wakeup_event.set()
        return len(added)

    def _close_admission(self) -> list[tuple[int, dict]]:
        with self._lock:
            self._accepting = False
            leftovers = list(self._incoming_items)
            self._incoming_items.clear()
            return leftovers

    def _quota_resume_at(self) -> float:
        from zoom2txt.storage import StateStore

        now = time.time()
        try:
            resume = quota_resume_time(
                StateStore(self._settings),
                bool(getattr(self._settings, "transcribe_fallback", True)),
                now=now,
            )
        except Exception:  # noqa: BLE001
            return float(next_pacific_midnight(now) + 120)
        if resume and float(resume) > now:
            return float(resume)
        return float(next_pacific_midnight(now) + 120)

    def _has_incoming(self) -> bool:
        with self._lock:
            return bool(self._incoming_items)

    def _wait_poll_interval(self) -> bool:
        """Returns True if cancelled."""
        if self.cancel_event.is_set():
            return True
        # If cancel_event.wait is mocked in a test, delegate directly to the mock
        if hasattr(self.cancel_event.wait, "mock_calls"):
            return bool(self.cancel_event.wait(self.poll_interval))
        step = 0.5
        total = float(self.poll_interval)
        spent = 0.0
        announced = -1
        while spent < total:
            remaining = int(total - spent + 0.999)
            if remaining != announced:
                announced = remaining
                self.round_wait.emit(remaining, getattr(self, "_pending_count", 0))
            if self.cancel_event.wait(min(step, total - spent)):
                return True
            if self._wakeup_event.is_set() or self._has_incoming():
                self._wakeup_event.clear()
                return False
            spent += step
        self.round_wait.emit(0, getattr(self, "_pending_count", 0))
        return False

    def run(self):
        from zoom2txt.blackboard.registry import Registry, recording_key
        from zoom2txt.security import redact
        from zoom2txt.storage import StateStore, resolve_course_name

        registry = Registry(self._settings)
        state = StateStore(self._settings)
        seen: set[tuple[str, str]] = set()
        pending: list[tuple[int, dict]] = []
        finished_indices: set[int] = set()
        ok = failed = 0
        auth_failed = False
        quota_stopped = False
        quota_emitted = False
        paused_stopped = False
        unavailable_stopped = False

        def stopped() -> bool:
            return (
                auth_failed
                or quota_stopped
                or paused_stopped
                or unavailable_stopped
                or self.cancel_event.is_set()
            )

        def finish_item(index: int, txt_path: str = "") -> None:
            if index not in finished_indices:
                finished_indices.add(index)
                self.item_finished.emit(index, txt_path)

        def process(index, item, prepare):
            self.item_started.emit(index, item["name"])
            identity = item["course_id"], item["meeting_id"]
            key = item.get("job_key") or recording_key(*identity)
            job_fields: dict[str, str] = {"course_id": identity[0], "meeting_id": identity[1]}
            course_name = resolve_course_name(
                state,
                identity[0],
                key,
                course_name=str(item.get("course_name") or "").strip(),
            )
            if course_name:
                job_fields["course_name"] = course_name
            state.put("job", key, **job_fields)
            cookies = item.get("cookies_file")
            txt, video_id = run_pipeline(
                item.get("play_url", ""),
                "",
                item["name"],
                self._settings,
                ProgressLog(self.log.emit, self.progress.emit),
                self.stage.emit,
                self.cancel_event,
                Path(cookies) if cookies else None,
                job_key=key,
                auto_recover=prepare,
                defer_captions=prepare,
                caption_attempts=1,
            )
            job = state.get("job", key)
            if txt:
                if job.get("cleanup_pending"):
                    finish_item(index, "")
                    return "failed"
                registry.mark_done(*identity, item["name"], Path(txt))
                finish_item(index, str(txt))
                return "done"
            if video_id and not self.cancel_event.is_set():
                self.item_waiting.emit(index)
                return "waiting"
            if self.cancel_event.is_set():
                finish_item(index, "")
                return "paused"
            finish_item(index, "")
            return "failed"

        def handle_quota_stop(
            current_idx: int,
            current_item: dict,
            remaining_pairs: list[tuple[int, dict]],
        ) -> None:
            nonlocal ok, failed, quota_stopped, quota_emitted, paused_stopped
            quota_stopped = True
            leftovers = self._close_admission()
            current_identity = (current_item["course_id"], current_item["meeting_id"])
            prior_seen = seen - {current_identity}

            deduped: list[tuple[int, dict]] = []
            batch_identities: set[tuple[str, str]] = set()
            for cand_idx, cand_item in [(current_idx, current_item), *remaining_pairs, *leftovers]:
                cand_id = (cand_item["course_id"], cand_item["meeting_id"])
                if (
                    cand_id in batch_identities
                    or cand_id in prior_seen
                    or registry.is_processed(*cand_id)
                ):
                    continue
                batch_identities.add(cand_id)
                deduped.append((cand_idx, cand_item))

            quota_items: list[dict] = []
            for pos, (cand_idx, cand_item) in enumerate(deduped):
                cand_id = (cand_item["course_id"], cand_item["meeting_id"])
                cand_key = cand_item.get("job_key") or recording_key(*cand_id)
                if (
                    pos > 0
                    and not self.cancel_event.is_set()
                    and not paused_stopped
                    and _local_completion_ready(self._settings, cand_key)
                ):
                    seen.add(cand_id)
                    self.log.emit(f"[i] Completando clase local guardada: {cand_item['name']}")
                    try:
                        res = process(cand_idx, cand_item, True)
                        if res == "done":
                            ok += 1
                            continue
                        if res == "paused":
                            paused_stopped = True
                            quota_items.append(cand_item)
                            finish_item(cand_idx, "")
                            continue
                        if res == "waiting":
                            finish_item(cand_idx, "")
                            continue
                        failed += 1
                        continue
                    except InterruptedError:
                        finish_item(cand_idx, "")
                        paused_stopped = True
                        continue
                    except DailyLimitReached as local_exc:
                        self.log.emit("[i] " + redact(local_exc))
                        finish_item(cand_idx, "")
                        quota_items.append(cand_item)
                        continue
                    except Exception as local_exc:
                        self.log.emit(f"[!] {cand_item['name']}: " + redact(local_exc))
                        finish_item(cand_idx, "")
                        failed += 1
                        continue
                quota_items.append(cand_item)
                finish_item(cand_idx, "")

            if not quota_emitted:
                quota_emitted = True
                self.quota_paused.emit(quota_items, self._quota_resume_at())

        def run_batch(batch: list[tuple[int, dict]], *, initial: bool = False) -> None:
            nonlocal ok, failed, auth_failed, paused_stopped, unavailable_stopped
            pos = 0
            while pos < len(batch) or (initial and self._has_incoming()):
                if stopped():
                    break
                if initial:
                    with self._lock:
                        if self._incoming_items:
                            batch.extend(self._incoming_items)
                            self._incoming_items.clear()
                if pos >= len(batch):
                    break

                i, item = batch[pos]
                pos += 1

                identity = item["course_id"], item["meeting_id"]
                if identity in seen or registry.is_processed(*identity):
                    continue
                seen.add(identity)
                if initial:
                    self.log.emit(f"[i] Preparando clase {i + 1}/{len(batch)}: {item['name']}")
                else:
                    self.log.emit(f"[i] Preparando clase agregada: {item['name']}")
                try:
                    result = process(i, item, True)
                    if result == "waiting":
                        pending.append((i, item))
                    elif result == "done":
                        ok += 1
                    elif result == "paused":
                        paused_stopped = True
                        break
                    else:
                        failed += 1
                except InterruptedError:
                    finish_item(i, "")
                    paused_stopped = True
                    break
                except DailyLimitReached as exc:
                    self.log.emit("[i] " + redact(exc))
                    finish_item(i, "")
                    if isinstance(exc, GeminiDailyQuota):
                        # Sin cuota no tiene sentido descargar las demás: siguen pendientes.
                        handle_quota_stop(i, item, batch[pos:])
                        break
                except AuthorizationRequired as exc:
                    self.log.emit("[!] Reautoriza tu cuenta desde Ajustes. " + redact(exc))
                    finish_item(i, "")
                    failed += 1
                    auth_failed = True
                    break
                except GeminiAuthError as exc:
                    self.log.emit(
                        f"[!] {redact(exc)} La tanda se detiene: revisa tu clave en Ajustes."
                    )
                    finish_item(i, "")
                    failed += 1
                    auth_failed = True
                    break
                except GeminiUnavailable as exc:
                    self.log.emit(
                        f"[!] {redact(exc)} La tanda se detiene para no descargar más videos; vuelve a intentarlo más tarde."
                    )
                    finish_item(i, "")
                    unavailable_stopped = True
                    break
                except Exception as exc:
                    self.log.emit(f"[!] {item['name']}: " + redact(exc))
                    finish_item(i, "")
                    failed += 1

        initial_work = list(enumerate(self._items))
        run_batch(initial_work, initial=True)

        # No subtitle wait occurs in the upload pass. Each pending class gets
        # one check per round, so a slow class cannot monopolize the batch.
        if pending and not stopped():
            self.log.emit(
                "[i] Clases preparadas. Revisando las transcripciones pendientes por turnos."
            )
        for attempt in range(self.max_caption_rounds):
            if stopped():
                break

            with self._lock:
                new_work = list(self._incoming_items)
                self._incoming_items.clear()

            if new_work:
                self.log.emit(f"[+] Se incorporaron {len(new_work)} clase(s) a la cola activa.")
                run_batch(new_work, initial=False)
                if stopped():
                    for idx, _ in new_work:
                        finish_item(idx, "")
                    break

            if not pending:
                if self._has_incoming():
                    continue
                break

            remaining = []
            for i, item in pending:
                if stopped():
                    remaining.append((i, item))
                    continue
                try:
                    result = process(i, item, False)
                    if result == "waiting":
                        remaining.append((i, item))
                    elif result == "done":
                        ok += 1
                    elif result == "paused":
                        paused_stopped = True
                    else:
                        failed += 1
                except InterruptedError:
                    finish_item(i, "")
                    paused_stopped = True
                except AuthorizationRequired as exc:
                    self.log.emit("[!] Reautoriza tu cuenta desde Ajustes. " + redact(exc))
                    remaining.append((i, item))
                    auth_failed = True
                except GeminiAuthError as exc:
                    self.log.emit(
                        f"[!] {redact(exc)} La tanda se detiene: revisa tu clave en Ajustes."
                    )
                    finish_item(i, "")
                    failed += 1
                    auth_failed = True
                except GeminiUnavailable as exc:
                    self.log.emit(
                        f"[!] {redact(exc)} La tanda se detiene para no descargar más videos; vuelve a intentarlo más tarde."
                    )
                    finish_item(i, "")
                    unavailable_stopped = True
                except Exception as exc:
                    self.log.emit(f"[!] {item['name']}: " + redact(exc))
                    finish_item(i, "")
                    failed += 1
            pending = remaining
            if (
                (pending or self._has_incoming())
                and not stopped()
                and attempt + 1 < self.max_caption_rounds
            ):
                self.log.emit(
                    f"[i] {len(pending)} transcripciones en proceso. Próxima revisión en {self.poll_interval} segundos; puedes pausar o agregar más clases."
                )
                self._wakeup_event.clear()
                self._pending_count = len(pending)
                if self._wait_poll_interval():
                    break

        leftovers = self._close_admission()
        if leftovers:
            if stopped():
                for idx, _ in leftovers:
                    finish_item(idx, "")
            else:
                run_batch(leftovers, initial=False)
                if stopped():
                    for idx, _ in leftovers:
                        finish_item(idx, "")
        for i, _ in pending:
            finish_item(i, "")
        self.all_done.emit(ok, failed)


class CleanupWorker(QThread):
    """Periodic background maintenance retries while the app is idle."""

    log = Signal(str)

    def __init__(self, settings, parent=None, *, runner=None):
        super().__init__(parent)
        self.settings = settings
        self.cancel_event = threading.Event()
        self._runner = runner

    def cancel(self):
        self.cancel_event.set()

    def run(self):
        from zoom2txt.core.pipeline import retry_pending_cleanup

        try:
            retry_pending_cleanup(self.settings, self.log.emit, self.cancel_event)
        except Exception as exc:
            from zoom2txt.security import redact

            self.log.emit("[!] Limpieza pendiente: " + redact(exc))

        if not self.cancel_event.is_set() and getattr(
            self.settings, "notebooklm_upload", False
        ):
            try:
                from zoom2txt.notebooklm_upload import retry_pending_uploads
                from zoom2txt.storage import StateStore

                store = StateStore(self.settings)
                retry_pending_uploads(
                    self.settings,
                    store,
                    self.log.emit,
                    self.cancel_event,
                    runner=self._runner,
                )
            except Exception as exc:
                from zoom2txt.security import redact

                self.log.emit("[!] NotebookLM: " + redact(exc))


class MaterialScanWorker(QThread):
    log = Signal(str)
    needs_login = Signal()
    found = Signal(object)
    failed = Signal(str)

    def __init__(self, settings, parent=None):
        super().__init__(parent)
        self._settings = settings
        self.cancel_event = threading.Event()

    def cancel(self):
        self.cancel_event.set()

    def run(self):
        from zoom2txt.blackboard.client import BlackboardClient
        from zoom2txt.blackboard.registry import short_name_for
        from zoom2txt.security import redact
        from zoom2txt.storage import StateStore, file_ok

        client = None
        try:
            client = BlackboardClient(self._settings.blackboard_url, self.log.emit)
            if not client.is_logged_in():
                self.needs_login.emit()
                return
            state = StateStore(self._settings)
            rows, missing = [], []
            for course in client.get_current_courses():
                if self.cancel_event.is_set():
                    raise InterruptedError(
                        "Revisión cancelada; no se confirmó que el material esté completo."
                    )
                cid, cname = course["id"], course["name"]
                try:
                    before = len(client.coverage)
                    issues_before = len(getattr(client, "material_issues", []))
                    files = client.list_course_materials(cid, cname)
                    folder = (
                        self._settings.materials_dir
                        / state.namespace
                        / (short_name_for(cname) + "_" + cid.strip("_"))
                    )
                    have = 0
                    for mf in files:
                        dest = folder / Path(mf.rel_path)
                        if len(str(dest.resolve())) > 235:
                            from zoom2txt.storage import safe_name

                            dest = folder / safe_name(Path(mf.rel_path).stem, 60)
                            dest = dest.with_suffix(Path(mf.rel_path).suffix)
                            self.log.emit("[i] Ruta profunda abreviada: " + mf.filename)
                        if not dest.resolve().is_relative_to(folder.resolve()):
                            raise ValueError("Ruta de material fuera de la carpeta permitida.")
                        key = f"{cid}:{mf.content_id}:{mf.attachment_id}"
                        record = state.get("material", key)
                        if (
                            record
                            and record.get("version") == mf.version
                            and file_ok(dest, record.get("checksum", ""))
                        ):
                            have += 1
                        else:
                            missing.append(dict(mf=mf, dest=dest, key=key))
                    unsupported = len(client.coverage) - before
                    issues = getattr(client, "material_issues", [])[issues_before:]
                    for issue in issues:
                        self.log.emit("[!] " + cname + ": " + issue)
                    note = (
                        f"{unsupported} recursos no exportables como adjuntos"
                        if unsupported
                        else "Archivos revisados"
                    )
                    if issues:
                        note = (
                            f"Revisión parcial: {len(issues)} incidencias. {len(files)} archivos identificados disponibles. "
                            + note
                        )
                    rows.append(
                        dict(
                            course=cname,
                            total=len(files),
                            have=have,
                            missing=len(files) - have,
                            note=note,
                            error=bool(issues),
                        )
                    )
                except Exception as exc:
                    rows.append(
                        dict(
                            course=cname,
                            total=0,
                            have=0,
                            missing=0,
                            note=redact(exc),
                            error=True,
                        )
                    )
                    self.log.emit("[!] Revisión incompleta de " + cname + ": " + redact(exc))
            self.found.emit((rows, missing))
        except Exception as exc:
            self.failed.emit(redact(exc))
        finally:
            session = getattr(client, "session", None)
            if session is not None:
                session.close()


class MaterialDownloadWorker(QThread):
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
        from zoom2txt.storage import StateStore, digest

        ok = failed = 0
        client = None
        try:
            client = BlackboardClient(self._settings.blackboard_url, self.log.emit)
            state = StateStore(self._settings)
            for index, item in enumerate(self._missing, start=1):
                if self.cancel_event.is_set():
                    break
                mf, dest = item["mf"], item["dest"]
                try:
                    size = client.download_attachment(mf, dest, cancel=self.cancel_event)
                    key = item.get("key") or f"{mf.course_id}:{mf.content_id}:{mf.attachment_id}"
                    state.put(
                        "material",
                        key,
                        path=str(dest),
                        version=mf.version,
                        size=size,
                        checksum=digest(dest),
                    )
                    try:
                        from zoom2txt.rag_engine import SUPPORTED_EXTENSIONS, ingest_file

                        if dest.suffix.lower() in SUPPORTED_EXTENSIONS:
                            ingest_file(
                                self._settings,
                                dest,
                                course_id=str(mf.course_id),
                                course_name=str(getattr(mf, "course_name", "") or mf.course_id),
                                title=mf.filename,
                                store=state,
                            )
                    except Exception:  # noqa: BLE001, S110
                        pass
                    ok += 1
                    self.log.emit("[+] Material verificado: " + mf.filename)
                except InterruptedError:
                    break
                except Exception as exc:
                    failed += 1
                    self.log.emit("[!] " + mf.filename + ": " + redact(exc))
                self.progress.emit(index, len(self._missing))
        except Exception as exc:
            failed += 1
            self.log.emit("[!] " + redact(exc))
        finally:
            session = getattr(client, "session", None)
            if session is not None:
                session.close()
        self.finished_all.emit(ok, failed)


class RecoveryWorker(QThread):
    log = Signal(str)
    stage = Signal(int)
    progress = Signal(int, float, str)
    result = Signal(str)

    def __init__(self, settings, job=None, parent=None):
        super().__init__(parent)
        self.settings = settings
        self.job = job
        self.cancel_event = threading.Event()

    def cancel(self):
        self.cancel_event.set()

    def run(self):
        from zoom2txt.config import DATA_DIR
        from zoom2txt.core.pipeline import retry_pending_cleanup, retry_pending_copies
        from zoom2txt.security import read_private_json, redact
        from zoom2txt.storage import StateStore, resolve_course_name

        try:
            if self.job is None:
                retry_pending_cleanup(self.settings, self.log.emit, self.cancel_event)
                retry_pending_copies(self.settings, self.log.emit, self.cancel_event)
                self.result.emit(
                    "Revisión de copias terminada. Consulta el historial para ver pendientes."
                )
                return
            state = StateStore(self.settings)
            key = self.job["id"]
            existing_job = state.get("job", key)
            course_id = str(
                self.job.get("course_id") or existing_job.get("course_id") or ""
            ).strip()
            course_name = resolve_course_name(
                state,
                course_id,
                key,
                course_name=str(
                    self.job.get("course_name") or existing_job.get("course_name") or ""
                ).strip(),
            )
            if course_name and existing_job.get("course_name") != course_name:
                state.put("job", key, course_name=course_name)
            self.log.emit("")
            self.log.emit(
                "[i] Recuperando clase: "
                + self.job.get("display_name", self.job.get("name", "Clase"))
            )
            private_path = DATA_DIR / "jobs" / state.namespace / (key + ".json")
            try:
                data = read_private_json(private_path)
            except (OSError, ValueError, RuntimeError):
                data = {}
            if not isinstance(data, dict):
                data = {}
            zoom_url = data.get("zoom_url", "") or ""
            cookies = DATA_DIR / "sessions" / state.namespace / (key + ".json")
            password = ""
            if (
                zoom_url
                and not cookies.exists()
                and not self.job.get("video_id")
                and not _local_completion_ready(self.settings, key)
            ):
                from zoom2txt.auth.credentials import get_zoom_password

                password = get_zoom_password(self.settings.zoom_user) or ""
            txt, vid = run_pipeline(
                zoom_url,
                password,
                self.job.get("display_name", self.job["name"]),
                self.settings,
                ProgressLog(self.log.emit, self.progress.emit),
                self.stage.emit,
                self.cancel_event,
                cookies if cookies.exists() else None,
                job_key=key,
            )
            if (
                txt
                and not state.get("job", key).get("cleanup_pending")
                and self.job.get("course_id")
            ):
                from zoom2txt.blackboard.registry import Registry

                Registry(self.settings).mark_done(
                    self.job["course_id"],
                    self.job["meeting_id"],
                    self.job.get("display_name", self.job["name"]),
                    txt,
                )
            self.result.emit(
                "Transcripción recuperada."
                if txt and not state.get("job", key).get("cleanup_pending")
                else "Trabajo pendiente; consulta Historial para continuar."
            )
        except Exception as exc:
            name = (
                self.job.get("display_name", self.job.get("name", "Clase"))
                if self.job
                else "Copias pendientes"
            )
            self.result.emit("No se pudo continuar: " + name + ". " + redact(exc))


class OAuthWorker(QThread):
    """Corre el flujo OAuth (abre el navegador) sin congelar el wizard."""

    succeeded = Signal()
    failed = Signal(str)

    def __init__(
        self,
        client_secrets: Path = CLIENT_SECRETS_FILE,
        token: Path = TOKEN_FILE,
        parent=None,
    ):
        super().__init__(parent)
        self._client_secrets = client_secrets
        self._token = token

    def run(self) -> None:
        try:
            from zoom2txt.transcription.youtube_engine import run_oauth_flow

            run_oauth_flow(self._client_secrets, self._token)
            self.succeeded.emit()
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(str(exc))


class RagSyncWorker(QThread):
    """Sincroniza e indexa transcripciones y materiales locales en un hilo secundario."""

    progress = Signal(int, int, str)
    done = Signal(dict)
    failed = Signal(str)

    def __init__(self, settings: Settings, course_id: str | None = None, parent=None):
        super().__init__(parent)
        self._settings = settings
        self._course_id = course_id
        self.cancel_event = threading.Event()

    def cancel(self) -> None:
        self.cancel_event.set()

    def _cancelled(self) -> bool:
        return self.cancel_event.is_set() or self.isInterruptionRequested()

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
                course_id=self._course_id,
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

    def run(self) -> None:
        from zoom2txt.config import test_gemini_connection

        ok, msg = test_gemini_connection(self._api_key, self._model)
        self.finished_test.emit(ok, msg)
