"""T12 · Plazos del SDK y presupuesto total de la prueba de conexión."""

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
