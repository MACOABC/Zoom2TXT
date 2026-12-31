"""Renueva constraints.txt con las versiones instaladas en este entorno.

Anota solo lo que instalan por su cuenta las librerías de requirements*.txt: las que la app pide
directamente ya tienen ahí su versión. Conviene correrlo en un entorno recién creado."""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HEADER = (
    "# Versiones exactas de lo que instalan por su cuenta las librerías de requirements*.txt.\n"
    "# Se renueva con: python scripts/freeze.py\n"
)


def project(line: str) -> str:
    """Nombre normalizado de la librería de una línea «nombre==versión»."""
    return re.sub(r"[-_.]+", "-", line.split("==")[0]).strip().lower()


def main() -> None:
    direct = {
        project(line)
        for file in ROOT.glob("requirements*.txt")
        for line in file.read_text(encoding="utf-8").splitlines()
        if "==" in line
    }
    listed = subprocess.run(
        [sys.executable, "-m", "pip", "freeze"], check=True, capture_output=True, text=True
    )
    indirect = [line for line in listed.stdout.splitlines() if project(line) not in direct]
    text = HEADER + "\n".join(sorted(indirect, key=project)) + "\n"
    (ROOT / "constraints.txt").write_text(text, encoding="utf-8", newline="\n")
    print(f"constraints.txt: {len(indirect)} versiones fijadas.")


if __name__ == "__main__":
    main()
