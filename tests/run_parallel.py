"""Corre toda la suite en varios procesos y termina en menos de un minuto.

    python tests/run_parallel.py                     # todo
    python tests/run_parallel.py test_evolution      # solo esos módulos
    python tests/run_parallel.py -j 4                # con menos procesos
    python tests/run_parallel.py --timeout 40        # corta antes lo que se quede esperando

Cada módulo (o cada clase, en los módulos grandes) corre en su propio proceso y con
su propia carpeta de datos: ninguno depende de otro ni toca los datos reales de la
aplicación. Falla si un grupo no termina (muestra en qué línea se quedó), no tiene casos,
deja alguno fuera o intenta usar la red."""

from __future__ import annotations

import argparse
import ast
import faulthandler
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

TESTS = Path(__file__).resolve().parent
ROOT = TESTS.parent
TIMEOUT_SECONDS = 240
SPLIT_FROM = 20  # con menos casos, separar por clase cuesta más de lo que ahorra


def test_classes(module: str) -> dict[str, int]:
    """Clases de prueba escritas en el módulo y cuántos casos propios tiene cada una."""
    tree = ast.parse((TESTS / f"{module}.py").read_text(encoding="utf-8"))
    found = {}
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            own = [
                n for n in node.body if isinstance(n, ast.FunctionDef) and n.name.startswith("test")
            ]
            if own:
                found[node.name] = len(own)
    return found


def run(target: str, limit: int) -> tuple[str, int, int, int, float, str]:
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="zoom2txt-tests-", ignore_cleanup_errors=True) as data:
        env = dict(
            os.environ,
            QT_QPA_PLATFORM="offscreen",
            ZOOM2TXT_DATA_DIR=data,
            PYTHONIOENCODING="utf-8",
            PYTHONPATH=os.pathsep.join((str(ROOT), str(TESTS))),
        )
        try:
            done = subprocess.run(  # noqa: S603 — el propio intérprete
                [
                    sys.executable, str(Path(__file__).resolve()),
                    "--one", target, "--timeout", str(limit),
                ],
                cwd=ROOT, env=env, capture_output=True, encoding="utf-8", errors="replace",
                timeout=limit + 20,
            )  # fmt: skip
            code, output = done.returncode, done.stdout + done.stderr
        except subprocess.TimeoutExpired:
            code, output = 124, f"No terminó en {limit + 20} s."
    ran = re.search(r"Ran (\d+) test", output)
    skipped = re.search(r"skipped=(\d+)", output)
    return (
        target, code, int(ran.group(1)) if ran else 0, int(skipped.group(1)) if skipped else 0,
        time.monotonic() - started, output,
    )  # fmt: skip


def run_one(target: str, limit: int) -> int:
    """Corre un grupo en este proceso; falla también si alguna prueba intentó usar la red."""
    faulthandler.dump_traceback_later(limit, exit=True)
    result = unittest.main(module=None, argv=["unittest", "-q", target], exit=False).result
    attempts = getattr(sys.modules.get("test_hardening"), "NETWORK_ATTEMPTS", ())
    if attempts:
        print("Una prueba intentó usar la red: " + ", ".join(attempts), file=sys.stderr)
    return 0 if result.wasSuccessful() and not attempts else 1


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    parser.add_argument("modules", nargs="*", help="módulos concretos (por defecto, todos)")
    parser.add_argument("-j", "--jobs", type=int, default=max(1, min(7, (os.cpu_count() or 2) - 1)))
    parser.add_argument("--timeout", type=int, default=TIMEOUT_SECONDS, help="segundos por grupo")
    parser.add_argument("--one", help=argparse.SUPPRESS)
    options = parser.parse_args()
    if options.one:
        return run_one(options.one, options.timeout)

    modules = options.modules or sorted(p.stem for p in TESTS.glob("test_*.py"))
    absent = [name for name in modules if not (TESTS / f"{name}.py").is_file()]
    if absent:
        print("No existe " + ", ".join(f"tests/{name}.py" for name in absent))
        return 1
    expected: dict[str, int] = {}
    for module in modules:
        classes = test_classes(module)
        if sum(classes.values()) >= SPLIT_FROM:
            expected.update({f"{module}.{name}": count for name, count in classes.items()})
        else:
            expected[module] = sum(classes.values())
    started = time.monotonic()
    total = skipped = 0
    broken: list[str] = []
    slowest: list[tuple[float, str]] = []
    with ThreadPoolExecutor(options.jobs) as pool:
        targets = sorted(expected, key=lambda t: -expected[t])
        for future in as_completed([pool.submit(run, t, options.timeout) for t in targets]):
            target, code, ran, omitted, seconds, output = future.result()
            total += ran
            skipped += omitted
            slowest.append((round(seconds, 1), target))
            if code or ran < max(1, expected[target]):
                broken.append(target)
                print(f"--- FALLA {target} (código {code}, {ran} casos)\n{output[-4000:]}\n")
    print("Más lentas: " + ", ".join(f"{name} {sec} s" for sec, name in sorted(slowest, reverse=True)[:4]))
    print(
        f"{total} pruebas · {skipped} omitidas · {len(broken)} grupos con fallas · "
        f"{time.monotonic() - started:.0f} s con {options.jobs} procesos"
    )
    return 1 if broken or not total else 0


if __name__ == "__main__":
    raise SystemExit(main())
