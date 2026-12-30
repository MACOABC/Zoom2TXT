"""T01 · Guardia de red de las pruebas: DNS, sockets y clientes HTTP bloqueados y
registrados. Todo con transportes simulados: ninguna prueba abre un socket ni un puerto."""

from __future__ import annotations

import importlib
import importlib.util
import os
import shutil
import socket
import subprocess
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import test_hardening as base

from zoom2txt import config

AF_UNIX = getattr(socket, "AF_UNIX", 1)


def fake_transport_request():
    import requests

    # La salida queda simulada incluso si se elimina por error la guardia de requests.
    with patch.object(requests.adapters.HTTPAdapter, "send", return_value=requests.Response()):
        requests.get("https://example.invalid/", timeout=5)


def fake_google_request():
    import httplib2

    # Pasar también un doble de la conexión evita crear un socket si falta la guardia.
    with patch.object(httplib2.Http, "_request", return_value=(httplib2.Response({}), b"")):
        httplib2.Http().request("https://example.invalid/", connection_type=Mock())


class NetworkGuardTests(unittest.TestCase):
    setUp = base.HardeningTests.setUp
    tearDown = base.HardeningTests.tearDown

    def test_gemini_keys_from_the_environment_never_reach_the_tests(self):
        self.assertNotIn("GEMINI_API_KEY", os.environ)
        self.assertNotIn("GOOGLE_API_KEY", os.environ)
        self.assertEqual(config.load_gemini_api_key(), "")

    def test_only_loopback_hosts_are_local(self):
        for host in (
            None,
            "",
            b"",
            "localhost",
            "LOCALHOST",
            "127.0.0.1",
            "127.5.5.5",
            "::1",
            b"localhost",
        ):
            with self.subTest(host=host):
                self.assertTrue(base.is_local_host(host))
        for host in ("example.invalid", "zoom.us", "192.0.2.1", "2001:db8::1", b"example.invalid"):
            with self.subTest(host=host):
                self.assertFalse(base.is_local_host(host))

    def test_dns_lookups_are_blocked_for_any_family_and_recorded(self):
        original = Mock(return_value=["ok"])
        record: list[str] = []
        guarded = base.make_guarded_getaddrinfo(original, record)
        for args in (
            ("example.invalid", 443),
            ("example.invalid", 443, 0),  # AF_UNSPEC, el valor por defecto
            (b"example.invalid", 443, socket.AF_INET),
        ):
            with self.subTest(args=args), self.assertRaises(AssertionError):
                guarded(*args)
        original.assert_not_called()
        self.assertEqual(len(record), 3)
        self.assertEqual(guarded("localhost", 0), ["ok"])
        original.assert_called_once()

    def test_name_resolvers_follow_the_same_rule(self):
        original = Mock(return_value="127.0.0.1")
        record: list[str] = []
        resolver = base.make_guarded_resolver(original, record)
        with self.assertRaises(AssertionError):
            resolver("example.invalid")
        original.assert_not_called()
        self.assertEqual(len(record), 1)
        self.assertEqual(resolver("localhost"), "127.0.0.1")

    def test_connect_is_blocked_outside_loopback_without_calling_the_original(self):
        original = Mock(return_value=None)
        record: list[str] = []
        connect = base.make_guarded_connect(original, record)
        with self.assertRaises(AssertionError):
            connect(SimpleNamespace(family=socket.AF_INET), ("192.0.2.1", 80))
        with self.assertRaises(AssertionError):
            connect(SimpleNamespace(family=socket.AF_INET6), ("2001:db8::1", 80, 0, 0))
        original.assert_not_called()
        self.assertEqual(len(record), 2)
        connect(SimpleNamespace(family=socket.AF_INET), ("127.0.0.1", 9))
        connect(SimpleNamespace(family=AF_UNIX), "ruta")
        self.assertEqual(original.call_count, 2)

    def test_the_socket_module_is_patched_once_with_marked_wrappers(self):
        for function in (
            socket.getaddrinfo,
            socket.gethostbyname,
            socket.gethostbyname_ex,
            socket.socket.connect,
            socket.socket.connect_ex,
        ):
            with self.subTest(function=getattr(function, "__name__", function)):
                self.assertTrue(getattr(function, "_zoom2txt_guard", False))

    def test_httpx_clients_are_blocked_and_recorded(self):
        names = [n for n in ("httpx", "httpx2") if importlib.util.find_spec(n)]
        self.assertTrue(names, "google-genai necesita al menos uno")
        record = base.NETWORK_ATTEMPTS
        for name in names:
            http = importlib.import_module(name)
            reached = Mock(return_value=http.Response(200))
            with self.subTest(cliente=name):
                self.assertFalse(record)
                try:
                    transport = http.MockTransport(reached)
                    with http.Client(transport=transport, trust_env=False) as client:
                        with self.assertRaises(AssertionError):
                            client.get("https://example.invalid/")
                    reached.assert_not_called()
                    self.assertEqual(record, [name])
                finally:
                    record.clear()

    def test_the_real_gemini_client_cannot_reach_the_network(self):
        from google import genai

        record = base.NETWORK_ATTEMPTS
        try:
            client = genai.Client(api_key="clave-ficticia-123")
            with self.assertRaises(AssertionError):
                client.models.generate_content(model="gemini-3.5-flash-lite", contents="hola")
            self.assertTrue(record)
        finally:
            record.clear()

    def test_requests_and_httplib2_guards_also_record_the_attempt(self):
        record = base.NETWORK_ATTEMPTS
        cases = (
            ("requests", fake_transport_request),
            ("httplib2", fake_google_request),
        )
        for name, call in cases:
            with self.subTest(transporte=name):
                try:
                    with self.assertRaises(AssertionError):
                        call()
                    self.assertTrue(record, f"{name} no dejó registro del intento")
                finally:
                    record.clear()

    def test_check_network_attempts_fails_once_and_empties_the_record(self):
        self.assertEqual(base.NETWORK_ATTEMPTS, [])
        base.check_network_attempts()
        base.NETWORK_ATTEMPTS.append("connect 192.0.2.1")
        try:
            with self.assertRaises(AssertionError):
                base.check_network_attempts()
            self.assertEqual(base.NETWORK_ATTEMPTS, [])
        finally:
            base.NETWORK_ATTEMPTS.clear()

    def test_a_forbidden_call_hidden_by_the_app_is_still_detected(self):
        record = base.NETWORK_ATTEMPTS
        try:
            try:
                fake_transport_request()
            except Exception:  # noqa: S110 — simula código de la app que oculta el error
                pass
            with self.assertRaises(AssertionError):
                base.check_network_attempts()
        finally:
            record.clear()

    def test_teardown_fails_a_test_whose_attempt_was_swallowed(self):
        record = base.NETWORK_ATTEMPTS

        class HiddenAttempt(unittest.TestCase):
            setUp = base.HardeningTests.setUp
            tearDown = base.HardeningTests.tearDown

            def test_hidden(self):
                try:
                    fake_transport_request()
                except Exception:  # noqa: S110 — la app oculta el error de la guardia
                    pass

        result = unittest.TestResult()
        try:
            HiddenAttempt("test_hidden").run(result)
        finally:
            record.clear()
        self.assertEqual(len(result.failures), 1)
        self.assertEqual(result.errors, [])

    def test_cold_import_removes_both_fake_keys_without_opening_a_socket(self):
        tests = Path(__file__).resolve().parent
        # Un proceso fresco reproduce la importación de test_hardening que hace discover.
        # El hook impide que un sondeo de dependencias abra un socket, incluso en loopback.
        source = """
import os
import sys

attempts = []
def record(event, args):
    if event in ('socket.__new__', 'socket.getaddrinfo', 'socket.gethostbyname'):
        attempts.append(event)
        raise AssertionError(event)

sys.addaudithook(record)
sys.path[:0] = sys.argv[1:]
import test_hardening
assert not attempts, attempts
assert 'GEMINI_API_KEY' not in os.environ and 'GOOGLE_API_KEY' not in os.environ
"""
        env = dict(
            os.environ, GEMINI_API_KEY="clave-ficticia-123", GOOGLE_API_KEY="clave-ficticia-456"
        )
        result = subprocess.run(
            [sys.executable, "-c", source, str(tests), str(tests.parent)],
            env=env,
            cwd=self.root,
            capture_output=True,
            timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))

    def test_runner_detects_incomplete_delivery_and_swallowed_suite_level_attempts(self):
        checkout = self.root / "checkout"
        tests = checkout / "tests"
        tests.mkdir(parents=True)
        runner = tests / "run_expected.py"
        shutil.copyfile(Path(__file__).with_name(runner.name), runner)
        (checkout / "paquete_del_checkout.py").write_text("VALUE = 33", encoding="utf-8")
        (tests / "auxiliar.py").write_text("VALUE = 33", encoding="utf-8")
        (tests / "test_hardening.py").write_text("NETWORK_ATTEMPTS = []", encoding="utf-8")
        test_code = (
            "import unittest, auxiliar, paquete_del_checkout, test_hardening\n"
            "class Ejemplo(unittest.TestCase):\n"
            "    def test_checkout(self):\n"
            "        self.assertEqual(auxiliar.VALUE, paquete_del_checkout.VALUE)\n"
        )
        (tests / "test_bueno.py").write_text(test_code, encoding="utf-8")
        (tests / "test_vacio.py").write_text("import unittest\n", encoding="utf-8")
        (tests / "test_roto.py").write_text("raise RuntimeError('prueba')", encoding="utf-8")
        (tests / "test_intento.py").write_text(
            test_code + "        test_hardening.NETWORK_ATTEMPTS.append('http simulado')\n",
            encoding="utf-8",
        )
        for module, code, message in (
            ("test_bueno", 0, "OK"),
            ("test_inexistente", 1, "test_inexistente"),
            ("test_roto", 1, "test_roto"),
            ("test_vacio", 1, "test_vacio"),
            ("test_intento", 1, "http simulado"),
        ):
            with self.subTest(module=module):
                result = subprocess.run(
                    [sys.executable, "-I", str(runner), module],
                    cwd=self.root,
                    capture_output=True,
                    timeout=20,
                )
                output = (result.stdout + result.stderr).decode(errors="replace")
                self.assertEqual(result.returncode, code, output)
                self.assertIn(message, output)
                self.assertNotIn("UnicodeEncodeError", output)


if __name__ == "__main__":
    unittest.main()
