"""Local continuation candidates shared by discovery and the Clases screen."""

from pathlib import Path

from zoom2txt import config
from zoom2txt.security import read_private_json
from zoom2txt.storage import StateStore
from zoom2txt.workflow import WorkLedger


def __getattr__(name: str):
    if name == "DATA_DIR":
        return config.DATA_DIR
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _data_dir() -> Path:
    override = globals().get("DATA_DIR")
    return Path(override) if override is not None else config.DATA_DIR


def continuation_data(settings, key):
    from zoom2txt.core.pipeline import has_partial_transcription

    data_dir = _data_dir()
    state = StateStore(settings)
    job = state.get("job", key)
    local = any(job.get(field) and Path(job[field]).is_file() for field in ("video", "txt"))
    partial = has_partial_transcription(settings, key)
    private_path = data_dir / "jobs" / state.namespace / (key + ".json")
    private = {}
    try:
        if private_path.is_file():
            loaded = read_private_json(private_path)
            if isinstance(loaded, dict):
                private = loaded
    except (OSError, ValueError, RuntimeError):
        private = {}
    if not (local or partial or job.get("video_id") or private.get("upload_uri")):
        return None
    cookies = data_dir / "sessions" / state.namespace / (key + ".json")
    return dict(
        play_url=private.get("zoom_url", ""), cookies_file=str(cookies) if cookies.is_file() else ""
    )


def local_continuations(settings, ranges=(), *, course_id=None):
    ledger = WorkLedger(settings)
    result = []
    for record in ledger.pending():
        if course_id is not None and record["course_id"] != course_id:
            continue
        stamp = record["start_time"]
        if ranges and not any(lo <= stamp[:10] <= hi for lo, hi in ranges):
            continue
        try:
            data = continuation_data(settings, record["id"])
        except (OSError, ValueError):
            continue
        if data is None:
            continue
        result.append(
            dict(
                course_id=record["course_id"],
                course_name=record["course_name"],
                meeting_id=record["meeting_id"],
                job_key=record["id"],
                name=record["name"],
                start_time=stamp,
                sort_key=stamp,
                **data,
            )
        )
    return result[: settings.batch_size]


def job_status(job):
    if job.get("cleanup_pending"):
        return "Eliminación pendiente"
    if job.get("status") == "waiting_captions":
        return "Texto en proceso"
    if job.get("status") in ("done", "transcribed"):
        return "TXT disponible"
    if job.get("status") == "sync_pending":
        return "Copia pendiente"
    if job.get("paused"):
        return "En pausa"
    if job.get("status") == "transcribing":
        return "Tramos guardados"
    if job.get("status") == "verifying":
        return "Verificando TXT"
    if job.get("video_id"):
        return "Continuar transcripción"
    if job.get("status") in ("uploading", "upload_unknown"):
        return "Recuperar subida"
    if job.get("video"):
        return "Video en esta PC"
    return "Por descargar"
