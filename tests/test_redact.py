"""redact oculta tokens de Zoom, cookies, Authorization y firmas de URL;
la auditoría de privacidad bloquea los archivos locales con secretos."""

from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path

import test_hardening as base

from zoom2txt.security import redact

ROOT = Path(__file__).resolve().parents[1]


def load_privacy_audit():
    spec = importlib.util.spec_from_file_location(
        "privacy_audit", ROOT / "scripts" / "privacy_audit.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class RedactTests(unittest.TestCase):
    setUp = base.HardeningTests.setUp
    tearDown = base.HardeningTests.tearDown

    def assertHidden(self, text: str, *secrets: str) -> str:
        result = redact(text)
        for secret in secrets:
            self.assertNotIn(secret, result, f"{secret!r} sigue visible en {result!r}")
        return result

    def test_zoom_recording_tokens_and_passwords(self):
        self.assertHidden(
            "https://us06web.zoom.us/rec/play/AbC123_-tokenX?pwd=99887", "AbC123_-tokenX", "99887"
        )
        self.assertHidden(
            "Abriendo https://campus.zoom.us/rec/share/ShareTok_777abc?startTime=1 ahora",
            "ShareTok_777abc",
        )
        self.assertHidden(
            "descarga https://campus.zoom.us/rec/download/DlTok-888xyz listo", "DlTok-888xyz"
        )

    def test_zoom_links_are_hidden_in_every_form_they_take(self):
        self.assertHidden("https://campus.zoom.com/rec/share/TokenDeZoomCom?x=1", "TokenDeZoomCom")
        self.assertHidden(
            "https://campus.zoom.us/nws/recording/2.0/share/IdPrivado?recFileId=Archivo9&pageType=web",
            "IdPrivado",
            "Archivo9",
        )
        # Así lo escribe «requests» cuando falla la conexión: la ruta va sin el servidor.
        result = self.assertHidden(
            "HTTPSConnectionPool(host='campus.zoom.us', port=443): Max retries exceeded with url: "
            "/rec/play/TokenSuelto?pwd=abc99 (Caused by SSLError('certificado'))",
            "TokenSuelto",
            "abc99",
        )
        self.assertIn("certificado", result)

    def test_authorization_header_hides_scheme_and_secret(self):
        self.assertHidden("Authorization: Bearer eyJhbGciOi.SECRETO", "Bearer", "eyJhbGciOi", "SECRETO")
        self.assertHidden("authorization=Basic SECRETOBASICO", "Basic", "SECRETOBASICO")
        self.assertHidden("Authorization: Token TOKENOCULTO1", "TOKENOCULTO1")
        self.assertHidden("el servidor rechazó Bearer eyJhbGciOi.SECRETO", "eyJhbGciOi", "SECRETO")

    def test_both_kinds_of_google_keys_are_hidden(self):
        for prefix in ("AIza", "AQ."):
            secret = "ClaveFicticia" * 3
            self.assertHidden(f"clave {prefix}{secret} rechazada", secret)

    def test_session_cookies_are_hidden_entirely(self):
        self.assertHidden(
            "Cookie: BbRouter=expires:1,id:IDX777,signature:SIGX888; JSESSIONID=SESS555",
            "IDX777",
            "SIGX888",
            "SESS555",
        )
        result = self.assertHidden("texto BbRouter=expires:1,id:IDX778 fin", "IDX778")
        self.assertIn("texto", result)
        self.assertIn("fin", result)
        self.assertHidden("Set-Cookie: _zm_ssid=ZMS999; Path=/; Secure", "ZMS999")
        self.assertHidden("ERROR: fallo con Cookie: a=GALLETA1; b=GALLETA2", "GALLETA1", "GALLETA2")
        self.assertHidden("enviando _zm_page_auth=PAGE321 y zm_aid=AID654", "PAGE321", "AID654")

    def test_signed_url_parameters_are_hidden(self):
        self.assertHidden(
            "https://ssrweb.zoom.us/x.mp4?Policy=AAA&Signature=BBB&Key-Pair-Id=CCC&lti_scid=DDD&zak=EEE",
            "AAA",
            "BBB",
            "CCC",
            "DDD",
            "EEE",
        )
        self.assertHidden(
            "https://storage.example.invalid/f?X-Amz-Signature=VALUNO&X-Amz-Credential=VALDOS"
            "&X-Amz-Security-Token=VALTRES&X-Goog-Signature=VALCUATRO&sig=VALCINCO&tk=VALSEIS"
            "&_x_zm_rtaid=VALSIETE&_x_zm_rhtaid=VALOCHO",
            "VALUNO",
            "VALDOS",
            "VALTRES",
            "VALCUATRO",
            "VALCINCO",
            "VALSEIS",
            "VALSIETE",
            "VALOCHO",
        )

    def test_normal_progress_text_is_unchanged(self):
        for text in ("Tramo 03 (0:40:00): salida escaso", "Semana 5 · 22/09/2026"):
            with self.subTest(text=text):
                self.assertEqual(redact(text), text)

    def test_privacy_audit_blocks_local_secret_files(self):
        audit = load_privacy_audit()
        folder = self.root / "copia-publica"
        folder.mkdir()
        for name in ("gemini_key.json", "importado_de_zoom2txt.json", "actividad.log"):
            (folder / name).write_text("{}", encoding="utf-8")
        (folder / "notas.md").write_text("Texto sin secretos.\n", encoding="utf-8")
        reported = {finding["path"] for finding in audit.audit(folder)}
        for name in ("gemini_key.json", "importado_de_zoom2txt.json", "actividad.log"):
            self.assertIn(name, reported)
        self.assertNotIn("notas.md", reported)


if __name__ == "__main__":
    unittest.main()
