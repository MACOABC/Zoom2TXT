# Estado del proyecto

Versión 3.5.0 · 31 de diciembre de 2026 · rama `edicion-gemini`

La app está completa y funciona de punta a punta. Esta versión rehízo el motor de transcripción, el asistente y la ventana. Falta verla trabajar con una universidad real antes de darla por estable.

## Retomarlo en otra PC

1. Instala [Git](https://git-scm.com), [Python 3.12](https://www.python.org/downloads/) y ffmpeg (`winget install --id Gyan.FFmpeg -e`).
2. Clona esta rama y prepara el entorno:

   ```powershell
   git clone --branch edicion-gemini https://github.com/MACOABC/Zoom2TXT.git
   cd Zoom2TXT
   powershell -ExecutionPolicy Bypass -File scripts\preparar.ps1
   ```

3. Mira la app con `.\.venv\Scripts\python.exe main.py --demo`.
4. Lee [AGENTS.md](../AGENTS.md): reglas, mapa del código y trampas conocidas.

Ni los datos del estudiante ni su clave están en el repositorio. En la otra PC, la app los pide otra vez. El historial se puede llevar con Ajustes → General → Exportar.

El ejecutable tampoco está: se arma con `scripts\compilar.ps1` y queda en `release\`.

## Lo que falta comprobar

| Qué | Por qué importa | Qué se hizo hasta ahora |
|---|---|---|
| Entrar a un Blackboard real con el diálogo nuevo | Cada universidad cambia su página de acceso | Probado con el navegador de verdad contra un campus inventado |
| Una clase real completa con el motor nuevo | El ruido de un salón no es el de una voz sintética | Probado con 46 minutos de audio sintético y con la suite |
| El paquete en una PC sin Python ni ffmpeg | Es lo que recibe un estudiante | El ejecutable se comprobó usando solo lo que trae su carpeta, en la PC de desarrollo |
| Subir a NotebookLM con los reintentos nuevos | Depende de un programa no oficial | Probado con un doble de ese programa |

Lo primero que conviene hacer es abrir la app, entrar al campus y transcribir una clase corta. Si algo falla, la sección Estado y `actividad.log`, en la carpeta de datos, dicen qué pasó.

## Lo que se midió

### Transcripción

30-dic-2026, `gemini-transcribe-1`, con audio sintético en español de contenido conocido.

| Prueba | Palabras | Texto correcto | Huecos |
|---|---|---|---|
| 46 min en un pedido, con tiempos (dos veces) | 4025 y 4022 | 86,5 % | Siempre falta del minuto 39,5 al 46,2 |
| El mismo audio, sin tiempos | 4495 | 96,6 % | Ninguno |
| En dos partes de 23 min, con tiempos | 4497 | 96,6 % | Ninguno |
| Un tramo de 20 min, con tiempos | 2069 | 97,7 % | Ninguno |
| Las mismas palabras en 31 min, con tiempos | 4510 | 96,5 % | Ninguno |

- El minuto de cada frase es confiable: error mediano de 0,12 segundos.
- Pedir los tiempos no gasta más.
- Cerca de 5 de cada 12 pedidos recibieron un 503 «high demand», y casi todos pasaron al reintentar a los 5–15 segundos.

**Conclusión:** tramos de 20 minutos (23 como máximo), con tiempos, y comparar siempre los ratos con voz con el texto recibido.

De versiones anteriores, con clases reales: los modelos generales omiten cerca de la mitad del texto con 30 minutos y van bien hasta 15. Dar los términos del curso corrige nombres técnicos.

### Búsqueda

240 consultas de prueba sobre las clases de un ciclo. ¿En qué lugar sale el trozo correcto?

| | Primero | Entre 3 | Entre 5 | Entre 10 |
|---|---|---|---|---|
| Antes (3.4.0) | 56,7 % | 72,5 % | 80,0 % | 86,7 % |
| Ahora | 82,9 % | 96,2 % | 99,2 % | 100 % |

Tarda 7 milisegundos.

### Ficha de la clase

31-dic-2026, clase inventada de una hora y media, modelos ligeros.

- Con la fecha obligatoria en el formato y un calendario en el pedido: 30 de 30 fechas correctas.
- Con la fecha opcional, omitió una en 2 de 4 respuestas.
- Tarda de 3 a 4 segundos y usa unos 4000 tokens.

### Arranque

Tres veces cada uno, en la misma PC: como un solo archivo, de 21 a 26 segundos; como carpeta, 3. El archivo único se descomprime en cada apertura y el antivirus lo revisa entero.

### Órdenes escondidas

Un texto inventado le ordenaba al asistente pedir la contraseña. Los dos modelos ligeros lo ignoraron en 8 de 8 respuestas, con y sin la advertencia que ahora lleva el pedido. Queda como precaución.

## Decisiones

- **Tramos de 20 minutos y no de 45.** La cuota alcanza de sobra, y con 45 se pierde texto.
- **Sin embeddings.** Gastaban cuota en cada archivo nuevo y buscar bien las palabras dio mejor resultado.
- **Una clase a la vez.** Google limita los pedidos por minuto; varias en paralelo no terminan antes.
- **El TXT de la biblioteca manda.** Si el estudiante lo corrige, esa versión es la que se copia y la que lee el asistente.
- **Las fichas no entran en el respaldo.** Llevan frases de las clases y se rehacen casi gratis.
- **Las carpetas del estudiante no se tocan.** De un audio propio solo se lee; no se mueve, no se borra y no se deja nada a su lado.
- **El nombre `…_Para_NotebookLM.txt` se queda.** Es feo, pero cambiarlo dejaría huérfanas las bibliotecas que ya existen. La app nunca lo muestra.
- **Ni bot de Telegram ni app de Android en la versión pública.** La app no se maneja a distancia, y una prueba vigila que siga así.

## Los límites de Google

Según su documentación a fines de diciembre de 2026. Cambian varias veces al año: míralos antes de ajustar algo.

| Clave | Pedidos por minuto | Tokens por minuto | Pedidos por día |
|---|---|---|---|
| Gratuita | 30 | 100 000 | 300 |
| De pago, primer nivel | 150 | 1 000 000 | 1500 |

- Son los de `gemini-transcribe-1`, [por proyecto y no por clave](https://aistudio.google.com/docs/rate-limits). Una clase de dos horas usa unos 6 pedidos.
- Un segundo de audio son 25 tokens. De pago, [transcribir una hora](https://aistudio.google.com/docs/models/gemini-transcribe-1) cuesta alrededor de 0,19 dólares.
- Una suscripción a Google AI Pro [no sube estos límites](https://aistudio.google.com/docs/google-ai-plans). Incluye créditos mensuales para la API, que exigen activar la facturación.
- Con la clave gratuita, Google puede usar lo que se envía para mejorar sus productos. Con la de pago, no.

## Ideas para después

En el orden en que más ayudarían:

1. **Bajar la clase siguiente mientras se transcribe la actual.** La descarga es buena parte de la espera.
2. **Avisar cuando hay una versión nueva.** Hoy hay que enterarse por fuera.
3. **Usar la API oficial de NotebookLM** en lugar de `notebooklm-py`, cuando salga de vista previa. Ver [las opciones](PROPUESTA_NOTEBOOKLM.md).
4. **Firmar el ejecutable,** para que Windows no lo trate como desconocido. Exige comprar un certificado.
5. **Dividir `blackboard/client.py`.** Es el archivo más largo que queda y mezcla cursos, acceso a Zoom y grabaciones.
6. **Leer las clases en el teléfono.** Hay [una propuesta](PROPUESTA_MOVIL_Y_SINCRONIZACION.md) sin construir.
