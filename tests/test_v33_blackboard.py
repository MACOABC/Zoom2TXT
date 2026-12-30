"""T11 · La paginación y la sesión restaurada se limitan al campus."""

import unittest
from unittest.mock import Mock, patch

import test_hardening as base

from zoom2txt.blackboard import client as bc
from zoom2txt.security import write_private_json

CAMPUS = "https://campus.example.invalid"


def page(results=(), next_page=None, status=200, location=None):
    response = Mock(
        status_code=status,
        headers={"Location": location} if location else {},
        url=CAMPUS + "/segunda",
    )
    response.json.return_value = {
        "results": list(results),
        "paging": {"nextPage": next_page} if next_page else {},
    }
    response.is_redirect = location is not None
    return response


def listings(client):
    return {
        "cursos": client.get_current_courses,
        "contenidos": lambda: client._all_contents("curso"),
        "adjuntos": lambda: client._content_attachments("curso", {"id": "elemento"}),
    }


class BlackboardOriginTests(unittest.TestCase):
    setUp = base.HardeningTests.setUp
    tearDown = base.HardeningTests.tearDown

    def client(self):
        with patch.object(bc, "BB_COOKIES_FILE", self.root / "cookies-prueba.json"):
            client = bc.BlackboardClient(CAMPUS)
        self.addCleanup(client.session.close)
        return client

    def test_rejects_invalid_next_page_before_request(self):
        client = self.client()
        for kind, fetch in listings(client).items():
            for url in (
                "http://campus.example.invalid/pagina",
                "https://example.invalid/pagina",
                "https://" + "usuario:clave" + chr(64) + "campus.example.invalid/pagina",
                CAMPUS + ":8443/pagina",
            ):
                with self.subTest(kind=kind, url=url):
                    with patch.object(
                        client.session, "get", side_effect=[page(next_page=url), page()]
                    ) as get:
                        with self.assertRaises(bc.BlackboardError):
                            fetch()
                    self.assertEqual(get.call_count, 1)
                    self.assertNotIn(url, [call.args[0] for call in get.call_args_list])

    def test_relative_page_and_explicit_default_port_are_same_origin(self):
        client = self.client()
        for kind, fetch in listings(client).items():
            for url in ("/pagina", "https://CAMPUS.example.invalid:443/pagina"):
                with self.subTest(kind=kind, url=url):
                    with patch.object(
                        client.session, "get", side_effect=[page(next_page=url), page()]
                    ) as get:
                        self.assertEqual(fetch(), [])
                    self.assertEqual(get.call_count, 2)
                    self.assertTrue(get.call_args.args[0].endswith("/pagina"))

    def test_cross_origin_redirect_is_rejected_before_following(self):
        client = self.client()
        other = "https://example.invalid/otra"
        for kind, fetch in listings(client).items():
            with self.subTest(kind=kind):
                contacted = []

                def get(url, contacted=contacted, **options):
                    contacted.append(url)
                    if len(contacted) == 1:
                        return page(next_page="/segunda")
                    if url == CAMPUS + "/segunda":
                        if options.get("allow_redirects", True):
                            # Reproduce el comportamiento normal de requests, sin usar un transporte.
                            contacted.append(other)
                            return page()
                        return page(status=302, location=other)
                    return page()

                with patch.object(client.session, "get", side_effect=get):
                    with self.assertRaises(bc.BlackboardError):
                        fetch()
                self.assertEqual(contacted[1:], [CAMPUS + "/segunda"])

    def test_restored_legacy_and_current_cookies_are_scoped_to_campus(self):
        cookies = [
            {"name": "local", "value": "uno"},
            {"name": "campus", "value": "dos", "domain": "campus.example.invalid"},
            {"name": "ajena", "value": "tres", "domain": "otro.invalid"},
            {"name": "amplia", "value": "cuatro", "domain": ".example.invalid"},
        ]
        for saved in (cookies, {"base": CAMPUS, "cookies": cookies}):
            with self.subTest(classic=isinstance(saved, list)):
                write_private_json(self.root / "cookies-prueba.json", saved)
                jar = {cookie.name: cookie for cookie in self.client().session.cookies}
                self.assertEqual(jar["local"].domain.lstrip("."), "campus.example.invalid")
                self.assertEqual(jar["campus"].value, "dos")
                self.assertNotIn("ajena", jar)
                # Se puede descartar la cookie amplia o estrecharla al campus.
                if "amplia" in jar:
                    self.assertEqual(jar["amplia"].domain.lstrip("."), "campus.example.invalid")
