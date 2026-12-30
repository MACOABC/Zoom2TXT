"""T10 · Cookies temporales, integridad de los parciales y barrido de restos."""

import os
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import test_hardening as base

from zoom2txt import config
from zoom2txt.download import zoom_downloader as zd
from zoom2txt.security import write_private_json

PLAY = "https://campus.zoom.us/rec/play/clase-sintetica"
VIDEO = b"\x00\x00\x00\x18ftypmp42" + bytes(range(251)) * 12
COOKIES = (
    "# Netscape HTTP Cookie File\n"
    "\n# comentario\n"
    "campus.zoom.us\tFALSE\t/\tFALSE\t0\tcurso\tuno\n"
    "#HttpOnly_.zoom.us\tTRUE\t/rec\tTRUE\t2000000000\tsesion\tdos\n"
)


def media_response(body, status, content_range=None):
    response = MagicMock(status_code=status)
    response.headers = {"Content-Type": "video/mp4", "Content-Length": str(len(body))}
    if content_range is not None:
        response.headers["Content-Range"] = content_range
    response.iter_content.return_value = [body]
    response.__enter__.return_value = response
    return response


class DownloadTests(unittest.TestCase):
    setUp = base.HardeningTests.setUp
    tearDown = base.HardeningTests.tearDown

    def test_session_loads_both_netscape_cookies_in_memory(self):
        with ExitStack() as stack:
            for name in (
                "TemporaryDirectory",
                "NamedTemporaryFile",
                "TemporaryFile",
                "mkstemp",
                "mkdtemp",
            ):
                stack.enter_context(
                    patch.object(
                        tempfile,
                        name,
                        side_effect=AssertionError("Se intentó crear un temporal para cookies"),
                    )
                )
            with zd._zoom_session(COOKIES) as session:
                jar = {cookie.name: cookie for cookie in session.cookies}
                self.assertEqual(set(jar), {"curso", "sesion"})
                self.assertEqual(jar["curso"].value, "uno")
                self.assertEqual(jar["sesion"].value, "dos")
                self.assertEqual(jar["sesion"].domain.lstrip("."), "zoom.us")
                self.assertEqual(jar["sesion"].path, "/rec")
                self.assertTrue(jar["sesion"].secure)

    def test_yt_dlp_receives_cookie_file_under_private_tmp_and_cleans_it(self):
        encrypted = self.root / "sesion.json"
        write_private_json(encrypted, {"netscape": COOKIES})
        seen = []

        def runner(command, **_kwargs):
            plain = Path(command[command.index("--cookies") + 1])
            seen.append(plain)
            self.assertEqual(plain.read_text(encoding="utf-8"), COOKIES)
            self.assertTrue(plain.resolve().is_relative_to((config.DATA_DIR / "tmp").resolve()))
            self.assertFalse(plain.resolve().is_relative_to(self.s.videos_dir.resolve()))
            Path(command[command.index("-o") + 1]).write_bytes(VIDEO)
            return SimpleNamespace(returncode=0, stderr="")

        with (
            patch.object(
                zd, "_download_direct", side_effect=zd.ZoomPlayerError("Reproductor clásico")
            ),
            patch.object(zd, "yt_dlp_path", return_value="yt-dlp"),
            patch.object(zd, "run_process", side_effect=runner),
        ):
            result = zd.descargar_zoom(PLAY, "", "clase", self.s.videos_dir, Mock(), encrypted)
        self.assertEqual(result.read_bytes(), VIDEO)
        self.assertEqual(len(seen), 1)
        self.assertFalse(seen[0].exists())

    def resume(self, responses):
        session = Mock()
        session.get.side_effect = responses
        info = {"mp4_url": "https://campus.zoom.us/clase.mp4", "referer": PLAY}
        dest = self.s.videos_dir / "clase.mp4"
        with (
            patch.object(zd, "_zoom_session", return_value=session),
            patch.object(zd, "resolve_unified_player", return_value=info),
            patch.object(zd.time, "sleep"),
        ):
            result = zd._download_direct(PLAY, dest, Mock(), "", None)
        session.close.assert_called_once()
        return result.read_bytes(), [
            call.kwargs["headers"].get("Range") for call in session.get.call_args_list
        ]

    def test_bad_ranges_restart_from_zero_and_discard_received_bytes(self):
        prefix = 120
        total = len(VIDEO)
        for header in (None, f"bytes 0-{total - 1}/{total}", f"bytes {prefix}-{total - 2}/{total}"):
            with self.subTest(header=header):
                part = self.s.videos_dir / "clase.mp4.z2tpart"
                part.write_bytes(VIDEO[:prefix])
                bad = media_response(b"x" * (total - prefix), 206, header)
                content, ranges = self.resume([bad, media_response(VIDEO, 200)])
                self.assertEqual(ranges, [f"bytes={prefix}-", None])
                self.assertEqual(content, VIDEO)
                self.assertFalse(part.exists())

    def test_valid_range_appends_only_the_missing_bytes(self):
        prefix = 120
        total = len(VIDEO)
        part = self.s.videos_dir / "clase.mp4.z2tpart"
        part.write_bytes(VIDEO[:prefix])
        response = media_response(VIDEO[prefix:], 206, f"bytes {prefix}-{total - 1}/{total}")
        content, ranges = self.resume([response])
        self.assertEqual(ranges, [f"bytes={prefix}-"])
        self.assertEqual(content, VIDEO)
        self.assertFalse(part.exists())

    def test_sweep_removes_only_old_cookie_and_session_artifacts(self):
        from zoom2txt.housekeeping import sweep_stale_secrets

        now = 1_800_000_000
        tmp = config.DATA_DIR / "tmp"
        videos = self.s.videos_dir / "perfil" / "clase"
        sessions = config.DATA_DIR / "sessions" / "perfil"
        old = [
            tmp / ".session-antigua",
            videos / ".session-antigua",
            sessions / ".cookies-antiguas",
        ]
        recent = [tmp / ".session-nueva", videos / ".session-nueva", sessions / ".cookies-nuevas"]
        witnesses = [videos / "clase.mp4", sessions / "key.json"]
        for path in old + recent + witnesses:
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.name.startswith(".session-"):
                path.mkdir()
                (path / "cookies.txt").write_text("resto", encoding="utf-8")
            else:
                path.write_bytes(b"testigo")
            stamp = now - (1 if path in recent else 86_400)
            os.utime(path, (stamp, stamp))

        self.assertEqual(sweep_stale_secrets(self.s, now=now), 3)
        for path in old:
            self.assertFalse(path.exists(), str(path))
        for path in recent + witnesses:
            self.assertTrue(path.exists(), str(path))
        self.assertEqual(sweep_stale_secrets(self.s, now=now), 0)
