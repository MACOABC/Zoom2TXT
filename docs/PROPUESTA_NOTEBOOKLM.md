# Propuesta de puente entre Zoom2TXT y NotebookLM

Documento de diseño elaborado en noviembre de 2026 en respuesta al pedido del autor: llevar las clases transcritas a **NotebookLM** (que Google también integra y presenta como **Gemini Notebook** desde mediados de 2026) con la menor intervención manual posible, manteniendo la seguridad, privacidad y estabilidad del flujo principal de Zoom2TXT.

## Situación actual

Hoy Zoom2TXT entrega cada clase verificada en formato `.txt` UTF-8 dentro de la carpeta local de transcripciones y, si se configuró una **carpeta de copia** (`Settings.drive_dir`, habitualmente dentro de Google Drive para Escritorio), copia allí cada `.txt` de forma atómica al terminar `_post_proceso`.

Estado comprobado de NotebookLM / Gemini Notebook a **noviembre de 2026**:

- **Renombre e integración en Gemini:** Google renombró NotebookLM a **Gemini Notebook** (`notebook.google.com`) en julio de 2026 y sincroniza los cuadernos de forma bidireccional con la app de Gemini.
- **Límites del plan gratuito:** hasta **50 fuentes por cuaderno** (y hasta 100 cuadernos por cuenta estándar) y hasta **500 000 palabras por fuente** (o **200 MB** por archivo subido, lo que se alcance primero). Un curso universitario de 16 a 32 sesiones de 2–3 horas puede rondar entre 250 000 y 600 000 palabras y acercarse al límite de 50 fuentes si además se añaden lecturas o diapositivas. `[VERIFICAR límites exactos vigentes en los planes de pago de Google AI Pro/Ultra si el autor utiliza uno]`
- **Importación y sincronización desde Google Drive:** NotebookLM admite archivos de Drive (Google Docs, Slides, Sheets, y archivos como PDF, `.txt`, `.md`, `.docx`, `.pptx`). La **resincronización** ante ediciones del archivo original aplica a documentos nativos de Google Workspace (Google Docs, Slides, Sheets); los archivos estáticos (`.txt`, `.pdf`) se importan como una instantánea fija y requieren volver a subirse si cambian. `[VERIFICAR en la cuenta del autor si el selector de Drive de la interfaz web permite elegir .txt directamente o exige subirlo como archivo local, y si la resincronización automática en segundo plano de Docs está habilitada en cuentas personales gratuitas o solo mediante clic manual]`
- **API oficial en 2026:**
  - **Cuentas personales:** Google publicó una vista previa pública (*Public Preview*) de la **Gemini Notebook API** (`https://notebook.googleapis.com/v1`) y un servidor MCP oficial (`https://notebook.googleapis.com/mcp`) exclusivos para cuentas personales de Google (no admite cuentas de Google Workspace). Exige OAuth 2.0 (`https://www.googleapis.com/auth/notebook`) y un proyecto de Google Cloud; no acepta claves API simples. `[VERIFICAR cuotas exactas de la vista previa, disponibilidad de borrado o reemplazo in-place de fuentes y si seguirá siendo gratuita al salir de vista previa]`
  - **Cuentas corporativas:** existe la API oficial de **NotebookLM Enterprise / Gemini Notebook Enterprise** en Google Cloud (`projects.locations.notebooks`), bajo licencia de pago por usuario y rol IAM `roles/discoveryengine.notebookLmUser`.

## Opciones

### 1. Flujo actual: subir cada TXT a mano

Abrir NotebookLM en el navegador y arrastrar el `.txt` de cada clase recién transcrita al cuaderno del curso.

- **Automatización:** Ninguna (100 % manual, clase por clase).
- **Costo:** 0 USD.
- **Configuración para el autor:** Ninguna.
- **Riesgos:** Fricción repetitiva después de cada tanda; consume una fuente por clase y puede agotar el límite de 50 fuentes por cuaderno si el curso tiene muchas sesiones y materiales.
- **Esfuerzo de desarrollo:** 0 h.

### 2. Google Drive para Escritorio + compendio por curso (implementado en 3.3.0)

Zoom2TXT ya copia cada `.txt` individual a `Settings.drive_dir`. Con el **compendio por curso** (`zoom2txt/notebooklm_bridge.py`, opcional y desactivado por defecto), la app mantiene además un único archivo consolidado por curso en `<carpeta de copia>/NotebookLM/NotebookLM_<curso>.txt` (o en partes `_parte_01.txt`, `_parte_02.txt` de hasta **450 000 palabras** cada una, con margen respecto al tope de 500 000). Google Drive para Escritorio sube el archivo en segundo plano sin que Zoom2TXT toque la red ni guarde credenciales nuevas.

- **Automatización:** Media. La consolidación local y la subida a Drive son 100 % automáticas; en NotebookLM, como un `.txt` es una instantánea estática, hace falta reemplazar la única fuente del curso cuando el autor quiera refrescar el cuaderno (en vez de subir 15 o 30 archivos sueltos).
- **Costo:** 0 USD (usa la cuota gratuita de Google Drive).
- **Configuración para el autor:** Tener Google Drive para Escritorio instalado, elegir la carpeta de copia en Ajustes y marcar la casilla del compendio. Sin Google Cloud ni OAuth.
- **Riesgos:** Muy bajos. Ninguna llamada de red desde la app, ningún secreto nuevo; si Drive está desconectado, la app avisa y nunca hace fallar la clase. Limitación: NotebookLM no resincroniza `.txt` automáticamente.
- **Esfuerzo de desarrollo:** Bajo (ya resuelto en esta versión 3.3.0).

### 3. Google Docs mantenidos con la API de Drive (`drive.file`)

Zoom2TXT sube o actualiza el compendio de cada curso como un **Google Doc** nativo usando la API oficial de Google Drive con alcance mínimo `https://www.googleapis.com/auth/drive.file` (solo ve los archivos creados por la propia app). En NotebookLM, el autor agrega ese Google Doc una sola vez por curso y, cuando haya clases nuevas, lo actualiza con un clic de sincronización (o automáticamente si Google tiene activo el refresco automático en su cuenta `[VERIFICAR]`).

- **Automatización:** Alta. La creación y actualización del documento en la nube son automáticas; en NotebookLM el cuaderno se refresca sin eliminar ni resubir fuentes.
- **Costo:** 0 USD (cuota gratuita de la API de Google Drive).
- **Configuración para el autor:** Crear un proyecto en Google Cloud Console, habilitar Google Drive API, crear una credencial OAuth 2.0 de tipo *Aplicación de escritorio* (`client_secrets.json`) y autorizar la cuenta de Google una vez. En modo «Pruebas» de Google Cloud sin verificación de app, el token de renovación caduca cada 7 días salvo que se publique la app `[VERIFICAR si la política de caducidad de 7 días en estado Testing sigue vigente en noviembre de 2026]`.
- **Riesgos:** Moderados. Introduce flujo OAuth, manejo de `token.json` cifrado con DPAPI y mantenimiento de una integración de red adicional. Respeta los términos de Google al 100 %.
- **Esfuerzo de desarrollo:** Medio (12–20 h incluyendo UI, almacenamiento seguro del token, reintentos y pruebas sin red).

### 4. API de NotebookLM Enterprise / Gemini Notebook Enterprise (Google Cloud)

Usar la API empresarial oficial de Google Cloud (`discoveryengine.*.rep.googleapis.com` / `projects.locations.notebooks`) para crear cuadernos y cargar fuentes directamente.

- **Automatización:** Total (creación de cuadernos y subida directa sin pasos manuales).
- **Costo:** De pago. Exige suscripción empresarial de Gemini Notebook / Google Workspace y facturación activa en Google Cloud `[VERIFICAR tarifa exacta vigente por licencia en noviembre de 2026]`.
- **Configuración para el autor:** Muy alta: cuenta de organización/facturación en Google Cloud, licencias asignadas, configuración de proyecto, región y rol IAM `roles/discoveryengine.notebookLmUser`.
- **Riesgos:** Costo recurrente innecesario para uso estudiantil individual y alta complejidad operativa; además, los cuadernos empresariales viven aislados de la cuenta personal de Google donde suele estudiarse.
- **Esfuerzo de desarrollo:** Medio-alto (20–30 h).

### 5. Automatizar el sitio web de NotebookLM sin API oficial (navegador o RPC inverso)

Usar automatización de navegador (Playwright/Selenium) o clientes comunitarios basados en ingeniería inversa de los endpoints RPC internos de la web de NotebookLM.

- **Automatización:** Total mientras funcione.
- **Costo:** 0 USD.
- **Configuración para el autor:** Iniciar sesión con su cuenta personal de Google en un navegador controlado y conservar las cookies de sesión en disco.
- **Riesgos:** **Altos (no recomendada como solución oficial):**
  - **Términos de uso:** automatizar la interfaz web o endpoints no documentados puede incumplir los Términos de Servicio de Google y provocar bloqueos temporales o revisiones de seguridad en la cuenta personal `[VERIFICAR términos vigentes de Google y Gemini Notebook]`.
  - **Cookies de la cuenta de Google:** almacenar cookies de sesión de Google en disco expone el acceso a la cuenta mucho más allá de un alcance OAuth acotado como `drive.file` o `notebook`.
  - **Fragilidad:** cualquier cambio menor en el DOM o en los RPC internos de Google rompe la subida sin aviso previo.
- **Esfuerzo de desarrollo:** Bajo a medio inicial, pero costo de mantenimiento continuo e impredecible.

### 6. Novedades oficiales de 2026: Gemini Notebook API (vista previa) e integración con la app de Gemini

En 2026 Google lanzó dos novedades oficiales relevantes para cuentas personales:

1. **Integración nativa con la app de Gemini:** los cuadernos de NotebookLM / Gemini Notebook aparecen directamente en la app de Gemini (y viceversa), permitiendo adjuntar un cuaderno entero como contexto en el chat sin duplicar fuentes. Esto multiplica el valor de mantener un cuaderno limpio por curso, aunque por sí solo no resuelve la carga automática desde el escritorio.
2. **Gemini Notebook API (`notebook.googleapis.com/v1`) y servidor MCP oficial (`notebook.googleapis.com/mcp`) en vista previa pública:** primera API oficial para cuentas personales de Google. Permite crear cuadernos (`CreateNotebook`) y subir fuentes de texto o archivos hasta 200 MiB (`CreateSource`, `UploadSource`) con OAuth 2.0 (`https://www.googleapis.com/auth/notebook`).

- **Automatización:** Total para la carga directa a cuadernos personales (si se usa `notebook.googleapis.com/v1`), más acceso inmediato desde la app de Gemini.
- **Costo:** 0 USD durante la vista previa pública `[VERIFICAR si habrá cobro o cuotas estrictas al pasar a disponibilidad general]`.
- **Configuración para el autor:** Proyecto en Google Cloud, habilitar `notebook.googleapis.com`, credencial OAuth 2.0 de escritorio (no admite claves API), iniciar sesión al menos una vez en la web de Gemini Notebook y usar cuenta personal (no funciona con cuentas Workspace/institucionales).
- **Riesgos:** Al estar en vista previa pública, el contrato, los límites y las reglas de OAuth pueden cambiar; el alcance `auth/notebook` da acceso a todos los cuadernos de la cuenta (más amplio que `drive.file`). `[VERIFICAR soporte oficial de actualización/reemplazo de una fuente existente sin duplicarla y política de verificación OAuth de ese scope]`
- **Esfuerzo de desarrollo:** Medio (12–20 h, comparable a la opción 3).

### Resumen comparativo

| Opción | Automatización | Costo | Configuración para el autor | Riesgo principal | Esfuerzo |
|---|---|---|---|---|---|
| 1. Subida manual actual | Ninguna | 0 USD | Ninguna | Tedio y tope de 50 fuentes | 0 h |
| 2. Drive Escritorio + compendio por curso | Media | 0 USD | Elegir carpeta de copia + casilla | Refresco manual del `.txt` en NotebookLM | Bajo (hecho) |
| 3. Google Docs vía API de Drive (`drive.file`) | Alta | 0 USD | Google Cloud + OAuth escritorio | Caducidad 7 días en modo Testing `[VERIFICAR]` | Medio |
| 4. API NotebookLM Enterprise | Total | Pago (licencia) | Cloud + facturación + IAM | Costo y complejidad corporativa | Medio-alto |
| 5. Automatización web / RPC inverso | Total (frágil) | 0 USD | Login Google con cookies en disco | Términos de uso, cookies Google, roturas | Mantenimiento alto |
| 6. API Gemini Notebook 2026 (preview) + app Gemini | Total | 0 USD (preview) `[VERIFICAR]` | Google Cloud + OAuth + cuenta personal | Inestabilidad de vista previa y cuotas `[VERIFICAR]` | Medio |

## Recomendación

1. **Adoptar de inmediato la Opción 2 (compendio por curso en la carpeta de copia de Google Drive para Escritorio).** Ya está implementada en esta versión 3.3.0, es 100 % local y sin red, no añade dependencias ni credenciales, evita agotar el límite de 50 fuentes por cuaderno (una sola fuente por curso, partida automáticamente en bloques de ≤450 000 palabras) y no reescribe archivos idénticos para evitar subidas innecesarias en Drive.
2. **Para automatización completa en la siguiente fase, evaluar primero la Opción 6 (`notebook.googleapis.com/v1` oficial en vista previa) frente a la Opción 3 (Google Docs con `drive.file`).** Si al verificar la cuenta del autor la API pública de Gemini Notebook permite reemplazar o gestionar fuentes sin restricciones de verificación OAuth en cuentas personales, ofrece subida directa a los cuadernos (y disponibilidad automática en la app de Gemini) con el mismo esfuerzo que Drive API. Si la vista previa resulta restrictiva o inestable, la Opción 3 (Google Docs con alcance mínimo `drive.file`) es el respaldo oficial más maduro y seguro.
3. **Descartar la Opción 4 (Enterprise)** por costo y complejidad para un estudiante individual, y **no recomendar la Opción 5 (automatización no oficial)** como arquitectura estándar de la app por exposición de cookies de Google, términos de uso y fragilidad.

## Riesgos

- **Límites de NotebookLM:** superar 500 000 palabras en una fuente trunca o rechaza el texto. Mitigación: `COMPENDIUM_MAX_WORDS = 450_000` parte el compendio por clases completas y, si una sola clase excede el tope, por párrafos sin perder palabras.
- **Carpeta de Drive desconectada o inaccesible:** puede fallar la escritura del compendio. Mitigación: el puente nunca lanza excepciones ni pausa la clase; avisa en el registro y deja el TXT verificado intacto.
- **Privacidad de las clases:** subir transcripciones a Google Drive o NotebookLM saca el contenido de la PC y lo somete a los términos de Google y a las políticas universitarias sobre clases grabadas `[VERIFICAR con la universidad]`. Mitigación: el compendio viene desactivado por defecto (*opt-in*) y la app no hace llamadas de red nuevas.
- **OAuth en aplicaciones personales de escritorio (fases futuras):** las apps en estado *Testing* de Google Cloud pueden caducar tokens cada 7 días `[VERIFICAR]` y los alcances restringidos requieren cuidado en la pantalla de consentimiento.
- **Cambios en la vista previa de `notebook.googleapis.com`:** en una API en *Public Preview*, los métodos, cuotas o gratuidad pueden variar antes de su disponibilidad general `[VERIFICAR]`.

## Fases

- **Fase 0 — Compendio local por curso en Drive (incluida en 3.3.0, sin red):**
  - Módulo `zoom2txt/notebooklm_bridge.py`, preferencia `notebooklm_compendium` (desactivada por defecto), casilla en Ajustes junto a la carpeta de copia y actualización automática tras `_post_proceso`.
  - Permite validar en uso real si tener 1 fuente por curso y aprovechar los cuadernos dentro de la app de Gemini cubre el 90 % de la necesidad sin configurar Google Cloud.
- **Fase 1 — Prueba de concepto oficial con OAuth (solo si el autor decide dar el salto):**
  - Verificar manualmente en la cuenta personal del autor los requisitos de `notebook.googleapis.com/v1` (cuotas, actualización de fuentes, pantalla OAuth) frente a Google Drive API (`drive.file` creando Google Docs).
  - Reutilizar la validación existente de `client_secrets.json` de escritorio y guardar `token.json` cifrado con DPAPI (`security.write_private_json`).
- **Fase 2 — Sincronización automática oficial desde Zoom2TXT:**
  - Implementar la opción ganadora (API oficial de Gemini Notebook o Google Docs vía Drive API) como módulo aislado, opcional, idempotente (guardando el identificador de cuaderno/documento por `course_id` en `StateStore`) y con cola de reintento ante fallos de red sin bloquear jamás la transcripción.

## Decisiones del autor

1. **¿Basta el compendio por curso en Google Drive (Fase 0) o prefieres pasar a una fase con API oficial?** Pasar a la API oficial de Gemini Notebook (`notebook.googleapis.com`) o a Google Docs vía Drive API (`drive.file`) exige crear un proyecto en Google Cloud Console y configurar OAuth 2.0 de escritorio.
2. **Si avanzamos a API oficial, ¿prefieres la vista previa de `notebook.googleapis.com` (subida directa al cuaderno, más nueva) o Google Docs con `drive.file` (más madura, con sincronización en NotebookLM)?**
3. **¿Quieres un cuaderno por curso?** (Es lo recomendado para no mezclar asignaturas ni acercarse al límite de 50 fuentes por cuaderno).
4. **¿El compendio debe incluir solo las clases transcritas o más adelante también los materiales del curso (PDF/PPTX)?** (En 3.3.0 incluye únicamente los `.txt` verificados de las clases).
5. **¿Usarás NotebookLM con tu cuenta personal de Google o con la cuenta universitaria (Workspace)?** (Dato clave porque la vista previa de `notebook.googleapis.com` solo admite cuentas personales).

## Experimento con notebooklm-py (26-nov-2026)

Aprobada directamente por el autor como opción **experimental, opcional y desactivada por defecto** para subir cada clase automáticamente a NotebookLM sin esperar a configurar un proyecto en Google Cloud.

### Resultado del experimento

El 26 de noviembre de 2026 se probó el proyecto comunitario no oficial **`notebooklm-py` 0.8.6** (licencia MIT, `https://github.com/teng-lin/notebooklm-py`) contra la cuenta del autor tras revisar su código fuente (solo se comunica con servidores de Google, sin telemetría de terceros):

- Crear un cuaderno y subir el `.txt` de una clase real tardó **7,6 segundos**.
- La fuente quedó en estado `ready` y NotebookLM respondió correctamente sobre el contenido de la clase.
- Comportamiento verificado de la CLI: `notebooklm list --json`, `notebooklm create TÍTULO --json` y `notebooklm source add RUTA -n ID_CUADERNO --type file --json --timeout 120`. Como `--title` no se aplica a archivos subidos y NotebookLM toma el nombre del archivo, Zoom2TXT sube una copia temporal nombrada con el título legible de la clase y la borra al terminar (también si falla).
- Además de la integración por CLI en Zoom2TXT, el autor registró el **servidor MCP de `notebooklm-py` en Claude Code** (acotado para subir únicamente desde las carpetas de Transcripciones y Material).

### Cómo instalarlo y activarlo

Zoom2TXT **no importa `notebooklm-py` ni `playwright`** y no agrega dependencias nuevas; invoca únicamente la CLI externa en un proceso aislado (`subprocess.run`, sin `shell=True`, pasando solo `NOTEBOOKLM_HOME`):

1. Crea un entorno virtual aparte y una carpeta dedicada para la sesión, por ejemplo bajo `%USERPROFILE%\Apps\notebooklm-puente`:
   ```bat
   python -m venv "%USERPROFILE%\Apps\notebooklm-puente\venv"
   "%USERPROFILE%\Apps\notebooklm-puente\venv\Scripts\pip" install "notebooklm-py[browser]==0.8.6"
   mkdir "%USERPROFILE%\Apps\notebooklm-puente\sesion"
   ```
2. Inicia sesión una sola vez con Microsoft Edge apuntando `NOTEBOOKLM_HOME` a esa carpeta:
   ```bat
   set NOTEBOOKLM_HOME=%USERPROFILE%\Apps\notebooklm-puente\sesion
   "%USERPROFILE%\Apps\notebooklm-puente\venv\Scripts\notebooklm.exe" login --browser msedge
   ```
   Esto guarda la sesión en `profiles\default\storage_state.json` dentro de la carpeta de sesión. Zoom2TXT nunca lee, copia ni registra ese archivo ni sus cookies.
3. En Zoom2TXT → **Ajustes** → **NotebookLM (experimental, no oficial)**:
   - Activa la casilla **Subir cada clase a NotebookLM automáticamente**.
   - Si instalaste el puente en `%USERPROFILE%\Apps\notebooklm-puente`, puedes dejar ambas rutas vacías para detección automática, o indicarlas con **Examinar…**.
   - Pulsa **Probar conexión** para verificar que la sesión lista los cuadernos.

### Riesgos

- **Herramienta no oficial:** `notebooklm-py` es un proyecto comunitario sin respaldo ni garantía de Google.
- **Términos de uso:** automatizar el acceso web o endpoints internos puede contravenir los Términos de Servicio de Google y desencadenar verificaciones de seguridad o bloqueos en la cuenta.
- **Cookies de la cuenta de Google en disco:** la sesión de Google permanece almacenada en `storage_state.json` dentro de `NOTEBOOKLM_HOME` en el equipo del usuario; cualquiera con acceso al perfil del sistema operativo podría reutilizarla.
- **Cambios de Google:** cualquier modificación en los servicios internos de NotebookLM puede romper la CLI sin previo aviso. Si la subida falla, Zoom2TXT registra un aviso saneado, marca la clase como pendiente para reintentar más tarde y **nunca** hace fallar, pausar ni repetir la transcripción ni la copia local.

### Cómo desactivarlo

1. En **Ajustes** → **NotebookLM (experimental, no oficial)**, desmarca **Subir cada clase a NotebookLM automáticamente** y guarda los cambios (con la opción apagada, Zoom2TXT no ejecuta ningún proceso externo).
2. Si deseas eliminar también las cookies guardadas en el equipo, borra la carpeta de sesión (`%USERPROFILE%\Apps\notebooklm-puente\sesion`) —o toda la carpeta `%USERPROFILE%\Apps\notebooklm-puente`— y revoca la sesión desde tu cuenta de Google.

