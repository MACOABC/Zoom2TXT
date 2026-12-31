"""Demostración sin conexión: la app de verdad con tres cursos inventados.

La ventana, la cola, la biblioteca y el buscador son los de siempre. Solo se simula lo que
saldría a Internet: la búsqueda en Blackboard, la transcripción y las respuestas de Gemini."""

from __future__ import annotations

import re
import threading
from collections.abc import Callable
from datetime import date, timedelta
from pathlib import Path

from zoom2txt import study
from zoom2txt.assistant import Answer, Assistant
from zoom2txt.blackboard.registry import Registry, recording_key, short_name_for
from zoom2txt.citations import cite
from zoom2txt.config import DATA_DIR, Settings
from zoom2txt.context import Passage
from zoom2txt.gui.assistant_view import AssistantView
from zoom2txt.gui.classes_view import ClassesView
from zoom2txt.gui.main_window import PAGE_HEALTH, PAGE_MANUAL, PAGE_MATERIAL, MainWindow
from zoom2txt.gui.queue_controller import QueueController
from zoom2txt.gui.queue_worker import QueueWorker
from zoom2txt.gui.workers import ScanWorker
from zoom2txt.knowledge import ingest_file
from zoom2txt.search import root, words
from zoom2txt.storage import StateStore, atomic_write, digest
from zoom2txt.transcription.gemini_engine import write_transcript
from zoom2txt.transcription.timing import MARK, mark
from zoom2txt.workflow import WorkLedger, local_now

CURRENT_WEEK = 6  # las cinco semanas anteriores ya tienen sus clases publicadas
SCAN_SECONDS = 1.2
# Segundos de cada paso simulado y lo que dice la barra mientras tanto.
STEPS = ((3.0, "Video ficticio"), (1.0, ""), (4.0, "Texto ficticio"), (0.6, ""))
TICKS = 12
TYPING_SECONDS = 0.015  # por palabra de una respuesta

# Curso → lo que se dijo en cada semana. Todo es inventado.
COURSES = {
    "ARQUITECTURA DE SOFTWARE / DEMO-101": (
        "Hoy vemos los atributos de calidad: rendimiento, seguridad, disponibilidad y facilidad de "
        "cambio. | Una arquitectura es el conjunto de decisiones que luego cuesta caro cambiar. | "
        "Tarea para la semana 2: elijan una aplicación que usen a diario y describan sus dos "
        "atributos de calidad más importantes.",
        "La regla de dependencia dice que el código solo puede apuntar hacia adentro, hacia el "
        "dominio. | Un puerto es una interfaz que define el dominio; un adaptador la implementa con "
        "una tecnología concreta. | Así pueden cambiar la base de datos sin tocar las reglas del "
        "negocio.",
        "Comparamos monolito modular y microservicios. | El monolito modular es más simple de operar; "
        "los microservicios permiten desplegar cada parte por separado, a cambio de más "
        "comunicación por red. | Para el examen parcial deben justificar cuándo conviene cada uno.",
        "CQRS separa las escrituras, llamadas comandos, de las lecturas, llamadas consultas. | Sirve "
        "cuando se lee mucho más de lo que se escribe. | La entrega del proyecto parcial es en la "
        "semana 7 e incluye un diagrama de contexto y uno de contenedores.",
        "Los patrones de resiliencia evitan que una falla se propague: tiempo límite, reintento con "
        "espera creciente e interruptor. | El interruptor deja de llamar a un servicio que está "
        "fallando y prueba de nuevo después de un rato. | Esto entra en el examen parcial.",
    ),
    "SEGURIDAD APLICADA / DEMO-202": (
        "Confidencialidad, integridad y disponibilidad son los tres objetivos de la seguridad de la "
        "información. | Un riesgo combina la probabilidad de una amenaza con su impacto.",
        "El modelado de amenazas con STRIDE revisa seis categorías, desde suplantación hasta "
        "elevación de privilegios. | Tarea: modelar las amenazas del inicio de sesión de una tienda.",
        "Nunca guarden contraseñas en texto plano: usen una función lenta con sal, como Argon2. | La "
        "autenticación en dos pasos reduce mucho el daño de una contraseña filtrada.",
        "La inyección SQL ocurre cuando los datos del usuario se mezclan con la consulta; se evita con "
        "parámetros. | En el examen parcial habrá un fragmento de código para encontrar la falla.",
        "El registro de eventos permite detectar un ataque a tiempo. | Un SIEM junta los registros de "
        "muchos equipos y avisa cuando varios forman un patrón sospechoso.",
    ),
    "ANALÍTICA DE DATOS / DEMO-303": (
        "El ciclo de un proyecto de datos empieza por la pregunta del negocio, no por el modelo. | "
        "Limpiar los datos suele tomar más tiempo que analizarlos.",
        "La mediana resiste los valores extremos; el promedio, no. | Un diagrama de caja muestra la "
        "mediana, los cuartiles y los valores atípicos de un vistazo.",
        "Correlación no implica causalidad: puede haber una tercera variable detrás de las dos. | "
        "Tarea: buscar una noticia que confunda ambas cosas y explicar por qué.",
        "Separen siempre los datos de entrenamiento y los de prueba. | Un modelo sobreajustado "
        "memoriza el entrenamiento y falla con datos nuevos.",
        "La validación cruzada reparte los datos en grupos y prueba con cada uno por turno. | El "
        "examen parcial incluye interpretar una matriz de confusión.",
    ),
}
SYLLABUS = (
    "Sílabo de Arquitectura de Software (DEMO-101). Evaluación: examen parcial 30 %, examen final "
    "30 %, proyecto 40 %. El examen parcial es en la semana 8 y cubre las semanas 1 a 7. Conceptos "
    "clave: SOLID, arquitectura hexagonal, CQRS y pruebas unitarias."
)


# ── Datos ficticios ───────────────────────────────────────────────
def demo_settings() -> Settings:
    """Perfil aislado. Antes hay que apuntar ``ZOOM2TXT_DATA_DIR`` a una carpeta temporal."""
    return Settings(
        zoom_user="demo-user",
        blackboard_url="https://campus.example.invalid",
        videos_dir=DATA_DIR / "videos-ficticios",
        transcripts_dir=DATA_DIR / "transcripciones-ficticias",
        materials_dir=DATA_DIR / "material-ficticio",
        wizard_done=True,
        scan_on_start=False,
        smart_search=False,
    )


def _term_start() -> date:
    today = local_now().date()
    return today - timedelta(days=today.weekday(), weeks=CURRENT_WEEK - 1)


def demo_recordings() -> list[dict]:
    """Una clase por curso y semana, con la misma forma que las encontradas en Blackboard."""
    rows = []
    for number, (course, lessons) in enumerate(COURSES.items(), start=1):
        course_id = f"demo-course-{number}"
        for week, lesson in enumerate(lessons, start=1):
            day = _term_start() + timedelta(weeks=week - 1, days=number)
            meeting_id = f"demo-recording-{number}-{week}"
            rows.append(
                {
                    "job_key": recording_key(course_id, meeting_id),
                    "course_id": course_id,
                    "course_name": course,
                    "meeting_id": meeting_id,
                    "week": week,
                    "name": f"{short_name_for(course)}_Semana{week:02d}_{day}",
                    "start_time": f"{day} {15 + number}:00:00",
                    "duration": 95,
                    "text": lesson,
                }
            )
    return rows


def _transcribed(record: dict) -> bool:
    """Las clases que ya están listas al abrir: quedan cuatro para probar la cola."""
    return record["week"] < 4 or (record["week"] == 4 and record["course_id"] != "demo-course-3")


def save_demo_transcript(settings: Settings, store: StateStore, record: dict) -> Path:
    """Deja una clase ficticia como la dejaría el flujo real: TXT, historial y asistente."""
    paragraphs = [
        f"{mark(420 * index)} {text}" for index, text in enumerate(record["text"].split(" | "))
    ]
    folder = settings.transcripts_dir / store.namespace
    txt = write_transcript(folder, record["name"], "\n\n".join(paragraphs))
    store.put(
        "job",
        record["job_key"],
        name=record["name"],
        display_name=record["name"],
        course_id=record["course_id"],
        course_name=record["course_name"],
        status="done",
        txt=str(txt),
        txt_hash=digest(txt),
    )
    Registry(settings, store).mark_done(
        record["course_id"], record["meeting_id"], record["name"], txt
    )
    ingest_file(
        settings,
        txt,
        course_id=record["course_id"],
        course_name=record["course_name"],
        title=record["name"],
        store=store,
    )
    return txt


def fill_demo(settings: Settings) -> None:
    """Llena el perfil con los cursos inventados."""
    settings.term_start = _term_start().isoformat()
    store = StateStore(settings)
    ledger = WorkLedger(settings, store)
    recordings = demo_recordings()
    courses = {record["course_id"]: record["course_name"] for record in recordings}
    ledger.remember_courses([{"id": key, "name": name} for key, name in courses.items()])
    for course_id, name in courses.items():
        ledger.remember_course(
            course_id, name, [r for r in recordings if r["course_id"] == course_id]
        )
        ledger.set_expected(course_id, 1)
    for record in filter(_transcribed, recordings):
        save_demo_transcript(settings, store, record)
    syllabus = settings.materials_dir / "Silabo_Arquitectura.txt"
    atomic_write(syllabus, SYLLABUS)
    ingest_file(
        settings, syllabus, "demo-course-1", courses["demo-course-1"], title="Sílabo", store=store
    )


# ── Lo que saldría a Internet ─────────────────────────────────────
class DemoScan(ScanWorker):
    def run(self) -> None:
        if not self.cancel_event.wait(SCAN_SECONDS):
            self.log.emit(f"[+] Demostración: {len(COURSES)} cursos ficticios revisados, sin conexión.")
            self.done.emit([])


class DemoQueueWorker(QueueWorker):
    """La cola de verdad: reordena, pausa y continúa igual. Cada clase es una simulación."""

    def _run_class(self, item: dict) -> Path | None:
        for step, (seconds, detail) in enumerate(STEPS):
            self.stage.emit(step)
            for tick in range(1, TICKS + 1):
                if self.cancel_event.wait(seconds / TICKS):
                    return None
                self.progress.emit(step, tick / TICKS, detail)
        record = next(r for r in demo_recordings() if r["job_key"] == item["job_key"])
        return save_demo_transcript(self._settings, self._store, record)


ANSWER_INTRO = (
    "Así se ve una respuesta con sus citas. Sin conexión, la demostración copia las frases que mejor "
    "calzan con tu pregunta:"
)
NOTHING_FOUND = (
    "Ninguna frase de las fuentes marcadas calza con tu pregunta. Prueba con: «¿Qué entra en el "
    "examen parcial?»."
)
_FLASHCARDS = (
    ("¿Qué establece la regla de dependencia?",
     "Que el código solo puede apuntar hacia adentro: el dominio no conoce la infraestructura."),
    ("¿Qué es un puerto en arquitectura hexagonal?",
     "Una interfaz que define el dominio para pedir lo que necesita del exterior."),
    ("¿Qué separa CQRS?", "Las escrituras (comandos) de las lecturas (consultas)."),
    ("¿Qué hace un interruptor?",
     "Deja de llamar a un servicio que está fallando y prueba de nuevo después de un rato."),
)  # fmt: skip
_QUIZ = (
    ("¿Hacia dónde apuntan las dependencias?",
     ("Hacia la base de datos", "Hacia el dominio", "Hacia la interfaz", "Hacia el framework"), 1,
     "La regla de dependencia exige que todo apunte hacia el dominio."),
    ("¿Qué patrón permite cambiar la base de datos sin tocar el negocio?",
     ("Singleton", "Puertos y adaptadores", "Active Record", "Fachada"), 1,
     "El adaptador implementa el puerto que definió el dominio."),
    ("¿Cuándo conviene CQRS?",
     ("Cuando casi no hay lecturas", "Cuando se lee mucho más de lo que se escribe",
      "Siempre", "Solo en monolitos"), 1,
     "Separar lecturas de escrituras ayuda cuando su carga es muy distinta."),
)  # fmt: skip


class DemoAssistant(Assistant):
    """Contesta sin conexión: copia frases de las clases ficticias y las cita como lo hace Gemini."""

    notice = "Demostración: las respuestas salen de tus clases ficticias, sin conexión ni clave."

    def ready(self) -> bool:
        return True

    def needs_models(self) -> bool:
        return False

    def ask(
        self,
        question: str,
        sources: list[dict],
        history: list[dict] | None = None,
        *,
        tool: study.StudyTool | None = None,
        on_chunk: Callable[[str], None],
        cancel: threading.Event,
        **_options,
    ) -> Answer:
        context = self.read(question, sources, history, tool=tool)
        wanted = question or " ".join(tool.search)
        lines = "\n".join(f"- {sentence}" for sentence in _best_sentences(wanted, context.passages))
        text = NOTHING_FOUND if not lines else f"{ANSWER_INTRO}\n\n{lines}"
        written = ""
        for piece in re.findall(r"\S+\s*", text):
            if cancel.wait(TYPING_SECONDS):
                break
            on_chunk(piece)
            written += piece
        answer, citations = cite(written, context.passages)
        return Answer(
            answer,
            citations,
            model="demostración",
            mode=context.mode,
            scope=context.scope,
            stopped=written != text,
        )

    def make_deck(
        self, tool: study.StudyTool, sources: list[dict], *, count: int, title: str, **_options
    ) -> study.StudyResult:
        if tool.kind == "flashcards":
            items = [{"front": front, "back": back, "source": 0} for front, back in _FLASHCARDS]
        else:
            items = [
                {"question": question, "options": list(options), "answer": answer,
                 "explanation": why, "source": 0}
                for question, options, answer, why in _QUIZ
            ]  # fmt: skip
        return study.StudyResult(
            kind=tool.kind,
            tool=tool.key,
            title=title,
            items=items[:count],
            model_used="demostración",
        )


def _best_sentences(wanted: str, passages: list[Passage], limit: int = 4) -> list[str]:
    """Las frases que más palabras comparten con lo que se pide, con su cita. Si no se pide nada
    en especial, la primera de cada clase."""
    asked = set(map(root, words(wanted)))
    scored = []
    for passage in passages:
        sentences = re.split(r"(?<=[.])\s+", " ".join(MARK.sub("", passage.text).split()))
        for sentence in sentences if asked else sentences[:1]:
            shared = len(asked & set(map(root, words(sentence))))
            if shared or not asked:
                scored.append((shared, f"{sentence} [{passage.number}]"))
    scored.sort(key=lambda pair: -pair[0])  # con el mismo puntaje se conserva el orden de las clases
    return [sentence for _, sentence in scored[:limit]]


# ── Ventana ───────────────────────────────────────────────────────
class DemoMainWindow(MainWindow):
    def __init__(self, settings: Settings):
        fill_demo(settings)
        super().__init__(settings)
        self.setWindowTitle("Zoom2TXT Gemini · Demostración")
        self.setAcceptDrops(False)
        for button in (
            self.nav[PAGE_MANUAL], self.nav[PAGE_MATERIAL], self.nav[PAGE_HEALTH], self.settings_btn
        ):  # fmt: skip
            button.setEnabled(False)
            button.setToolTip("Necesita tus cuentas, así que no está en la demostración.")
        self.home.fixed_notice = (
            "Demostración sin conexión: los cursos y las clases son inventados. Prueba a transcribir "
            "las pendientes o a preguntarle algo al asistente."
        )
        self.home.refresh()

    def _make_queue(self) -> QueueController:
        return QueueController(self.settings, self, DemoQueueWorker)

    def _make_classes(self) -> ClassesView:
        return ClassesView(self.settings, self.queue, DemoScan)

    def _make_assistant(self) -> AssistantView:
        return AssistantView(self.settings, make_assistant=DemoAssistant)

    def _on_open(self) -> None:
        """Nada que recuperar ni que buscar: los datos ya están."""

    def _ready_for(self, items: list[dict]) -> bool:
        return True

    def _may_close(self) -> bool:
        return True
