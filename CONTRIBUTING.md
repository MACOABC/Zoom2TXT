# Contribuir

Gracias por ayudar. [AGENTS.md](AGENTS.md) explica cómo está hecho el proyecto y cómo se trabaja en él; vale igual para personas y para IAs.

## Empezar

```powershell
powershell -ExecutionPolicy Bypass -File scripts\preparar.ps1
```

Trabaja con la demostración (`main.py --demo`) o con datos inventados.

## Antes de enviar un cambio

```powershell
.\.venv\Scripts\python.exe tests\run_parallel.py
.\.venv\Scripts\python.exe -m ruff check .
.\.venv\Scripts\python.exe scripts\privacy_audit.py
```

- Un cambio de comportamiento lleva una prueba que falle sin él.
- Ninguna prueba usa la red: las respuestas de Blackboard, Zoom y Google se simulan.
- No adjuntes registros sin revisar, capturas de cuentas reales, videos, transcripciones, cookies ni claves.

En el pull request cuenta qué problema resuelve, qué decidiste, cómo lo comprobaste y qué queda pendiente.
