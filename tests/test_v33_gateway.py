"""T12 · Plazos del SDK y presupuesto total de la prueba de conexión."""

import threading
import time
import unittest
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import test_hardening as base

from zoom2txt import ai_gateway as gateway
from zoom2txt.ai_models import ModelRouter
from zoom2txt.storage import StateStore

KEY = "clave-ficticia-123"


class ProbeService:
    """Registra los tiempos de cada petición como los vería el transporte."""

    def __init__(self, duration=0):
        self.elapsed = 0.0
        self.duration = duration
        self.requests = []

    def monotonic(self):
        return 100.0 + self.elapsed

    def client(self, api_key, http_options=None, **kwargs):
        def request(operation, config):
            options = (
                config.get("http_options")
                if isinstance(config, dict)
                else getattr(config, "http_options", None)
            )
            options = options or http_options
            timeout = (
                options.get("timeout")
                if isinstance(options, dict)
                else getattr(options, "timeout", None)
            )
            self.requests.append((operation, timeout))
            if timeout is not None and self.duration * 1000 > timeout:
                self.elapsed += timeout / 1000
                raise TimeoutError("Tiempo simulado agotado")
            self.elapsed += self.duration

        def list_models(config=None, **kwargs):
            request("listar", config)
            return [SimpleNamespace(name="models/gemini-2.5-flash-lite")]

        def generate(config=None, **kwargs):
            request("generar", config)
            return SimpleNamespace(text="OK")

        client = MagicMock()
        client.models.list.side_effect = list_models
        client.models.generate_content.side_effect = generate
        client.__enter__.return_value = client
        return client

    @contextmanager
    def connected(self):
        with (
            patch("google.genai.Client", side_effect=self.client),
            patch.object(gateway, "time", wraps=time, create=True) as gateway_time,
            patch.object(gateway, "monotonic", self.monotonic, create=True),
        ):
            gateway_time.monotonic.side_effect = self.monotonic
            yield


class GatewayTimeoutTests(unittest.TestCase):
    setUp = base.HardeningTests.setUp
    tearDown = base.HardeningTests.tearDown

    def gateway(self):
        return gateway.GeminiGateway(lambda: KEY, ModelRouter(StateStore(self.s)))

    def test_normal_client_has_five_minute_timeout_in_milliseconds(self):
        with patch("google.genai.Client") as sdk:
            self.assertIs(self.gateway().client(), sdk.return_value)
        self.assertEqual(sdk.call_args.kwargs["api_key"], KEY)
        self.assertEqual(sdk.call_args.kwargs["http_options"]["timeout"], 300_000)

    def test_catalog_and_connection_probe_use_thirty_seconds(self):
        service = ProbeService()
        client = self.gateway()
        with service.connected():
            self.assertEqual(client.refresh_models(), ["gemini-2.5-flash-lite"])
            self.assertEqual(service.requests, [("listar", 30_000)])
            service.requests.clear()
            ok, _ = client.test_connection()
        self.assertTrue(ok)
        self.assertIn("generar", [op for op, _ in service.requests])
        self.assertTrue(all(ms is not None and 0 < ms <= 30_000 for _, ms in service.requests))

    def test_two_slow_operations_share_one_probe_budget(self):
        service = ProbeService(duration=20)
        with service.connected():
            self.gateway().test_connection()
        self.assertEqual([op for op, _ in service.requests[:2]], ["listar", "generar"])
        self.assertLessEqual(service.elapsed, 30.0)
        self.assertTrue(all(ms is not None and ms > 0 for _, ms in service.requests))

    def test_a_connection_that_never_answers_is_cut(self):
        release = threading.Event()
        client = MagicMock()
        client.models.list.side_effect = lambda **_: release.wait(30) and []
        started = time.monotonic()
        try:
            with (
                patch("google.genai.Client", return_value=client),
                patch.object(gateway, "PROBE_TIMEOUT_MS", 300),
            ):
                ok, message = self.gateway().test_connection()
        finally:
            release.set()
            for thread in threading.enumerate():
                if thread.name == "espera":
                    thread.join(5)  # termina por detrás y guarda la lista de modelos
        self.assertFalse(ok)
        self.assertIn("tiempo de espera", message)
        self.assertLess(time.monotonic() - started, 5)

    def answer(self, *outcomes):
        client = MagicMock()
        client.models.generate_content.side_effect = outcomes
        with patch("google.genai.Client", return_value=client):
            try:
                return self.gateway().generate(system="s", contents="c"), client
            except gateway.AIError as exc:
                return exc, client

    def test_without_internet_only_one_model_is_tried(self):
        result, client = self.answer(ConnectionError("connection refused"), SimpleNamespace(text="no"))
        self.assertIsInstance(result, gateway.AIUnavailableError)
        self.assertIn("Internet", str(result))
        self.assertEqual(client.models.generate_content.call_count, 1)

    def test_an_overloaded_or_missing_model_gives_way_to_the_next(self):
        result, client = self.answer(
            RuntimeError("503 UNAVAILABLE"), RuntimeError("404 NOT_FOUND"), SimpleNamespace(text="listo")
        )
        self.assertEqual(result.text, "listo")
        self.assertEqual(client.models.generate_content.call_count, 3)
