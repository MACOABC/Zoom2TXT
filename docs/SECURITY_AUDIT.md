# Qué no entra en este repositorio

El repositorio es público y la app trabaja con clases, sesiones y claves reales. Nada de eso debe llegar aquí.

## Lo que queda fuera

- Videos, audios, subtítulos, transcripciones y material de cursos.
- La carpeta de datos del usuario: base, ajustes, registro, sesión y clave.
- Capturas de cuentas reales. Las imágenes salen de la demostración.
- Ejecutables, ZIP y carpetas de compilación.
- Nombres de personas, correos y la dirección de una universidad concreta. Los ejemplos usan dominios reservados, como `campus.example.invalid`.

## Lo que lo comprueba

| Control | Cuándo | Qué busca |
|---|---|---|
| `scripts/privacy_audit.py` | Antes de subir y en cada envío | Archivos prohibidos, rutas de perfiles de Windows, credenciales en direcciones, claves privadas, tokens, correos que no sean de ejemplo y direcciones concretas de Blackboard |
| Gitleaks | En cada envío | Secretos en todo el historial |
| `pip-audit` | En cada envío | Fallas conocidas en las librerías fijadas |
| Ruff, con las reglas `S` | En cada envío | Código inseguro |
| Dependabot | Cada mes | Versiones nuevas |

Los valores que parecen secretos dentro de una prueba son inventados y llevan `# gitleaks:allow`.

## Si algo se filtra

Borrar el archivo en otro commit no basta. Primero se revoca la clave o la contraseña, después se limpia el historial y se vuelve a revisar con Gitleaks.

## Revisiones anteriores

- [Auditoría de la versión 3.3.0](historial/AUDITORIA_3.3.0.md)
