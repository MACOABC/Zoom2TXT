"""Ejecuta los módulos de prueba esperados y falla si alguno falta o no tiene casos.

Uso (desde la raíz del repositorio):

    python tests/run_expected.py test_v33_guard [test_v33_redact ...]
    python tests/run_expected.py --legacy      # la suite previa a 3.3.0
    python tests/run_expected.py --all         # los 25 módulos test_v33_

Este archivo es un ayudante, no un módulo de prueba: no importa zoom2txt por su
cuenta. Añade la carpeta ``tests`` y la raíz del proyecto a ``sys.path`` para que
funcione también en un checkout sin instalación editable.
"""

from __future__ import annotations

import importlib
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

TESTS_DIR = Path(__file__).resolve().parent
ROOT_DIR = TESTS_DIR.parent

V33_MODULES = (
    "test_v33_guard",
    "test_v33_redact",
    "test_v33_config",
    "test_v33_quota",
    "test_v33_transcriber",
    "test_v33_sparse",
    "test_v33_cache",
    "test_v33_marks",
    "test_v33_rag_marks",
    "test_v33_pipeline",
    "test_v33_data_privacy",
    "test_v33_download",
    "test_v33_blackboard",
    "test_v33_gateway",
    "test_v33_queue",
    "test_v33_views",
    "test_v33_settings_dialog",
    "test_v33_autoresume",
    "test_v33_local_close",
    "test_v33_main_window",
    "test_v33_health_demo",
    "test_v33_sync_contract",
    "test_v33_docs",
    "test_v33_version",
    "test_v33_notebooklm",
)
LEGACY_PATTERN = "test_[!v]*.py"


def _prepare_path() -> None:
    for folder in (str(ROOT_DIR), str(TESTS_DIR)):
        if folder in sys.path:
            sys.path.remove(folder)
    # La carpeta tests queda primero: los módulos se importan por su nombre.
    sys.path.insert(0, str(ROOT_DIR))
    sys.path.insert(0, str(TESTS_DIR))


def _module_name(raw: str) -> str:
    name = raw.replace("\\", "/").rsplit("/", 1)[-1]
    return name[:-3] if name.endswith(".py") else name


def _load_module(name: str, loader: unittest.TestLoader) -> unittest.TestSuite:
    if not (TESTS_DIR / f"{name}.py").is_file():
        raise SystemExit(f"[ERROR] Falta el módulo de pruebas tests/{name}.py.")
    try:
        # requests carga urllib3, que sondea IPv6 abriendo un puerto local al importarse.
        # Los casos de IPv6 siguen usando AF_INET6 y el transporte simulado.
        with patch("socket.has_ipv6", False):
            module = importlib.import_module(name)
    except Exception as exc:  # noqa: BLE001 — se informa y se falla
        raise SystemExit(
            f"[ERROR] No se pudo importar tests/{name}.py: {type(exc).__name__}: {exc}"
        ) from exc
    suite = loader.loadTestsFromModule(module)
    if suite.countTestCases() == 0:
        raise SystemExit(f"[ERROR] El módulo tests/{name}.py no tiene casos de prueba.")
    return suite


def _network_attempts() -> list:
    """Intentos de red que quedaron registrados por la guardia de test_hardening.

    Solo se consulta si el módulo ya se cargó durante la ejecución."""
    hardening = sys.modules.get("test_hardening")
    attempts = getattr(hardening, "NETWORK_ATTEMPTS", None)
    return list(attempts) if attempts else []


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__)
        return 2
    _prepare_path()
    loader = unittest.TestLoader()
    suite = unittest.TestSuite()
    names: list[str] = []
    legacy = False
    for raw in argv:
        if raw == "--legacy":
            legacy = True
        elif raw == "--all":
            names.extend(V33_MODULES)
        elif raw.startswith("-"):
            print(f"[ERROR] Opción desconocida: {raw}")
            return 2
        else:
            names.append(_module_name(raw))
    seen: set[str] = set()
    try:
        if legacy:
            with patch("socket.has_ipv6", False):
                discovered = loader.discover(
                    str(TESTS_DIR), pattern=LEGACY_PATTERN, top_level_dir=str(TESTS_DIR)
                )
            if discovered.countTestCases() == 0:
                print("[ERROR] La suite previa a 3.3.0 no tiene casos de prueba.")
                return 1
            suite.addTests(discovered)
        for name in names:
            if name in seen:
                continue
            seen.add(name)
            suite.addTests(_load_module(name, loader))
    except SystemExit as exc:
        print(exc)
        return 1
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    leftovers = _network_attempts()
    if leftovers:
        print(
            "[ERROR] Quedaron intentos de red registrados al terminar la suite: "
            + ", ".join(leftovers)
        )
        return 1
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
