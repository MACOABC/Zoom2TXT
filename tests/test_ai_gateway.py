"""Los pedidos a Gemini: plazos, cambio de modelo y errores que se entienden."""

import threading
import time
import unittest
from contextlib import contextmanager
from types import SimpleNamespace as NS
from unittest.mock import MagicMock, patch

import test_hardening as base
from assistant_fixtures import KEY, AssistantTestCase

from zoom2txt import ai_gateway as gateway
from zoom2txt.ai_models import ModelRouter
from zoom2txt.storage import StateStore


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
            return [NS(name="models/gemini-2.5-flash-lite")]

        def generate(config=None, **kwargs):
            request("generar", config)
            return NS(text="OK")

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
        result, client = self.answer(ConnectionError("connection refused"), NS(text="no"))
        self.assertIsInstance(result, gateway.AIUnavailableError)
        self.assertIn("Internet", str(result))
        self.assertEqual(client.models.generate_content.call_count, 1)

    def test_an_overloaded_or_missing_model_gives_way_to_the_next(self):
        result, client = self.answer(
            RuntimeError("503 UNAVAILABLE"), RuntimeError("404 NOT_FOUND"), NS(text="listo")
        )
        self.assertEqual(result.text, "listo")
        self.assertEqual(client.models.generate_content.call_count, 3)


class RequestTests(AssistantTestCase):
    def ready(self, key=KEY):
        return gateway.GeminiGateway(lambda: key, ModelRouter(StateStore(self.s)))

    def test_json_payload_extraction(self):
        self.assertEqual(gateway.parse_json_payload('{"a": 1}'), {"a": 1})
        self.assertEqual(gateway.parse_json_payload('```json\n{"a": [1, 2]}\n```'), {"a": [1, 2]})
        self.assertEqual(gateway.parse_json_payload('Claro:\n[{"x": 1}]\nListo.'), [{"x": 1}])
        with self.assertRaises(ValueError):
            gateway.parse_json_payload("sin datos")

    def test_stream_restarts_cleanly_when_model_fails_midway(self):
        calls, pieces, resets = [], [], []

        def stream(*, model, contents, config):
            calls.append(model)
            if len(calls) == 1:
                yield NS(text="parcial ")
                raise RuntimeError("503 UNAVAILABLE overloaded")
            yield NS(text="respuesta ")
            yield NS(
                text="completa",
                usage_metadata=NS(prompt_token_count=40, candidates_token_count=6),
            )

        self.client.models.generate_content_stream.side_effect = stream
        client = self.ready()
        result = client.generate(
            system="s",
            contents="c",
            preferred="gemini-3.8-flash",
            on_chunk=pieces.append,
            on_reset=lambda: resets.append(1),
        )
        self.assertEqual(result.text, "respuesta completa")
        self.assertEqual(calls[0], "gemini-3.8-flash")
        self.assertEqual(result.fallback_from, "gemini-3.8-flash")
        self.assertEqual((result.input_tokens, result.output_tokens), (40, 6))
        self.assertEqual(resets, [1])
        self.assertEqual(pieces, ["parcial ", "respuesta ", "completa"])
        self.assertEqual(client.router.usage_today()[result.model]["requests"], 1)

    def test_schema_rejection_retries_without_schema_on_same_model(self):
        configs = []

        def generate(*, model, contents, config):
            configs.append((model, config.response_json_schema))
            if config.response_json_schema is not None:
                raise RuntimeError("400 INVALID_ARGUMENT: response_json_schema is not supported")
            return NS(text='{"cards": []}')

        self.client.models.generate_content.side_effect = generate
        payload, result = self.ready().generate_json(
            system="s", contents="c", json_schema={"type": "object"}
        )
        self.assertEqual(payload, {"cards": []})
        self.assertEqual(len(configs), 2)
        self.assertEqual(configs[0][0], configs[1][0])
        self.assertIsNone(configs[1][1])

    def test_invalid_key_stops_immediately_with_clear_message(self):
        self.client.models.generate_content.side_effect = RuntimeError(
            "400 INVALID_ARGUMENT API key not valid. Please pass a valid API key."
        )
        with self.assertRaises(gateway.AIAuthError) as ctx:
            self.ready().generate(system="s", contents="c")
        self.assertEqual(self.client.models.generate_content.call_count, 1)
        self.assertIn("aistudio.google.com/apikey", str(ctx.exception))
        self.assertNotIn(KEY, str(ctx.exception))

    def test_daily_quota_everywhere_is_reported_as_daily(self):
        self.client.models.generate_content.side_effect = RuntimeError(
            "429 RESOURCE_EXHAUSTED quota GenerateRequestsPerDayPerProjectPerModel-FreeTier"
        )
        client = self.ready()
        with self.assertRaises(gateway.RateLimitExceededError) as ctx:
            client.generate(system="s", contents="c")
        self.assertTrue(ctx.exception.daily)
        self.assertFalse(any(map(client.router.is_usable, client.router.chain())))

    def test_missing_key_is_an_auth_error(self):
        with self.assertRaises(gateway.AIAuthError):
            self.ready(key="").generate(system="s", contents="c")


if __name__ == "__main__":
    unittest.main()
