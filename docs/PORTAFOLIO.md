# Textos para el portafolio

Listos para copiar. Cada cifra dice de dónde sale.

## Descripción de GitHub

> De las grabaciones de tus clases a texto con minutos, fichas, agenda y un asistente que cita la frase exacta. Python, PySide6 y Gemini.

## Para el CV

> **Zoom2TXT** — Python, PySide6, SQLite, API de Gemini<br>
> App de escritorio que encuentra las grabaciones de mis cursos en Blackboard, las transcribe y permite estudiarlas con un asistente que cita cada respuesta. En mi uso, conseguir el texto de una clase pasó de 15–18 acciones manuales a tres: buscar, revisar y confirmar. Se recupera sola de cortes de Internet y de límites de cuota.

## Para LinkedIn

> Cada semana repetía lo mismo: entrar al campus, buscar la grabación, bajarla, conseguir el texto y ordenarlo. Hice Zoom2TXT para no volver a hacerlo.
>
> Encuentra las clases en Blackboard, las transcribe con Gemini y guarda un texto con el minuto de cada párrafo. Después arma una ficha con los temas y las tareas que mencionó el profesor, y un asistente responde mis dudas citando la frase exacta de la clase.
>
> Lo más interesante fue no fiarme de la IA. Al medir descubrí que, con audios de 45 minutos, el modelo se saltaba los últimos siete sin avisar. Ahora la app compara los ratos con voz con el texto recibido y vuelve a pedir lo que falta.
>
> El código está en GitHub, con una demostración que funciona sin cuentas.

## En 30 segundos

> Zoom2TXT convierte las grabaciones de mis clases en texto que puedo buscar y preguntar. Lo difícil no fue llamar a una IA, sino poder confiar en ella: la app revisa si faltó un pedazo de la clase, guarda cada paso para no repetir trabajo y muestra la frase que respalda cada respuesta. Se puede probar sin cuentas, con cursos inventados.

## De dónde salen las cifras

| Cifra | Origen |
|---|---|
| 15–18 acciones antes, 3 ahora | Conteo del autor sobre su propio flujo |
| De 10–20 a 1–3 minutos de atención por clase | Observación del autor. No cuenta la espera automática |
| Siete minutos perdidos en tramos de 45 | Medido el 30-dic-2026 con audio sintético de inicio conocido |
| El trozo correcto sale primero el 83 % de las veces (antes, 57 %) | 240 búsquedas de prueba sobre las clases de un ciclo |

Las mediciones están en [ESTADO.md](ESTADO.md#lo-que-se-midió).

**Regla de honestidad.** No decir que ahorra tiempo a todo el mundo, ni que la probaron otras personas, hasta tener datos. [La guía de pruebas](USER_TESTING.md) explica cómo conseguirlos.
