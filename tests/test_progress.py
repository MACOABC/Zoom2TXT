"""El avance de cada paso y los programas externos."""

from __future__ import annotations

import sys
import threading
import time
import unittest

from zoom2txt.download.zoom_downloader import parse_progress
from zoom2txt.processes import run_process
from zoom2txt.progress import ProgressLog, human_bytes, human_eta, report


class ProgressTests(unittest.TestCase):
    def test_progress_channel_is_optional(self):
        events, lines = [], []
        log = ProgressLog(lines.append, lambda *args: events.append(args))
        log("hola")
        report(log, 1, 0.5, "mitad")
        report(log, 2, None, "sin porcentaje")
        report(print, 0, 0.1, "ignorado")
        report(lines.append, 0, 0.1, "ignorado")
        self.assertEqual(lines, ["hola"])
        self.assertEqual(events, [(1, 0.5, "mitad"), (2, -1.0, "sin porcentaje")])

    def test_download_progress_lines_are_parsed(self):
        fraction, detail = parse_progress("[z2t]|52428800|104857600|NA|2097152|25")
        self.assertAlmostEqual(fraction, 0.5)
        self.assertIn("50.0 MB de 100.0 MB", detail)
        self.assertIn("2.0 MB/s", detail)
        self.assertIn("faltan 25 s", detail)
        fraction, detail = parse_progress("[z2t]|1024|NA|NA|NA|NA")
        self.assertIsNone(fraction)
        self.assertEqual(detail, "1 KB")
        self.assertIsNone(parse_progress("[download] 10% of 5MiB"))
        self.assertIsNone(parse_progress("[z2t]|NA|NA"))
        self.assertEqual(human_bytes(1536 * 1024), "1.5 MB")
        self.assertEqual(human_eta(125), "2 min 05 s")
        self.assertEqual(human_eta(None), "")

    def test_streaming_process_delivers_lines_and_cancels(self):
        seen = []
        result = run_process(
            [sys.executable, "-c", "print('uno'); print('dos'); import sys; sys.stderr.write('aviso')"],
            on_line=seen.append,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0)
        self.assertEqual(seen, ["uno", "dos"])
        self.assertIn("aviso", result.stderr)
        cancel = threading.Event()
        threading.Timer(0.4, cancel.set).start()
        started = time.monotonic()
        with self.assertRaises(InterruptedError):
            run_process(
                [sys.executable, "-c", "import time; print('x', flush=True); time.sleep(30)"],
                cancel=cancel,
                on_line=seen.append,
                timeout=60,
            )
        self.assertLess(time.monotonic() - started, 15)


if __name__ == "__main__":
    unittest.main()
