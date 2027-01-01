"""Regression tests: synthetic data only; live HTTP forbidden."""

import importlib
import ipaddress
import json
import os
import socket
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.cookiejar import MozillaCookieJar
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import MagicMock, Mock, patch

_session = tempfile.TemporaryDirectory(prefix="zoom2txt-tests-")
os.environ["ZOOM2TXT_DATA_DIR"] = _session.name
os.environ["QT_QPA_PLATFORM"] = "offscreen"
os.environ.pop("GEMINI_API_KEY", None)
os.environ.pop("GOOGLE_API_KEY", None)


def _is_guard_wrapper(obj) -> bool:
    return getattr(obj, "_zoom2txt_guard", False) is True


def _resolve_network_attempts() -> list[str]:
    socket_cls = getattr(socket, "socket", None)
    for obj in (
        getattr(socket, "getaddrinfo", None),
        getattr(socket, "gethostbyname", None),
        getattr(socket, "gethostbyname_ex", None),
        getattr(socket_cls, "connect", None),
        getattr(socket_cls, "connect_ex", None),
    ):
        if _is_guard_wrapper(obj):
            record = getattr(obj, "_zoom2txt_record", None)
            if isinstance(record, list):
                return record
    existing = globals().get("NETWORK_ATTEMPTS")
    if isinstance(existing, list):
        return existing
    return []


NETWORK_ATTEMPTS: list[str] = _resolve_network_attempts()


def _host_label(host) -> str:
    if isinstance(host, bytes | bytearray):
        return host.decode("ascii", errors="backslashreplace")
    return str(host)


def _normalize_host(host):
    if isinstance(host, bytes | bytearray):
        return host.decode("ascii", errors="ignore")
    return host


def is_local_host(host) -> bool:
    if host is None:
        return True
    if isinstance(host, str):
        if not host:
            return True
    elif isinstance(host, bytes | bytearray):
        if not host:
            return True
        host = _normalize_host(host)
    if isinstance(host, str) and host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except (TypeError, ValueError):
        return False


def make_guarded_getaddrinfo(original, record):
    def guarded_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
        if not is_local_host(host):
            label = _host_label(host)
            record.append(f"getaddrinfo {label}")
            raise AssertionError(f"LIVE NETWORK FORBIDDEN: getaddrinfo {label}")
        return original(_normalize_host(host), port, family, type, proto, flags)

    guarded_getaddrinfo._zoom2txt_guard = True
    guarded_getaddrinfo._zoom2txt_record = record
    return guarded_getaddrinfo


def make_guarded_resolver(original, record):
    name = getattr(original, "__name__", "resolver")

    def guarded_resolver(host, *args, **kwargs):
        if not is_local_host(host):
            label = _host_label(host)
            record.append(f"{name} {label}")
            raise AssertionError(f"LIVE NETWORK FORBIDDEN: {name} {label}")
        return original(_normalize_host(host), *args, **kwargs)

    guarded_resolver._zoom2txt_guard = True
    guarded_resolver._zoom2txt_record = record
    return guarded_resolver


def make_guarded_connect(original, record):
    def guarded_connect(sock, address):
        family = getattr(sock, "family", None)
        if family in (socket.AF_INET, socket.AF_INET6) and isinstance(address, tuple) and address:
            host = address[0]
            if not is_local_host(host):
                label = _host_label(host)
                record.append(f"connect {label}")
                raise AssertionError(f"LIVE NETWORK FORBIDDEN: connect {label}")
            normalized = _normalize_host(host)
            if normalized is not host:
                address = (normalized, *address[1:])
        return original(sock, address)

    guarded_connect._zoom2txt_guard = True
    guarded_connect._zoom2txt_record = record
    return guarded_connect


def _forbid_http(name: str, message: str, record: list[str] | None = None):
    target = NETWORK_ATTEMPTS if record is None else record

    def guarded_http(*_args, **_kwargs):
        target.append(name)
        raise AssertionError(message)

    guarded_http._zoom2txt_guard = True
    guarded_http._zoom2txt_record = target
    return guarded_http


_SOCKET_GUARD_INSTALLED = False


def _install_socket_guard() -> None:
    global _SOCKET_GUARD_INSTALLED
    if _SOCKET_GUARD_INSTALLED:
        return
    if not _is_guard_wrapper(socket.getaddrinfo):
        socket.getaddrinfo = make_guarded_getaddrinfo(socket.getaddrinfo, NETWORK_ATTEMPTS)
    if not _is_guard_wrapper(socket.gethostbyname):
        socket.gethostbyname = make_guarded_resolver(socket.gethostbyname, NETWORK_ATTEMPTS)
    if not _is_guard_wrapper(socket.gethostbyname_ex):
        socket.gethostbyname_ex = make_guarded_resolver(socket.gethostbyname_ex, NETWORK_ATTEMPTS)
    if not _is_guard_wrapper(socket.socket.connect):
        socket.socket.connect = make_guarded_connect(socket.socket.connect, NETWORK_ATTEMPTS)
    if not _is_guard_wrapper(socket.socket.connect_ex):
        socket.socket.connect_ex = make_guarded_connect(socket.socket.connect_ex, NETWORK_ATTEMPTS)
    _SOCKET_GUARD_INSTALLED = True


_install_socket_guard()

# google-genai usa httpx2; otras librerías, httpx. Se bloquean los que haya.
for _name in ("httpx", "httpx2"):
    with patch("socket.has_ipv6", False):
        try:
            _http = importlib.import_module(_name)
        except ImportError:
            continue
    for _client in (_http.Client, _http.AsyncClient):
        if not _is_guard_wrapper(_client.send):
            patch.object(
                _client, "send", _forbid_http(_name, "LIVE HTTP FORBIDDEN", NETWORK_ATTEMPTS)
            ).start()


def check_network_attempts() -> None:
    if NETWORK_ATTEMPTS:
        attempts = list(NETWORK_ATTEMPTS)
        NETWORK_ATTEMPTS.clear()
        raise AssertionError("Una prueba intentó usar la red: " + ", ".join(attempts))


with patch("socket.has_ipv6", False):
    import requests

if not _is_guard_wrapper(requests.sessions.Session.request):
    patch.object(
        requests.sessions.Session,
        "request",
        _forbid_http("requests", "LIVE HTTP FORBIDDEN", NETWORK_ATTEMPTS),
    ).start()

from PySide6.QtCore import QEvent
from PySide6.QtWidgets import QApplication, QMessageBox

import main
from zoom2txt import config, security
from zoom2txt.blackboard import client as bc
from zoom2txt.blackboard import registry as reg
from zoom2txt.core import pipeline
from zoom2txt.gui import queue_worker, workers
from zoom2txt.gui.main_window import MainWindow
from zoom2txt.security import read_private_json, redact, write_private_json
from zoom2txt.storage import StateStore, atomic_write, safe_name
from zoom2txt.work_items import item_from_job, pending_items

APP = QApplication.instance() or QApplication([])
main.speak_spanish(APP)
VTT = b"WEBVTT\n\n00:00:01.000 --> 00:00:03.000\nHola, clase de prueba.\n"


class HardeningTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="case-", dir=_session.name)
        self.root = Path(self.temp.name).resolve()  # sin nombres cortos como RUNNER~1
        self.s = config.Settings(
            zoom_user="test",
            videos_dir=self.root / "videos",
            transcripts_dir=self.root / "txt",
            materials_dir=self.root / "material",
            term_start="2026-03-30",
        )
        for p in (self.s.videos_dir, self.s.transcripts_dir, self.s.materials_dir):
            p.mkdir()
        self.patches = [
            patch.object(config, "DATA_DIR", self.root),
            patch.object(pipeline, "DATA_DIR", self.root),
            patch.object(config, "SETTINGS_FILE", self.root / "settings.json"),
            patch.object(reg, "REGISTRY_FILE", self.root / "legacy.json"),
            patch.object(
                security,
                "_protect",
                side_effect=lambda data, decrypt=False: bytes(byte ^ 0xA5 for byte in data),
            ),
            patch.object(
                requests.sessions.Session,
                "request",
                side_effect=_forbid_http("requests", "LIVE HTTP FORBIDDEN"),
            ),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        # Sin un bucle de eventos, lo marcado con deleteLater() seguiría vivo en la prueba siguiente.
        APP.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        for p in reversed(self.patches):
            p.stop()
        self.temp.cleanup()
        check_network_attempts()

    def test_settings_json_shapes(self):
        for value in (
            [],
            None,
            "bad",
            123,
            {"wizard_done": "false", "delete_local_video": "true"},
        ):
            atomic_write(config.SETTINGS_FILE, json.dumps(value))
            result = config.Settings.load()
            self.assertFalse(result.delete_local_video)
            self.assertFalse(result.wizard_done)

    def test_settings_no_relative_paths(self):
        atomic_write(
            config.SETTINGS_FILE,
            json.dumps({"videos_dir": "", "transcripts_dir": "../outside"}),
        )
        self.assertTrue(config.Settings.load().transcripts_dir.is_absolute())

    def test_settings_no_plain_http(self):
        atomic_write(config.SETTINGS_FILE, json.dumps({"blackboard_url": "http://example.org"}))
        self.assertEqual(config.Settings.load().blackboard_url, "")

    def test_blackboard_url_has_no_institutional_default(self):
        self.assertEqual(config.Settings().blackboard_url, "")
        self.assertTrue(config.validate_blackboard_url("https://campus.example.edu")[0])
        self.assertFalse(
            config.validate_blackboard_url(
                "https://user:" + "pass" + chr(64) + "campus.example.edu"
            )[0]
        )

    def test_encrypted_json_round_trip(self):
        p = self.root / "token.json"
        value = {"refresh_token": "TEST_ONLY_SECRET"}
        write_private_json(p, value)
        self.assertNotIn("TEST_ONLY_SECRET", p.read_text())
        self.assertEqual(read_private_json(p), value)

    def test_legacy_secret_migrates(self):
        p = self.root / "session.json"
        atomic_write(p, '{"cookie":"DUMMY"}')
        self.assertEqual(read_private_json(p), {"cookie": "DUMMY"})
        self.assertNotIn("DUMMY", p.read_text())

    def test_redaction(self):
        result = redact(
            "bot12345:abcdefghijklmnopqrstuvwxyz email@example.com refresh_token=SECRET"
        )
        for value in ("abcdefghijklmnopqrstuvwxyz", "email@example.com", "SECRET"):
            self.assertNotIn(value, result)

    def test_atomic_replace_preserves_old(self):
        p = self.root / "good.txt"
        atomic_write(p, "original")
        with patch("zoom2txt.storage.os.replace", side_effect=PermissionError("fixture")):
            with self.assertRaises(PermissionError):
                atomic_write(p, "new")
        self.assertEqual(p.read_text(), "original")

    def test_safe_names(self):
        for value in ("CON", "..", "x/y", "a" * 300, "x%(bad)s"):
            result = safe_name(value)
            self.assertLessEqual(len(result), 100)
            self.assertNotIn("/", result)
            self.assertNotIn("%", result)
        self.assertNotEqual(reg.short_name_for("Curso / 754"), reg.short_name_for("Curso / 755"))

    def test_registry_concurrent_updates(self):
        def put(n):
            StateStore(self.s).put("test", n, value=n)

        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(put, range(30)))
        self.assertEqual(len(StateStore(self.s).list("test")), 30)

    def test_corrupt_database_has_clear_error(self):
        p = self.root / "bad.sqlite3"
        atomic_write(p, b"not a database")
        with self.assertRaisesRegex(RuntimeError, "historial local"):
            StateStore(self.s, p)

    def test_accounts_are_separate(self):
        from dataclasses import replace

        StateStore(self.s).put("test", "x", value=1)
        self.assertEqual(StateStore(replace(self.s, zoom_user="someoneelse")).get("test", "x"), {})

    def test_registry_no_lost_records(self):
        a, b = reg.Registry(self.s), reg.Registry(self.s)
        p = self.root / "valid.txt"
        atomic_write(p, VTT)
        a.mark_done("c", "a", "A", p)
        b.mark_done("c", "b", "B", p)
        self.assertTrue(a.is_processed("c", "b"))
        self.assertTrue(b.is_processed("c", "a"))

    def test_registry_missing_and_omitted_are_distinct(self):
        r = reg.Registry(self.s)
        with self.assertRaises(ValueError):
            r.mark_done("c", "missing", "nothing")
        r.mark_skipped("c", "omitted", "skip", "Clase")
        self.assertEqual(r.records()[0]["status"], "omitted")
        r.restore(r.records()[0]["id"])
        self.assertFalse(r.is_processed("c", "omitted"))

    def test_registry_detects_modified_transcript(self):
        r = reg.Registry(self.s)
        p = self.root / "valid.txt"
        atomic_write(p, VTT)
        r.mark_done("c", "x", "X", p)
        atomic_write(p, "different")
        self.assertFalse(r.is_processed("c", "x"))

    def test_youtube_progressive_vtt_matches_studio_text(self):
        from zoom2txt.cleaning.subtitle_cleaner import (
            migrar_transcripciones_anteriores,
            vtt_a_texto,
        )

        progressive = """WEBVTT
Kind: captions
Language: es

00:00:01.000 --> 00:00:02.000
Hola<00:00:01.200><c> clase</c>

00:00:02.000 --> 00:00:02.010
Hola clase

00:00:02.010 --> 00:00:04.000
Hola clase
de<00:00:02.300><c> prueba.</c>

00:00:04.000 --> 00:00:04.010


00:00:04.010 --> 00:00:05.000
Repite.

00:00:05.000 --> 00:00:05.010
Repite.

00:00:05.010 --> 00:00:06.000
Repite.
Repite.
"""
        self.assertEqual(
            vtt_a_texto(progressive),
            "Hola clase de prueba.\n\nRepite. Repite.",
        )
        old = self.s.transcripts_dir / "Clase_Para_NotebookLM.txt"
        normal = self.s.transcripts_dir / "Apuntes_Para_NotebookLM.txt"
        atomic_write(old, progressive)
        atomic_write(normal, "Texto que no debe cambiar.")
        self.assertEqual(migrar_transcripciones_anteriores(self.s.transcripts_dir), [old])
        self.assertEqual(old.read_text(), "Hola clase de prueba.\n\nRepite. Repite.")
        self.assertEqual(normal.read_text(), "Texto que no debe cambiar.")

    def test_drive_failure_retains_video_and_txt(self):
        self.s.drive_dir = str(self.root / "absent")
        self.s.delete_local_video = True
        txt = self.s.transcripts_dir / "class.txt"
        vid = self.s.videos_dir / "class.mp4"
        atomic_write(txt, VTT)
        atomic_write(vid, b"video")
        self.assertFalse(pipeline._post_proceso(txt, vid, self.s, lambda _: None))
        self.assertTrue(txt.exists())
        self.assertTrue(vid.exists())

    def test_verified_copy_allows_opt_in_cleanup(self):
        folder = self.root / "copy"
        folder.mkdir()
        self.s.drive_dir = str(folder)
        self.s.delete_local_video = True
        txt = self.s.transcripts_dir / "class.txt"
        vid = self.s.videos_dir / "class.mp4"
        atomic_write(txt, VTT)
        atomic_write(vid, b"video")
        self.assertTrue(pipeline._post_proceso(txt, vid, self.s, lambda _: None))
        self.assertEqual((folder / "class.txt").read_bytes(), VTT)
        self.assertFalse(vid.exists())

    def test_no_delete_outside_videos_directory(self):
        self.s.delete_local_video = True
        txt = self.s.transcripts_dir / "class.txt"
        vid = self.root / "outside.mp4"
        atomic_write(txt, VTT)
        atomic_write(vid, b"video")
        pipeline._post_proceso(txt, vid, self.s, lambda _: None)
        self.assertTrue(vid.exists())

    def client(self):
        c = bc.BlackboardClient.__new__(bc.BlackboardClient)
        c.base = "https://example.invalid"
        c.log = lambda _: None
        c.session = Mock()
        c.coverage = []
        return c

    def test_forbidden_material_is_error(self):
        c = self.client()
        c.session.get.return_value = NS(status_code=403)
        with self.assertRaises(bc.BlackboardError):
            c.list_course_materials("c", "Course")

    def test_attachment_page_login_rejected(self):
        c = self.client()
        resp = Mock(
            status_code=200,
            headers={"Content-Type": "text/html"},
            url="https://example.invalid/login",
        )
        resp.iter_content.return_value = iter([b"<html>Login</html>"])
        c.session.get.return_value = MagicMock()
        c.session.get.return_value.__enter__.return_value = resp
        dest = self.root / "class.pdf"
        atomic_write(dest, b"%PDF-old")
        with self.assertRaises(bc.BlackboardError):
            c.download_attachment(
                bc.MaterialFile("c", "C", "i", "a", "class.pdf", "class.pdf"), dest
            )
        self.assertEqual(dest.read_bytes(), b"%PDF-old")

    def test_valid_pdf_is_accepted(self):
        c = self.client()
        data = b"%PDF-1.7\nvalid fixture"
        resp = Mock(
            status_code=200,
            headers={"Content-Length": str(len(data))},
            url="https://example.invalid/file",
        )
        resp.iter_content.return_value = iter([data])
        c.session.get.return_value = MagicMock()
        c.session.get.return_value.__enter__.return_value = resp
        dest = self.root / "file.pdf"
        c.download_attachment(bc.MaterialFile("c", "C", "i", "a", "file.pdf", "file.pdf"), dest)
        self.assertEqual(dest.read_bytes(), data)

    def test_lti_rejects_unknown_destination(self):
        c = self.client()
        embedded_credentials = "https://user:" + "password" + chr(64) + "zoom.us"
        for url in (
            "http://zoom.us",
            "https://zoom.us.evil.invalid",
            embedded_credentials,
        ):
            with self.assertRaises(bc.BlackboardError):
                c._validate_lti_url(url)
        c._validate_lti_url("https://applications.zoom.us/lti/rich")

    def test_material_cancel_preserves_previous(self):
        c = self.client()
        cancel = threading.Event()
        cancel.set()
        resp = Mock(status_code=200, headers={}, url="https://example.invalid/file")
        resp.iter_content.return_value = iter([b"%PDF-new"])
        c.session.get.return_value = MagicMock()
        c.session.get.return_value.__enter__.return_value = resp
        dest = self.root / "file.pdf"
        atomic_write(dest, b"%PDF-old")
        with self.assertRaises(InterruptedError):
            c.download_attachment(
                bc.MaterialFile("c", "C", "i", "a", "file.pdf", "file.pdf"),
                dest,
                cancel,
            )
        self.assertEqual(dest.read_bytes(), b"%PDF-old")

    def test_settings_layout_fits(self):
        from zoom2txt.gui import style
        from zoom2txt.gui.settings_dialog import SettingsDialog

        style.apply_theme(APP, "light")
        dialog = SettingsDialog(self.s)
        self.assertLess(dialog.minimumSizeHint().width(), 800)
        self.assertFalse(hasattr(dialog, "tg_edit"))
        dialog.close()

    def test_scan_does_not_persist_omissions(self):
        events = []
        recordings = [
            bc.Recording(
                "c",
                "Curso",
                "short",
                "T",
                "2026-04-01",
                extra={"startTime": "2026-04-01 12:00:00", "duration": 10},
            ),
            bc.Recording(
                "c",
                "Curso",
                "long",
                "T",
                "2026-04-01",
                extra={"startTime": "2026-04-01 12:00:00", "duration": 90},
            ),
        ]

        class Fake:
            def __init__(self, *a):
                self.session = NS(close=lambda: events.append("cerrada"))

            def is_logged_in(self):
                return True

            def get_current_courses(self):
                return [{"id": "c", "name": "Curso"}]

            def find_zoom_content(self, *a):
                return "content"

            def open_zoom_portal(self, *a):
                events.append("portal")
                return ("origin", "id", {})

            def list_recordings(self, *a):
                return recordings

            def recording_detail(self, *a):
                events.append("detail")
                a[-1].play_url = "https://example.invalid/recording"
                return a[-1]

            def export_cookies(self, *a):
                events.append("cookies")

        problems, errors = [], []
        with patch.object(bc, "BlackboardClient", Fake):
            worker = workers.ScanWorker(self.s)
            worker.done.connect(problems.append)
            worker.failed.connect(errors.append)
            worker.run()
        self.assertFalse(errors)
        self.assertEqual(problems, [[]])
        # Se propone la más larga del día, sin registrar la otra como omitida.
        self.assertEqual([item["meeting_id"] for item in pending_items(self.s)], ["long"])
        self.assertEqual(reg.Registry(self.s).records(), [])
        # Buscar solo lee la lista: el permiso de cada grabación se pide al transcribirla.
        self.assertEqual(events, ["cerrada", "portal", "cerrada"])
        p = self.s.transcripts_dir / "existing.txt"
        atomic_write(p, VTT)
        reg.Registry(self.s).mark_done("c", "long", "Long", p)
        self.assertEqual(pending_items(self.s), [])

    def test_queue_deduplicates_selection(self):
        target = self.s.transcripts_dir / "good.txt"
        atomic_write(target, VTT)
        item = dict(
            course_id="c",
            meeting_id="m",
            name="Clase",
            play_url="https://example.invalid/r",
        )
        item["job_key"] = reg.recording_key("c", "m")
        with patch.object(queue_worker, "run_pipeline", return_value=target) as run:
            queue_worker.QueueWorker([item, item], self.s).run()
        self.assertEqual(run.call_count, 1)

    def test_only_the_zoom_permission_is_saved_and_always_encrypted(self):
        c = self.client()
        c.session.cookies = jar = requests.cookies.RequestsCookieJar()
        jar.set("campus", "DEL_CAMPUS", domain="example.invalid", secure=True)
        jar.set("zoom", "DE_ZOOM", domain=".zoom.us", secure=True, expires=4_000_000_000)
        jar.set("portal", "DEL_PORTAL", domain="applications.zoom.us", path="/lti")
        jar.set("vieja", "VENCIDA", domain=".zoom.us", expires=1_000)
        path = self.root / "permiso.json"
        with patch("tempfile.mkstemp", wraps=tempfile.mkstemp) as made:
            c.export_cookies(path)
        # El único archivo temporal es el que ya va cifrado.
        self.assertEqual([call.kwargs["prefix"] for call in made.call_args_list], [".permiso.json."])
        self.assertNotIn("DE_ZOOM", path.read_text())
        plain = self.root / "cookies.txt"
        plain.write_text(read_private_json(path)["netscape"], encoding="utf-8")
        loaded = MozillaCookieJar()
        loaded.load(plain, ignore_discard=True)
        self.assertEqual(
            sorted((k.domain, k.path, k.name, k.value, k.secure) for k in loaded),
            [
                (".zoom.us", "/", "zoom", "DE_ZOOM", True),
                ("applications.zoom.us", "/lti", "portal", "DEL_PORTAL", False),
            ],
        )

    def test_material_version_and_hash(self):
        mf = bc.MaterialFile("c", "Curso", "i", "a", "file.pdf", "file.pdf", version="new")

        class Fake:
            def __init__(self, *a):
                self.coverage, self.material_issues = [], []
                self.session = NS(close=lambda: None)

            def is_logged_in(self):
                return True

            def get_current_courses(self):
                return [{"id": "c", "name": "Curso"}]

            def list_course_materials(self, *a):
                return [mf]

        results = []
        with patch.object(bc, "BlackboardClient", Fake):
            worker = workers.MaterialScanWorker(self.s)
            worker.found.connect(lambda rows, missing: results.append((rows, missing)))
            worker.run()
            item = results[-1][1][0]
            atomic_write(item["dest"], b"%PDF-fixture")
            from zoom2txt.storage import digest

            StateStore(self.s).put(
                "material", item["key"], version="old", checksum=digest(item["dest"])
            )
            worker.run()
            self.assertEqual(len(results[-1][1]), 1)
            StateStore(self.s).put("material", item["key"], version="new")
            worker.run()
            self.assertEqual(len(results[-1][1]), 0)
            atomic_write(item["dest"], b"corrupt")
            worker.run()
            self.assertEqual(len(results[-1][1]), 1)

    def test_public_desktop_has_no_remote_control_surface(self):
        settings = config.Settings()
        self.assertFalse(hasattr(settings, "telegram_chat_id"))
        self.assertFalse(hasattr(MainWindow, "_start_bot"))

    def test_rejected_close_does_not_stop_services(self):
        fake = Mock(_closing=False, _may_close=lambda: False)
        event = Mock()
        MainWindow.closeEvent(fake, event)
        event.ignore.assert_called_once()
        event.accept.assert_not_called()
        fake._stop_all.assert_not_called()
        fake._begin_closing.assert_not_called()

    def test_contrast_aa(self):
        from zoom2txt.gui.style import PALETTES

        def lum(h):
            vs = [int(h[i : i + 2], 16) / 255 for i in (1, 3, 5)]
            return sum(
                a * b
                for a, b in zip(
                    [v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4 for v in vs],
                    [0.2126, 0.7152, 0.0722],
                    strict=True,
                )
            )

        def ratio(a, b):
            x, y = sorted([lum(a), lum(b)])
            return (y + 0.05) / (x + 0.05)

        for p in PALETTES.values():
            for key in ("ACCENT", "ACCENT_HI", "ACCENT_DN"):
                self.assertGreaterEqual(ratio(p["ON_ACCENT"], p[key]), 4.5)
            self.assertGreaterEqual(ratio(p["SUCCESS"], p["CONSOLE_BG"]), 4.5)
            self.assertGreaterEqual(ratio(p["LINK"], p["SURFACE"]), 4.5)

    def test_gui_exception_is_reported_and_redacted(self):
        import sys

        from main import install_exception_handler

        old = sys.excepthook
        fake = NS(activeWindow=lambda: None)
        try:
            handler = install_exception_handler(fake)
            with patch.object(QMessageBox, "critical") as dialog:
                handler(RuntimeError, RuntimeError("upload?upload_id=SECRET"), None)
                self.assertNotIn("SECRET", dialog.call_args.args[2])
                self.assertIn("Historial", dialog.call_args.args[2])
            self.assertFalse(fake._reporting_error)
        finally:
            sys.excepthook = old

    def test_manual_recovery_uses_local_password_not_plain_file(self):
        from zoom2txt.auth import credentials

        state = StateStore(self.s)
        key = "manual-test"
        job = {"id": key, "name": "Clase", "status": "downloading"}
        path = self.root / "jobs" / state.namespace / (key + ".json")
        write_private_json(path, {"zoom_url": "https://zoom.us/rec/share/test"})
        with (
            patch.object(
                credentials, "get_zoom_password", return_value="dummy-password"
            ) as password,
            patch.object(queue_worker, "run_pipeline", return_value=None) as process,
        ):
            queue_worker.QueueWorker([item_from_job(job)], self.s).run()
            password.assert_called_once_with("test")
            self.assertEqual(process.call_args.args[1], "dummy-password")
        self.assertNotIn("dummy-password", path.read_text())


if __name__ == "__main__":
    unittest.main()
