# Propuesta móvil y de sincronización (Parte B)

> Documento de diseño elaborado a partir del acuerdo del consejo de IAs (**Claude**, **Codex** y **Gemini**) sobre Zoom2TXT Gemini 3.3.0. Describe la arquitectura recomendada, las alternativas evaluadas, los costos de referencia, los resguardos de privacidad, las fases de implementación y las decisiones que debe confirmar el autor antes de iniciar un piloto.
>
> **Estado:** solo diseño. La versión 3.3.0 prepara únicamente el contrato local sin red (`zoom2txt/sync_contract.py`, `gemini_stats.piece_spans` y el respaldo ZIP con lista blanca); no incluye SDK de nube, cuentas ni sincronización remota.

---

## Recomendación

El consejo coincide en una arquitectura incremental, de costo cero inicial y de superficie de riesgo acotada:

1. **El escritorio sigue siendo el único productor.** Zoom2TXT en Windows conserva todo el flujo pesado y sensible: acceso a Blackboard, descarga de Zoom, extracción de audio con `ffmpeg` y transcripción con Gemini 3.5 Transcribe (proceso durante el cual el escritorio envía temporalmente los tramos de audio a la API de Gemini para generar el TXT). **A la nube de sincronización móvil (Firebase o Google Drive) nunca se suben videos, audio, cookies, enlaces firmados, rutas locales ni claves** (ni la clave de Gemini ni credenciales del campus).
2. **Publicación por selección explícita (sin subida automática a la nube).** El escritorio nunca publica ni sincroniza transcripciones ni videos de forma automática a la nube al terminar una clase. Cada TXT se sube solo después de que el autor lo revisa y lo selecciona expresamente —en Fase 0 dejando `Settings.drive_dir` vacío o local no sincronizado y comprobando en Ajustes que tanto las cuatro carpetas configurables (`Settings.transcripts_dir`, `Settings.videos_dir`, `Settings.materials_dir` y `Settings.drive_dir`) como la carpeta interna de datos (`DATA_DIR`, visible en «Ajustes → Abrir carpeta de datos» y configurable con `ZOOM2TXT_DATA_DIR`) estén fuera de Drive y de cualquier cliente de respaldo automático en la nube; y desde Fase 1 usando el contrato portable sin secretos (`zoom2txt/sync_contract.py`)—.
3. **Nube sobre Firebase Spark (sin tarjeta).**
   - Autenticación con Google (Firebase Authentication).
   - Almacenamiento en **Cloud Firestore**, con el TXT verificado partido en **secciones de ~20 KB** para mantenerse holgadamente bajo el límite por documento y permitir lectura eficiente.
   - **Sin Cloud Storage en el MVP**, porque Cloud Storage exige activar facturación (plan Blaze).
   - El autor ya conoce Firebase y el plan Spark detiene el servicio al alcanzar la cuota diaria en lugar de generar cobros inesperados.
4. **Cliente móvil como PWA en Firebase Hosting.** Aplicación web progresiva instalable en Android e iPhone/iOS, sin pasar por tiendas ni cuotas de publicación, con lectura y búsqueda léxica sin conexión (IndexedDB y caché local).
5. **Resolución de conflictos.**
   - El **TXT transcrito es inmutable por su huella** (`txt_hash` / SHA-256): una corrección o nueva versión genera una revisión nueva sin sobrescribir la anterior.
   - La estrategia **«gana el último»** se aplica **solo en las notas personales** del propio usuario (guardadas en su espacio privado `users/{uid}`).
6. **Grupos privados por curso y ciclo.**
   - Espacios cerrados por curso y ciclo académico, con **invitaciones de un solo uso que caducan** y **roles revocables** con permisos separados:
     - `administrador`: gestiona el espacio y las membresías (emitir/anular invitaciones, cambiar roles y revocar/expulsar miembros) y puede publicar o retirar cualquier clase del espacio.
     - `editor`: puede publicar clases por selección explícita (registrando su `author_uid`) y **retirar únicamente sus propias publicaciones**; nunca puede administrar membresías ni expulsar a otros miembros.
     - `lector`: solo lectura de las clases del espacio y salida voluntaria en cualquier momento, sin permisos para publicar nuevas clases, editar clases ni administrar membresías, **con una única excepción explícita de retirada propia**: si el miembro fue antes `editor` (o `administrador`) y pasó a `lector`, conserva el permiso acotado exclusivamente para **marcar como retirada o eliminar sus propias publicaciones anteriores** (`author_uid == request.auth.uid`) y sus secciones.
   - Todos los permisos —incluida la **transición de `editor` a `lector`**, comprobando que el autor degradado sigue pudiendo retirar su propia publicación anterior mientras se le deniega publicar nuevas clases, modificar clases ajenas o gestionar membresías— se validan en el servidor mediante **reglas de seguridad de Firestore** y se prueban de forma automatizada en el **emulador local de Firebase** antes de desplegar.
7. **Asistente de IA fuera del MVP.** En el MVP móvil el estudiante solo lee clases (con marcas `[~H:MM]`), busca localmente y repasa mazos sin conexión. En una fase posterior, el asistente funcionará con la **clave de Gemini de cada usuario guardada únicamente en su dispositivo** (o solo en memoria durante la sesión), **nunca compartida ni almacenada en la nube**.
8. **Materiales del curso en el MVP.** Se representan **únicamente como enlaces a Blackboard** (referencias hacia el aula virtual oficial). No se redistribuyen PDF ni PPTX del docente en la nube durante el MVP.

### Ciclo de vida de una clase descargada en la PWA (caché, revocación y límites)

La lectura sin conexión y la revocación de accesos deben convivir con reglas claras. Esta es la traza completa desde que una clase se descarga al teléfono hasta que el acceso cambia:

1. **Alcance y particionamiento de la caché.** La caché offline del navegador (IndexedDB para textos, metadatos e índice léxico local, más Cache Storage del Service Worker para los recursos de la app) se particiona estrictamente **por cuenta (`uid`) y por grupo (`spaceId`)**:
   - Datos privados del usuario: partición `z2t:{uid}:personal`.
   - Clases de un grupo compartido: partición independiente `z2t:{uid}:space:{spaceId}`.
   - Los archivos de la interfaz (HTML/JS/CSS) son genéricos y nunca contienen transcripciones ni metadatos académicos.
2. **Cuándo se purga la caché (traza por evento):**
   - **El miembro sale voluntariamente del grupo:** antes de confirmar la salida, el autor puede retirar sus propias publicaciones si así lo decide; al confirmar la salida, la PWA revoca su suscripción local y borra de inmediato la partición `z2t:{uid}:space:{spaceId}` (secciones del TXT, metadatos e índice de búsqueda de ese curso).
   - **El usuario cierra sesión o cambia de cuenta en el mismo dispositivo:** antes de iniciar la nueva sesión, la app limpia el estado en memoria (incluida cualquier clave personal temporal en Fase 3) y purga **todas** las particiones locales asociadas al `uid` saliente (`personal` y todos sus `space:{spaceId}`). La cuenta entrante empieza con una caché limpia y nunca puede leer clases cacheadas de la cuenta anterior.
   - **El miembro pierde efectivamente el permiso de lectura (expulsión del grupo, revocación de membresía o eliminación/caducidad del espacio):** en cuanto la PWA tiene conexión —o en la primera reconexión tras volver de modo sin conexión—, valida la membresía en Firestore o recibe `PERMISSION_DENIED` por las reglas de seguridad; inmediatamente bloquea la apertura de ese curso en la interfaz y **purga** la partición completa `z2t:{uid}:space:{spaceId}` junto con sus entradas del índice local.
   - **Degradación de rol que conserva el permiso de lectura (p. ej. de `administrador` o `editor` a `lector`):** como la purga depende de la **pérdida efectiva del permiso de lectura**, la PWA **no** bloquea el curso ni borra sus clases descargadas. Al reconectarse actualiza el rol local para desactivar la publicación de nuevas clases y las acciones de administración (y Firestore rechaza cualquier escritura no autorizada), manteniendo intacta la lectura offline del curso y **conservando únicamente la excepción explícita de retirada propia sobre las clases que ese mismo usuario había publicado antes** (`author_uid == request.auth.uid`).
   - **El autor de una clase o un `administrador` del espacio retira una clase concreta:** al marcarse la clase como retirada o eliminada en Firestore —acción permitida en las reglas al autor de esa publicación (`author_uid == request.auth.uid`), **incluido después de pasar de `editor` a `lector`**, o al `administrador` del curso; si el autor ya salió del espacio o fue expulsado y perdió el acceso directo a Firestore, el retiro se ejecuta mediante el `administrador` a través del canal de contacto del piloto—, la siguiente sincronización de cada miembro elimina únicamente esa `class_uid` y todas sus secciones e índices de su partición `z2t:{uid}:space:{spaceId}`.
   - **Resguardo adicional offline:** si un dispositivo pasa un plazo largo sin reconectarse (p. ej. 7–14 días, configurable en el piloto), la PWA exige revalidar con conexión que el permiso de lectura siga vigente antes de seguir mostrando grupos compartidos.
3. **Qué copias descargadas ya no pueden retirarse (límite técnico honesto):**
   - **Mientras el dispositivo permanezca sin conexión** (modo avión o sin red) después de una revocación o retirada, la PWA todavía no puede enterarse y conservará la partición local hasta que vuelva a conectarse.
   - **Copias fuera del control de la PWA:** cualquier texto que un miembro haya copiado al portapapeles, capturado en pantalla, impreso, reenviado por mensajería o descargado como archivo externo (p. ej. desde Drive o exportado a NotebookLM) **no puede retirarse técnicamente** ni con reglas de Firestore ni con la purga de caché.
   - **Acceso directo al almacenamiento del navegador** mientras el permiso estaba vigente.
   - En consecuencia, la purga y las reglas de seguridad cortan el acceso futuro y limpian la app cuando hay red, pero **no reemplazan** el permiso previo del docente, la selección cuidadosa de qué se comparte ni las normas del grupo.

---

## Alternativas

### Cliente móvil: PWA frente a aplicaciones instalables

| Criterio | PWA (Recomendada) | Android nativo (Kotlin) | Flutter | React Native |
|---|---|---|---|---|
| **Plataformas cubiertas** | Android, iPhone/iOS y escritorio desde un solo código web | Solo Android (deja fuera a compañeros con iPhone) | Android, iOS y web | Android e iOS (y web con adaptación) |
| **Distribución y tiendas** | Enlace directo desde Firebase Hosting; instalable en pantalla de inicio; 0 USD | Google Play (25 USD + prueba cerrada de 12 testers / 14 días) o APK manual | Google Play y App Store (99 USD/año + Mac para iOS) | Google Play y App Store (99 USD/año + Mac para iOS) |
| **Lectura sin conexión** | Muy buena para texto (IndexedDB + Service Worker) | Excelente (SQLite/Room nativo) | Excelente (SQLite local) | Muy buena (SQLite / MMKV) |
| **Costo y mantenimiento** | El más bajo; una sola base web, despliegues instantáneos sin revisión de tienda | Alto si luego se necesita iOS (dos apps distintas) | Medio-alto; exige mantener SDK, compilaciones y firmas de tiendas | Medio-alto; dependencias nativas y ciclos de compilación por plataforma |
| **Cuándo conviene** | MVP y piloto universitario (cubre a todo el salón sin fricción ni pagos) | Solo si el uso real exige integración profunda con Android y se descarta iOS | Si el proyecto crece a producto multiplataforma con UI compleja fuera del navegador | Si el equipo ya domina React Native y necesita módulos nativos desde el día uno |

### Backend en la nube: Firebase Spark frente a Supabase Free

| Criterio | Firebase Spark (Recomendado) | Supabase Free |
|---|---|---|
| **Servicios incluidos gratis** | Auth (Google), Firestore (1 GiB), Hosting (10 GB) `[VERIFICAR]` | Auth, PostgreSQL (500 MB), Storage (1 GB), tráfico (5 GB) `[VERIFICAR]` |
| **Adjuntos / archivos grandes** | Cloud Storage exige plan Blaze (tarjeta de crédito) `[VERIFICAR]` | Incluye 1 GB de Storage sin tarjeta `[VERIFICAR]` |
| **Disponibilidad sin actividad** | Siempre activo; si excede la cuota diaria corta hasta el día siguiente en vez de cobrar | **Pausa el proyecto gratuito tras ~7 días sin uso** `[VERIFICAR]`, lo que rompe el acceso tras feriados o vacaciones si nadie reactiva manualmente |
| **Control de acceso** | Reglas declarativas de Firestore + **emulador local** para pruebas automatizadas | Row Level Security (RLS) en PostgreSQL + CLI local |
| **Curva para el autor** | Menor (el autor ya conoce Firebase) | Mayor (nueva plataforma, esquema SQL y políticas RLS desde cero) |
| **Conclusión** | Mejor encaje para el MVP sin adjuntos y sin riesgo de cobro ni pausas por inactividad | Alternativa razonable solo si el autor decide alojar adjuntos sin activar Blaze y acepta el riesgo de pausa por inactividad |

### Google Drive como Fase 0 (validación sin código)

Usar Google Drive antes de construir la PWA permite validar si los compañeros realmente consultan las transcripciones y si el docente aprueba el piloto, con costo 0 y sin escribir código móvil. A cambio, Drive no ofrece búsqueda estructurada por marcas `[~H:MM]`, mazos offline ni reglas finas por registro, y facilita que los archivos se descarguen fuera de control.

#### Traza obligatoria de una exportación en Fase 0 hasta Drive

En la versión actual de escritorio, Ajustes (`zoom2txt/gui/settings_dialog.py`) configura por separado cuatro rutas de destino (`Settings.videos_dir`, `Settings.transcripts_dir`, `Settings.materials_dir` y `Settings.drive_dir`), y además la aplicación utiliza una **carpeta interna de datos (`DATA_DIR`)** definida en `zoom2txt/config.py` a partir de la variable de entorno `ZOOM2TXT_DATA_DIR` (o, por defecto, la carpeta local de datos del sistema) y accesible desde **«Ajustes → Abrir carpeta de datos»**. Durante el procesamiento (`zoom2txt/core/pipeline.py` y `zoom2txt/transcription/gemini_engine.py`), el escritorio guarda el video MP4 descargado en `Settings.videos_dir`, crea la caché de Gemini dentro de `DATA_DIR` (`cache/gemini/...`) donde escribe los tramos intermedios de audio (`.m4a`) y de texto (`.txt`) durante la transcripción (además de mantener en `DATA_DIR` la base SQLite local con el texto indexado, los archivos privados de trabajo, cookies y credenciales), escribe el TXT final en `Settings.transcripts_dir` y, mediante `_post_proceso`, copia automáticamente el TXT verificado a `Settings.drive_dir` si está configurado. Por eso, **no basta con dejar `Settings.drive_dir` vacío ni con revisar solo los otros tres destinos**: si `Settings.transcripts_dir`, `Settings.videos_dir`, `Settings.materials_dir` **o la carpeta interna `DATA_DIR`** (por ejemplo, si `ZOOM2TXT_DATA_DIR` apunta a una carpeta sincronizada) están bajo Google Drive para Escritorio u otro cliente de nube, ese cliente puede subir tramos de audio `.m4a`, tramos `.txt`, el TXT final o el MP4 antes de que el autor revise o seleccione la clase. Para garantizar que la revisión y la selección manual precedan a **toda** subida a la nube (no solo a la carpeta compartida), la Fase 0 exige este control completo:

1. **Todas las carpetas de trabajo locales —incluyendo la carpeta interna de datos— fuera de Drive y de sincronización automática:** antes de iniciar la Fase 0, el autor debe comprobar en Ajustes que **tanto las cuatro rutas de destino como la carpeta interna de datos estén fuera de toda sincronización automática en la nube**:
   - `Settings.drive_dir` («Carpeta de copia») **vacío (desactivado)** o apuntando únicamente a una carpeta local sin sincronización automática (nunca a la carpeta compartida del curso ni al Drive personal sincronizado).
   - `Settings.transcripts_dir` («Transcripciones»), `Settings.videos_dir` («Videos temporales») y `Settings.materials_dir` («Material de cursos») comprobadas explícitamente para que apunten a **carpetas locales fuera de Google Drive para Escritorio** y de cualquier otro respaldo automático en la nube (como OneDrive o copias sincronizadas del perfil de usuario). Así ni el TXT recién generado ni el video MP4 descargado suben por su cuenta antes de ser revisados.
   - **Carpeta interna de datos (`DATA_DIR`, comprobable pulsando «Ajustes → Abrir carpeta de datos»):** comprobar que la ubicación abierta —determinada por `ZOOM2TXT_DATA_DIR` si existe, o por la carpeta local de datos del sistema— también esté **fuera de Google Drive para Escritorio** y de cualquier otro cliente de respaldo o sincronización automática en la nube. Como allí se crea la caché de Gemini (`cache/gemini/...`) donde se escriben los tramos `.m4a` y `.txt` (además del estado interno de la app), verificar esta ruta evita que un cliente de nube suba audio o texto intermedio incluso cuando `Settings.drive_dir` está vacío y los otros tres destinos son locales.
2. **Quién elige el TXT:** únicamente **el autor (en el escritorio)** revisa el TXT ya verificado en su carpeta local privada `Settings.transcripts_dir` —comprobando que el curso tiene permiso registrado y que no contiene avisos sin revisar ni datos sensibles accidentales— y **selecciona y copia manualmente ese archivo concreto** hacia Google Drive (a su carpeta personal en Drive o, si existe permiso escrito del docente, a la carpeta compartida del curso configurada en solo lectura para los compañeros autorizados del ciclo).
3. **Qué ocurre al terminar la siguiente clase sin haberla seleccionado:** durante y al terminar la transcripción de la clase siguiente, Zoom2TXT guarda el MP4 temporal en `Settings.videos_dir`, escribe los tramos intermedios `.m4a` y `.txt` de la caché de Gemini y actualiza la base local dentro de `DATA_DIR` («Ajustes → Abrir carpeta de datos»), y escribe el TXT verificado en `Settings.transcripts_dir` (y, si existiera, en la copia local no sincronizada de `Settings.drive_dir`), **todo estrictamente en rutas locales comprobadas fuera de Drive y de cualquier cliente de sincronización automática**. **No se produce ninguna subida ni copia hacia Google Drive** (ni de videos, ni de tramos `.m4a`/`.txt`, ni del TXT final; ni al Drive personal ni a la carpeta compartida del curso). Esa nueva clase permanece exclusivamente local en la PC del autor hasta que él decida revisarla y copiarla expresamente.
4. **Límite de retirada en Drive:** si luego se retira el TXT de la carpeta compartida o se quita a un compañero del grupo en Drive, ese compañero pierde acceso a futuras descargas, pero las copias que ya hubiera descargado a su dispositivo no pueden borrarse de forma remota.

---

## Opiniones de cada IA

Las tres IAs del consejo coincidieron en el diagnóstico central (escritorio como único productor, nube gratuita sin tarjeta para el MVP, cliente PWA y asistente fuera de la primera etapa), con énfasis y matices propios que se resumen por separado:

### Claude
- **Valoración general:** viable y prácticamente gratuito; el mayor riesgo no es la tecnología, sino el **marco normativo y el costo de mantenimiento** a lo largo de los ciclos.
- **Fase 0 con Drive:** propone validar primero sin código usando una carpeta de Drive por curso para medir si existe demanda real antes de programar el móvil (en la propuesta consolidada, con `Settings.drive_dir`, `Settings.transcripts_dir`, `Settings.videos_dir`, `Settings.materials_dir` y la carpeta interna de datos `DATA_DIR` —comprobable en «Ajustes → Abrir carpeta de datos»— fuera de la sincronización automática de Drive y exportación manual explícita para no subir ni publicar clases, tramos de audio ni videos sin revisión previa).
- **Nube y almacenamiento:** **Firebase Spark** sin tarjeta; guardar el TXT en Firestore **partido en secciones de ~20 KB**, sin Cloud Storage en el MVP porque exige activar el plan Blaze `[VERIFICAR]`.
- **Cliente móvil:** **PWA desplegada en Firebase Hosting**.
- **Integración en el escritorio:** autenticación del escritorio mediante **OAuth en bucle local (loopback)** combinada con **`signInWithIdp`** de Firebase Auth, almacenando el **token de renovación cifrado con DPAPI** en Windows.
- **Conflictos:** **versiones del TXT inmutables por su huella** (SHA-256), evitando fusiones destructivas.
- **Asistente de IA:** fuera del MVP.
- **Esfuerzo estimado:** **40–60 h** (Fase 1), **30–50 h** (Fase 2) y **20–40 h** (Fase 3).

### Codex
- **Valoración general:** viable; recomienda una **PWA privada sobre Firebase**, comenzando por un lector personal antes de abrir grupos compartidos.
- **Publicación y control de acceso:** **publicación por selección explícita** desde el escritorio (nunca publicación automática silenciosa, tampoco en Fase 0 con Drive); invitaciones de un solo uso con vencimiento y **roles de administrador, editor y lector**.
- **Conflictos:** revisiones con SHA-256 y **escritura condicionada que conserva las dos versiones** cuando hay ediciones simultáneas, evitando que una escritura pise a otra.
- **Caché móvil y revocación:** separación estricta de la caché offline **por cuenta y grupo**, purga inmediata al salir, cambiar de cuenta o perder el permiso de lectura por revocación, y documentación transparente de qué copias descargadas ya no pueden retirarse.
- **Adjuntos:** plan **Blaze** (Cloud Storage) o **Supabase** si se quiere evitar vincular tarjeta/facturación.
- **Asistente y búsqueda:** primero **búsqueda local**; más adelante, clave propia del usuario mantenida **solo en memoria durante la sesión**.
- **Rigor del piloto:** separar claramente las estimaciones de consumo de las tarifas verificadas y registrar alcance, fuente y fecha de los permisos antes de compartir con terceros.
- **Esfuerzo estimado:** **2–3 semanas** (lector personal / MVP) más **2–4 semanas** (espacios compartidos y publicación controlada).

### Gemini
- **Valoración general:** viable y de alto valor práctico para repasar desde el celular.
- **Stack móvil:** PWA construida con **React, Vite e IndexedDB** para lectura offline fluida; considerar Android nativo solo si el uso real valida la inversión.
- **Modelo de datos en Firestore:** colecciones **`spaces/{id}/members`** y **`spaces/{id}/classes`** para cursos compartidos, separadas de los datos personales del estudiante en **`users/{uid}`**.
- **Asistente de IA:** en fase posterior, cada estudiante configura su **clave propia guardada solo en su dispositivo**, nunca compartida ni subida a la nube.
- **Búsqueda:** **búsqueda léxica local** en el dispositivo (rápida, offline y sin gastar lecturas de Firestore ni cuota de API).
- **Materiales:** **no redistribuir los PDF ni PPTX del profesor** en el MVP; conservar únicamente enlaces hacia Blackboard.
- **Esfuerzo estimado:** **2–3 semanas** (Fase 1), **3–4 semanas** (Fase 2) y **2–3 semanas** (Fase 3).

### Consenso y divergencias abiertas
- **Consenso:** escritorio como único productor sin subir multimedia ni secretos a la nube de sincronización móvil (transparentando el envío temporal de tramos de audio a Gemini para transcribir); Firebase Spark + PWA; asistente fuera del MVP; sin redistribuir PDF/PPTX del docente; reglas probadas en el emulador local.
- **Divergencias que decide el autor:** (1) hacer o no la Fase 0 con Drive; (2) mantener el TXT estrictamente inmutable por huella con «gana el último» solo en notas personales (consenso simplificado) o añadir escritura condicionada que conserve dos versiones si hubiera edición colaborativa (Codex); (3) aceptar o no la facturación de Blaze para adjuntos en el futuro.

---

## Costos

Para evitar confusiones antes de activar cualquier cuenta en la nube, esta sección separa explícitamente **(A) las tarifas y cuotas externas de proveedores** de **(B) los consumos estimados propios del proyecto**. Ninguna cifra de proveedor se comprobó en vivo durante la redacción de la 3.3.0: **todas requieren verificación directa antes del piloto** (`[VERIFICAR]`).

### A. Tarifas y cuotas de proveedores (referencia externa — verificación pendiente)

| Servicio | Cuota gratuita / tarifa de referencia | Cuándo se paga o restricción clave | Fecha de referencia | Fuente oficial a consultar | Estado |
|---|---|---|---|---|---|
| **Cloud Firestore (Firebase Spark)** | **1 GiB** almacenado; **50 000 lecturas**, **20 000 escrituras** y **20 000 borrados al día** | Solo al pasar a Blaze; Spark corta el servicio al límite en lugar de cobrar | Noviembre 2026 | Página oficial de precios de Firebase (`firebase.google.com/pricing`) | `[VERIFICAR]` |
| **Firebase Hosting (Spark)** | **10 GB** de almacenamiento y **~360 MB al día** de transferencia | Al pasar a Blaze por superar la capa gratuita | Noviembre 2026 | Página oficial de precios de Firebase Hosting (`firebase.google.com/pricing`) | `[VERIFICAR]` |
| **Cloud Storage for Firebase** | **Solo con plan Blaze** (capa gratuita de referencia ~5 GB) | Requiere activar facturación (tarjeta) desde el inicio; cobra almacenamiento y tráfico excedente | Noviembre 2026 | Página oficial de precios de Firebase / Google Cloud Storage (`firebase.google.com/pricing`) | `[VERIFICAR]` |
| **Supabase (plan Free)** | **500 MB** de base de datos, **1 GB** de archivos y **5 GB** de tráfico | Plan Pro si se excede; **pausa el proyecto gratuito tras ~7 días sin uso** | Noviembre 2026 | Página oficial de precios de Supabase (`supabase.com/pricing`) | `[VERIFICAR]` |
| **Publicación PWA (Firebase Hosting)** | **0 USD** | Sin costo de tienda (sujeto a la cuota de Hosting) | Noviembre 2026 | Documentación de Firebase Hosting | `[VERIFICAR]` |
| **Google Play Console (Android nativo / TWA)** | **25 USD** pago único + **prueba cerrada con 12 testers durante 14 días** (cuentas personales nuevas) | Pago único de registro de desarrollador | Noviembre 2026 | Centro de ayuda de Google Play Console (`support.google.com/googleplay/android-developer`) | `[VERIFICAR]` |
| **Apple App Store (iOS nativo)** | **99 USD al año** + **una Mac** (para compilar y firmar) | Renovación anual obligatoria del Apple Developer Program | Noviembre 2026 | Apple Developer Program (`developer.apple.com/programs`) | `[VERIFICAR]` |
| **API de Gemini (solo Fase 3, opcional)** | Cuota gratuita o facturación individual en la cuenta de cada estudiante | Nunca lo paga el administrador del piloto; cada usuario usa su propia clave en su dispositivo | Noviembre 2026 | Precios de Gemini API (`ai.google.dev/pricing`) | `[VERIFICAR]` |

### B. Consumos estimados del proyecto (cálculos internos, no tarifas)

Las siguientes cifras son **estimaciones internas de dimensionamiento** basadas en el tamaño típico de las transcripciones de Zoom2TXT, **no cuotas garantizadas ni tarifas de proveedores**; deben validarse con mediciones reales durante el piloto (`[VERIFICAR]`):

| Concepto estimado | Magnitud estimada | Supuesto de cálculo | Estado |
|---|---|---|---|
| **Tamaño de una clase (~2,5 h)** | **~150–200 KB** de texto UTF-8 | Equivalente a ~8–10 secciones de ~20 KB en Firestore | `[VERIFICAR]` con clases reales del ciclo |
| **Volumen de un semestre completo** | **~40 MB** | Varios cursos completos con metadatos e historial de revisiones; representa ~4 % del 1 GiB de referencia de Firestore Spark | `[VERIFICAR]` según cantidad real de cursos |
| **Lecturas diarias en un grupo piloto** | **~4 000 lecturas al día** | Grupo estimado de ~40 estudiantes consultando clases con **caché local en IndexedDB** (solo descargan secciones nuevas o modificadas, no el curso entero en cada apertura) | `[VERIFICAR]` en el emulador y en el piloto |

> **Nota crítica de diseño:** sin caché local persistente (IndexedDB) y sincronización incremental por huella, 40 estudiantes releyendo varias clases al día multiplicarían las lecturas y agotarían rápidamente las 50 000 lecturas diarias de referencia de Spark. La caché local es un requisito funcional de la Fase 1, no una mejora opcional.

---

## Privacidad

### Marco normativo de referencia en Perú `[VERIFICAR con la universidad]`

Antes de compartir transcripciones con terceros (incluso en un grupo pequeño de compañeros o en Fase 0 con Drive), deben verificarse las reglas institucionales y el alcance legal aplicable en el Perú:

- **D. Leg. 822 (Ley sobre el Derecho de Autor):** la exposición oral de una clase constituye obra protegida del docente, al igual que sus presentaciones (PPTX), guías y PDF. Compartir transcripciones requiere autorización del docente, y los materiales del curso no deben redistribuirse sin permiso expreso.
- **Ley 29733 (Ley de Protección de Datos Personales) y D.S. 016-2024-JUS (Reglamento):** `[VERIFICAR con la universidad y/o asesoría legal]` las voces, nombres, intervenciones y cualquier dato identificable de profesores y estudiantes son datos personales. Tanto el envío de tramos de audio a la API de Gemini para transcribirlos en el escritorio como la subida de transcripciones TXT a servicios en la nube cuyos servidores se encuentran fuera del Perú (como Firebase, Google Drive o Supabase) pueden constituir tratamiento de datos y **flujo transfronterizo de datos personales**.

### Medidas técnicas y operativas obligatorias

1. **Privado y local por defecto (sin subida automática a la nube):** toda transcripción, video, nota y mazo nace estrictamente privado en la PC local. Ninguna clase, tramo de audio ni video se comparte ni se sube automáticamente a la nube (ni a Google Drive personal, ni a una carpeta compartida ni a Firebase) durante o al finalizar la transcripción; para garantizarlo en la versión de escritorio actual, no basta con dejar `Settings.drive_dir` vacío o local no sincronizado: también debe comprobarse en Ajustes que `Settings.transcripts_dir`, `Settings.videos_dir`, `Settings.materials_dir` y la ubicación de la carpeta interna de datos (`DATA_DIR`, visible en «Ajustes → Abrir carpeta de datos» y configurable con `ZOOM2TXT_DATA_DIR`, donde se guardan la caché de Gemini con tramos `.m4a` y `.txt` y el estado local) apunten a carpetas locales fuera de Google Drive para Escritorio y de cualquier otro cliente de sincronización automática en la nube.
2. **Permiso escrito del profesor:** obligatorio, curso por curso y ciclo por ciclo, antes de crear una carpeta compartida (Fase 0) o un espacio grupal (Fase 2).
3. **Aviso a los compañeros:** informar al grupo al inicio del ciclo sobre la existencia del piloto, que los tramos de audio se envían temporalmente a la API de Gemini para generar la transcripción, qué contiene el TXT resultante, dónde se almacena y cómo pedir la exclusión o el retiro de intervenciones propias.
4. **Nada público:** prohibidos los enlaces públicos, carpetas abiertas «con el vínculo» o consultas anónimas en Firestore. El acceso es únicamente por cuenta autenticada e invitación temporal revocable.
5. **Frontera estricta en la sincronización móvil y transparencia sobre la transcripción:** el audio y el video quedan **estrictamente excluidos de la sincronización móvil**: el escritorio nunca sube videos, audio, cookies, enlaces firmados, rutas locales ni claves a la nube móvil (Firebase ni Drive), frontera garantizada en `zoom2txt/sync_contract.py`. A la vez, el aviso de privacidad precisa con transparencia que **durante la transcripción en el escritorio, la API de Gemini sí recibe los tramos de audio** (`files.upload`) para producir el TXT; el escritorio solicita su eliminación al terminar cada tramo, pero el borrado efectivo depende de Google y la capa gratuita puede estar sujeta a uso de datos según sus términos (`[VERIFICAR los términos de Gemini API]`). Antes de publicar el TXT resultante, el autor lo revisa para depurar datos personales innecesarios.
6. **Retirada de clases y gestión separada de membresías:** las reglas de seguridad de Firestore distinguen explícitamente ambos permisos: **(a) retirar una clase publicada** corresponde únicamente al **autor** de esa publicación (`author_uid == request.auth.uid`, **incluso si después fue degradado de `editor` a `lector`**, mediante una excepción acotada exclusivamente a marcar como retirada o eliminar esa publicación propia y sus secciones, probada en el emulador local) o al **`administrador`** del espacio (quien además atiende solicitudes de retirada de exmiembros que perdieron acceso directo al salir o ser expulsados); **(b) administrar membresías** (invitar, cambiar roles o revocar/expulsar miembros del curso) corresponde **exclusivamente al `administrador`** del espacio —un `editor` que publicó una clase nunca puede expulsar ni alterar a otros miembros—. Al retirarse una clase, la PWA borra solo esa `class_uid` de la caché local al reconectarse; cuando un miembro **pierde efectivamente el permiso de lectura** por expulsión o revocación de membresía, la PWA bloquea el curso y purga toda la partición `z2t:{uid}:space:{spaceId}` al reconectarse (mientras que una degradación a `lector` conserva la lectura y la caché sin permisos para publicar nuevas clases ni administrar el espacio, manteniendo únicamente la excepción explícita de retirada propia sobre sus publicaciones anteriores), asumiendo de forma transparente que las copias ya exportadas fuera de la app o en dispositivos sin conexión no pueden borrarse a distancia.
7. **Caducidad programada:** los espacios compartidos de un curso se eliminan al cerrar el ciclo académico más un plazo acotado (`ciclo + N meses`, a definir por el autor).
8. **Aviso de herramienta no oficial:** tanto la app de escritorio como la PWA y la carpeta de Fase 0 deben mostrar de forma visible que es una herramienta estudiantil independiente, no oficial y sin afiliación con la universidad, Blackboard ni Zoom.

### Registro obligatorio de permisos del piloto

Ningún curso puede pasar de uso personal a compartido (ni en Fase 0 con Drive ni en Fase 2 con Firebase) sin registrar previamente el permiso en una **bitácora privada de control del piloto** (almacenada fuera del repositorio público). Cada curso compartido debe documentar:

| Campo del registro | Qué debe quedar anotado antes de compartir |
|---|---|
| **Alcance** | Curso, sección, ciclo académico, alcance exacto autorizado (p. ej. solo transcripciones TXT propias del curso compartidas en la nube móvil; materiales PDF/PPTX, video y audio excluidos de la sincronización, dejando constancia de que los tramos de audio se envían temporalmente a la API de Gemini para transcribir) y fecha de caducidad (`ciclo + N meses`). |
| **Fuente** | Quién autorizó (docente titular o instancia universitaria competente) y referencia al respaldo verificable conservado de forma privada (correo institucional, mensaje escrito o acta). |
| **Fecha** | Fecha exacta de otorgamiento del permiso, fecha del aviso a los compañeros del curso y fecha programada de cierre/borrado del espacio. |
| **Retiro y contacto** | Canal acordado para que el docente o cualquier compañero solicite retirar una clase, editar una mención personal o cerrar el espacio compartido. |

---

## Fases

### Qué queda preparado ya en la 3.3.0 (seguro y sin red)

La versión 3.3.0 no conecta la aplicación a ninguna nube de sincronización móvil (Firebase ni Supabase), pero deja lista la base de datos portable y limpia para evitar reescrituras después:

- **`gemini_stats.piece_spans`** (T06): guarda por cada tramo su inicio, duración, palabras y modelos usados, lo que facilita particionar y navegar clases largas en el móvil sin tocar el audio.
- **ZIP de respaldo con lista blanca** (T09, `zoom2txt/backup.py`): exporta y restaura solo tipos y campos permitidos, excluyendo secretos, conversaciones, fragmentos RAG, mazos con citas literales y contadores locales.
- **`zoom2txt/sync_contract.py`** (T19): funciones puras sin red (`class_uid` determinista e independiente de mayúsculas/espacios del host, `PORTABLE_FIELDS` y `portable_class_record`) que definen exactamente la estructura pública autorizada a salir del escritorio, sin rutas, URLs, cookies, tokens ni claves.
- **Cero dependencias de nube en 3.3.0:** sin SDK de Firebase/Supabase, sin inicio de sesión en nube y sin botones nuevos en la interfaz.

### Hoja de ruta propuesta (Fases 0 a 3)

| Fase | Alcance principal | Esfuerzo estimado | Riesgos principales y mitigación |
|---|---|---|---|
| **Fase 0 — Validación sin código (Google Drive)** | Validar el interés real del curso antes de programar. Comprobar en Ajustes que `Settings.drive_dir` esté desactivado o local no sincronizado **y** que `Settings.transcripts_dir`, `Settings.videos_dir`, `Settings.materials_dir` y la carpeta interna de datos (`DATA_DIR`, visible en «Ajustes → Abrir carpeta de datos» y afectada por `ZOOM2TXT_DATA_DIR`) también estén fuera de Google Drive y de cualquier cliente de respaldo automático en la nube; carpeta compartida de solo lectura alimentada solo por exportación manual y selección explícita del autor (las clases, tramos `.m4a`/`.txt` de caché y videos siguientes quedan solo en local y no suben ni al Drive personal ni a la carpeta compartida). Registro obligatorio de permiso (alcance, fuente y fecha) y aviso a los compañeros. | **~2–4 horas** de configuración y gestión (0 h de código) | **Subida o publicación accidental** si `Settings.drive_dir`, `Settings.transcripts_dir`, `Settings.videos_dir`, `Settings.materials_dir` o `DATA_DIR` (`ZOOM2TXT_DATA_DIR`) apunta a una carpeta sincronizada con Drive u otra nube → comprobar las cuatro rutas de Ajustes y «Ajustes → Abrir carpeta de datos» fuera de sincronización automática y copiar manualmente solo TXT revisados. **Copias fuera de control** → explicar el límite al docente y al grupo antes de empezar. |
| **Fase 1 — MVP personal (Firebase Spark + PWA)** | Escritorio: inicio de sesión con Google (OAuth loopback + `signInWithIdp`, token de renovación en DPAPI) y publicación explícita clase por clase usando `sync_contract.py` y secciones de ~20 KB inmutables por SHA-256 en Firestore. Móvil: PWA (React + Vite + IndexedDB) en Firebase Hosting con lector, marcas `[~H:MM]`, búsqueda léxica local, notas personales («gana el último» en `users/{uid}`) y mazos offline. Caché particionada por `uid`. Sin Cloud Storage ni asistente IA; materiales solo como enlaces a Blackboard. | **Claude:** 40–60 h · **Codex:** 2–3 semanas · **Gemini:** 2–3 semanas | **Reglas de Firestore mal configuradas** → pruebas automatizadas obligatorias en el emulador local. **Consumo alto de lecturas Spark** → caché IndexedDB y descarga incremental por huella obligatorias desde el día uno. **Caducidad de sesión OAuth en escritorio** → renovación controlada y cifrada con DPAPI. |
| **Fase 2 — Grupos privados por curso y ciclo** | Espacios `spaces/{id}/members` y `spaces/{id}/classes`, invitaciones de un solo uso con caducidad y roles revocables (`administrador`, `editor`, `lector`), validados en reglas de Firestore probadas en emulador local (separando el retiro de una publicación propia —autor con `author_uid == request.auth.uid`, incluida la **excepción explícita de retirada propia tras pasar de `editor` a `lector`**, o `administrador`— de la gestión de membresías —exclusiva del `administrador`—, probando expresamente en el emulador la transición `editor` → `lector` para verificar que solo puede retirar sus propias publicaciones anteriores y no publicar ni alterar clases ajenas). Caché particionada por `uid` y `spaceId` con purga al salir, cambiar de cuenta, perder efectivamente el permiso de lectura por revocación o retirar una clase concreta (una degradación a `lector` conserva la lectura y la caché sin permisos de publicación ni administración, salvo la excepción acotada de retirar sus propias clases ya publicadas). Registro de permisos por curso y caducidad al cerrar el ciclo + N meses. | **Claude:** 30–50 h · **Codex:** 2–4 semanas · **Gemini:** 3–4 semanas | **Riesgo normativo o reclamo de privacidad** → permiso escrito registrado (alcance, fuente, fecha), aviso a compañeros y retirada rápida. **Fuga entre cuentas en un mismo celular** → particionamiento y purga estricta al cambiar de cuenta. **Copias ya exportadas/offline** → documentar con honestidad el límite técnico. **Límite diario de Spark en picos de exámenes** → caché local y monitoreo de uso. |
| **Fase 3 — Evolución opcional (Asistente IA móvil y/o tienda)** | Asistente de estudio en la PWA con la **clave de Gemini propia de cada estudiante solo en su dispositivo** (o solo en memoria durante la sesión), nunca compartida ni en la nube. Empaquetado opcional como TWA para Google Play o app nativa si el uso real justifica el mantenimiento. Evaluación de Cloud Storage (Blaze) o Supabase solo si existe permiso y necesidad real de adjuntos. | **Claude:** 20–40 h · **Gemini:** 2–3 semanas *(Codex la condiciona a validar uso real en Fases 1 y 2)* | **Fricción para configurar claves personales de Gemini** → mantener el asistente como opción avanzada no bloqueante. **Cobros inesperados en Blaze** → no activar sin alertas de presupuesto y aprobación previa. **Burocracia de tiendas** (25 USD + 12 testers / 14 días en Play; 99 USD/año + Mac en App Store) → mantener PWA salvo demanda comprobada. |

---

## Decisiones del autor

Antes de iniciar cualquier trabajo de la Parte B (incluida una prueba piloto con compañeros), el autor debe confirmar estas 7 decisiones:

1. **¿Solo uso personal o compartido?** Define si nos quedamos en la Fase 1 (uso exclusivo del autor entre su PC y su teléfono, sin fricción legal de terceros) o si se planifica la Fase 2 para grupos de curso.
2. **¿Hay permiso del profesor?** Condición indispensable antes de compartir transcripciones de cualquier curso (en Fase 0 o Fase 2), registrando alcance, fuente y fecha.
3. **¿PWA o Android nativo?** Confirmar si la PWA instalable (que cubre Android e iPhone a 0 USD) es suficiente para el piloto, dejando Google Play / Android nativo solo como opción futura.
4. **¿Firebase o Supabase? ¿Se acepta la facturación de Blaze?** Confirmar Firebase Spark sin tarjeta para el MVP (sin Cloud Storage), o si se prefiere activar Blaze con alertas de presupuesto o asumir la pausa por inactividad de Supabase Free para alojar adjuntos.
5. **¿Cuánto tiempo se guardan los datos?** Fijar la política de retención de los espacios compartidos tras terminar el ciclo académico (por ejemplo, `ciclo + 1 mes` o `ciclo + 3 meses`) antes de su borrado automático.
6. **¿Se comparten los materiales o solo los enlaces?** Confirmar que en el MVP los materiales del docente (PDF/PPTX) aparecen únicamente como enlaces a Blackboard y nunca se suben copias a la nube.
7. **¿Primero la Fase 0 con Drive?** Decidir si conviene validar primero la utilidad real durante unas semanas con una carpeta compartida manual en Drive (manteniendo `Settings.drive_dir` vacío o local sin sincronizar y comprobando que `Settings.transcripts_dir`, `Settings.videos_dir`, `Settings.materials_dir` y la carpeta interna de datos `DATA_DIR` visible en «Ajustes → Abrir carpeta de datos» también estén fuera de Drive y de cualquier respaldo automático en la nube para que ni TXT, ni tramos de audio/texto de caché ni videos suban antes de revisarlos) antes de invertir semanas en construir la PWA y la integración con Firebase.
