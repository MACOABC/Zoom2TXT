"""Cachés y transcriptores sintéticos para las pruebas sin red de la edición 3.3."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from unittest.mock import patch

import test_hardening as base  # noqa: F401 — aísla los directorios antes de cargar la app
from test_gemini_engine import varied

from zoom2txt.core import pipeline
from zoom2txt.storage import StateStore
from zoom2txt.transcription import gemini_client, quota
from zoom2txt.transcription import gemini_engine as ge


def save_manifest(workspace, manifest):
    (workspace / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")


def read_manifest(workspace):
    return json.loads((workspace / "manifest.json").read_text(encoding="utf-8"))


def write_cache(settings, key, texts, *, source="fuente-sintetica", warnings=None, sent=None):
    workspace = pipeline.gemini_workspace(StateStore(settings), key)
    workspace.mkdir(parents=True, exist_ok=True)
    manifest = {
        "source": source,
        "model": quota.MODEL,
        "duration": 600.0 * len(texts),
        "chunk_seconds": 600.0,
        "silences": [],
        "quiet": [],
        "pieces": [],
        "done": {},
        "splits": {},
        "spans": {},
    }
    for index, text in enumerate(texts):
        start = index * 600.0
        name = f"tramo_{index + 1:02d}.txt"
        data = text.encode("utf-8")
        (workspace / name).write_bytes(data)
        was_sent = sent[index] if sent is not None else bool(text)
        speech = 600.0 if was_sent else 0.0
        if not was_sent:
            manifest["silences"].append([start, start + 600.0])
            manifest["quiet"].append([start, start + 600.0])
        manifest["pieces"].append([start, 600.0, speech, speech])
        manifest["done"][str(index)] = {
            "file": name,
            "words": len(text.split()),
            "models": [quota.MODEL] if was_sent else [],
            "sha256": hashlib.sha256(data).hexdigest(),
            "start": start,
            "end": start + 600.0,
            "sent": was_sent,
            "warnings": list(warnings[index]) if warnings is not None else [],
        }
    save_manifest(workspace, manifest)
    return workspace, manifest


class ScriptedTranscriber:
    """Cada paso consume una petición. Una petición inesperada falla inmediatamente."""

    def __init__(self, *steps, model=None):
        self.model = quota.MODEL
        self.fallback_model = quota.FALLBACK_MODEL
        self.next_model = model or self.model
        self.steps = list(steps)
        self.calls = []
        self.rate_waits = 0

    def max_seconds(self):
        return gemini_client.MODEL_MAX_SECONDS.get(
            self.next_model, gemini_client.GENERIC_MAX_SECONDS
        )

    def transcribe(self, audio, log, cancel=None, seconds=None):
        self.calls.append(seconds)
        if not self.steps:
            raise AssertionError(f"Petición inesperada de {seconds} segundos")
        step = self.steps.pop(0)
        if isinstance(step, BaseException):
            raise step
        if callable(step):
            step = step()
        if isinstance(step, gemini_client.ChunkResult):
            return step
        if step == "BUCLE":
            return gemini_client.ChunkResult("", "MAX_TOKENS", 1, 1, 1, self.next_model)
        return gemini_client.ChunkResult(step, "FinishReason.STOP", 1, 1, 1, self.next_model)


def make_job(case, fake, *, analysis=(1200.0, [], []), key="a" * 24, **kwargs):
    media = case.root / "clase.mp4"
    media.write_bytes(b"video sintetico de prueba")
    workspace = pipeline.gemini_workspace(StateStore(case.s), key)

    def cut(media, start, duration, target, cancel=None):
        Path(target).write_bytes(b"audio sintetico de prueba")
        return target

    for mocker in (
        patch.object(ge, "analyze_audio", return_value=analysis),
        patch.object(ge, "cut_audio", side_effect=cut),
    ):
        mocker.start()
        case.addCleanup(mocker.stop)
    log = []
    job = ge.ClassTranscription(media, workspace, fake, log.append, source_id="video-1", **kwargs)
    return job, log


def sentences():
    return " ".join(varied(f"frase{index}palabra", 10) + "." for index in range(20))
