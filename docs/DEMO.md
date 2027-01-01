# La demostración

Es la app de verdad con tres cursos inventados. Sirve para mostrarla, revisar un cambio o tomar capturas sin una cuenta universitaria.

```powershell
.\.venv\Scripts\python.exe main.py --demo
```

Con el ejecutable: `Zoom2TXT-Gemini.exe --demo`.

## Qué se puede hacer

- Ver el ciclo completo en Inicio, con la agenda de tareas y exámenes.
- Transcribir clases en la cola, que avanza como la real.
- Leer una clase con su ficha y buscar en todas.
- Preguntarle al asistente y abrir la frase que cita. Las respuestas están escritas de antemano.
- Practicar con tarjetas y un simulacro.

Manual, Material, Estado y Ajustes quedan apagadas: necesitan cuentas o archivos reales.

## Lo que garantiza

- Trabaja en una carpeta temporal nueva que se borra al cerrar. No puede ver los datos reales.
- No se conecta a Blackboard, Zoom ni Google. Solo se simula lo que saldría a Internet; la ventana, la cola, la biblioteca y el buscador son los de siempre.

## Renovar las imágenes del repositorio

```powershell
.\.venv\Scripts\python.exe scripts\capture_demo.py
```

Recorre la demostración y vuelve a crear las imágenes de `docs/images/`. Conviene correrlo después de un cambio visible o de versión, y mirar el resultado antes de subirlo.
