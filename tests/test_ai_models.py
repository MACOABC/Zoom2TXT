"""Qué modelo responde cada tarea y qué pasa cuando uno falla."""

from __future__ import annotations

import unittest
from types import SimpleNamespace as NS

import test_hardening as base
from assistant_fixtures import KEY, AssistantTestCase

from zoom2txt import config
from zoom2txt.ai_gateway import (
    AIAuthError,
    GeminiGateway,
    RateLimitExceededError,
    parse_json_payload,
)
from zoom2txt.ai_models import (
    AUTO_MODEL,
    ModelRouter,
    describe,
    is_valid_model_id,
    model_label,
)
from zoom2txt.google_errors import classify_error
from zoom2txt.storage import StateStore


class ModelRoutingTests(unittest.TestCase):
    setUp = base.HardeningTests.setUp
    tearDown = base.HardeningTests.tearDown

    def router(self, now=1_800_000_000.0):
        self.clock = [now]
        return ModelRouter(StateStore(self.s), clock=lambda: self.clock[0])

    def test_error_classification(self):
        cases = {
            "429 RESOURCE_EXHAUSTED. Please retry in 21.2s": ("rate_minute", 21.2),
            "429 quota GenerateRequestsPerDayPerProjectPerModel-FreeTier": ("rate_day", 30),
            "404 NOT_FOUND models/gemini-9 is not found": ("missing", 30),
            "400 API key not valid. Please pass a valid API key.": ("auth", 30),
            "503 UNAVAILABLE The model is overloaded": ("overloaded", 30),
            "400 INVALID_ARGUMENT response_json_schema unsupported": ("bad_request", 30),
            "getaddrinfo failed": ("network", 30),
        }
        for message, (kind, retry) in cases.items():
            info = classify_error(RuntimeError(message))
            self.assertEqual(info.kind, kind, message)
            if kind == "rate_minute":
                self.assertEqual(info.retry_after, retry)

    def test_auto_routes_by_task_and_skips_exhausted_models(self):
        router = self.router()
        chat = router.chain(AUTO_MODEL, "chat")
        deep = router.chain(AUTO_MODEL, "deep")
        self.assertEqual(describe(chat[0]).tier, "lite")
        self.assertEqual(describe(deep[0]).tier, "flash")
        self.assertEqual(set(chat), set(deep))
        router.note_error(deep[0], classify_error(RuntimeError("429 quota PerDay exhausted")))
        self.assertNotIn(deep[0], router.chain(AUTO_MODEL, "deep")[:-1])
        self.assertIn(deep[0], router.exhausted_today())
        # Otra instancia (otro arranque) recuerda el agotamiento hasta medianoche del Pacífico.
        again = ModelRouter(StateStore(self.s), clock=lambda: self.clock[0])
        self.assertFalse(again.is_usable(deep[0]))
        self.clock[0] += 26 * 3600
        self.assertTrue(again.is_usable(deep[0]))

    def test_minute_cooldown_and_explicit_choice(self):
        router = self.router()
        model = "gemini-3.8-flash"
        router.note_error(model, classify_error(RuntimeError("429 RESOURCE_EXHAUSTED retry in 30s")))
        self.assertFalse(router.is_usable(model))
        self.assertEqual(router.chain(model, "chat")[0], model)  # elegido a mano: se intenta
        self.assertNotEqual(router.chain(AUTO_MODEL, "deep")[0], model)
        self.clock[0] += 31
        self.assertTrue(router.is_usable(model))

    def test_discovery_filters_non_text_models_and_tracks_usage(self):
        router = self.router()
        listing = [
            NS(name="models/gemini-3.8-flash", supported_actions=["generateContent"]),
            NS(name="models/gemini-5.1-flash", supported_actions=["generateContent"]),
            NS(name="models/gemini-3.8-flash-tts", supported_actions=["generateContent"]),
            NS(name="models/gemini-embedding-001", supported_actions=["embedContent"]),
            NS(name="models/gemini-3.5-flash-lite", supported_actions=["generateContent"]),
            NS(name="models/gemini-3.5-flash-lite-001", supported_actions=["generateContent"]),
            NS(name="models/imagen-4", supported_actions=["predict"]),
        ]
        client = NS(models=NS(list=lambda: listing))
        found = router.refresh(client)
        self.assertEqual(
            set(found), {"gemini-3.8-flash", "gemini-5.1-flash", "gemini-3.5-flash-lite"}
        )
        ids = [info.id for info in router.available()]
        self.assertEqual(ids[:2], ["gemini-3.5-flash-lite", "gemini-3.8-flash"])
        self.assertIn("gemini-5.1-flash", ids)  # un modelo nuevo aparece sin actualizar la app
        self.assertNotIn("gemini-3.6-flash", ids)
        self.assertTrue(router.discovery_is_fresh())
        router.note_success("gemini-3.8-flash", 100, 20)
        router.note_success("gemini-3.8-flash", 50, 10)
        usage = router.usage_today()["gemini-3.8-flash"]
        self.assertEqual((usage["requests"], usage["input_tokens"]), (2, 150))
        self.assertIn("3.8 Flash 2", router.usage_summary())

    def test_model_ids_and_retired_preferences(self):
        self.assertTrue(is_valid_model_id("auto"))
        self.assertTrue(is_valid_model_id("gemini-4-hydrogen"))
        self.assertFalse(is_valid_model_id("gpt-9"))
        self.assertFalse(is_valid_model_id("gemini-3;drop"))
        self.assertEqual(model_label("auto"), "Automático")
        self.assertEqual(describe("gemini-9.9-flash-lite").tier, "lite")
        self.s.blackboard_url = "https://campus.example.edu"
        self.s.gemini_model = "gemini-3.5-flash"  # retirado por Google en 2026
        self.s.ai_grounding = "tutor"
        self.s.save()
        loaded = config.Settings.load()
        self.assertEqual(loaded.gemini_model, AUTO_MODEL)
        self.assertEqual(loaded.ai_grounding, "tutor")


class GatewayTests(AssistantTestCase):
    def gateway(self):
        return GeminiGateway(lambda: KEY, ModelRouter(StateStore(self.s)))

    def test_json_payload_extraction(self):
        self.assertEqual(parse_json_payload('{"a": 1}'), {"a": 1})
        self.assertEqual(parse_json_payload('```json\n{"a": [1, 2]}\n```'), {"a": [1, 2]})
        self.assertEqual(parse_json_payload('Claro:\n[{"x": 1}]\nListo.'), [{"x": 1}])
        with self.assertRaises(ValueError):
            parse_json_payload("sin datos")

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
        gateway = self.gateway()
        result = gateway.generate(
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
        self.assertEqual(gateway.router.usage_today()[result.model]["requests"], 1)

    def test_schema_rejection_retries_without_schema_on_same_model(self):
        configs = []

        def generate(*, model, contents, config):
            configs.append((model, config.response_json_schema))
            if config.response_json_schema is not None:
                raise RuntimeError("400 INVALID_ARGUMENT: response_json_schema is not supported")
            return NS(text='{"cards": []}')

        self.client.models.generate_content.side_effect = generate
        payload, result = self.gateway().generate_json(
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
        with self.assertRaises(AIAuthError) as ctx:
            self.gateway().generate(system="s", contents="c")
        self.assertEqual(self.client.models.generate_content.call_count, 1)
        self.assertIn("aistudio.google.com/apikey", str(ctx.exception))
        self.assertNotIn(KEY, str(ctx.exception))

    def test_daily_quota_everywhere_is_reported_as_daily(self):
        self.client.models.generate_content.side_effect = RuntimeError(
            "429 RESOURCE_EXHAUSTED quota GenerateRequestsPerDayPerProjectPerModel-FreeTier"
        )
        gateway = self.gateway()
        with self.assertRaises(RateLimitExceededError) as ctx:
            gateway.generate(system="s", contents="c")
        self.assertTrue(ctx.exception.daily)
        self.assertGreaterEqual(len(gateway.router.exhausted_today()), 3)

    def test_missing_key_is_an_auth_error(self):
        gateway = GeminiGateway(lambda: "", ModelRouter(StateStore(self.s)))
        with self.assertRaises(AIAuthError):
            gateway.generate(system="s", contents="c")


if __name__ == "__main__":
    unittest.main()
