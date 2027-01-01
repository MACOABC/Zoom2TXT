"""Punto de entrada de Zoom2TXT Gemini.

    main.py [archivo…]            abre la app; los audios y videos quedan listos en «Manual»
    main.py --demo                cursos inventados, sin conexión ni cuentas
    main.py --self-test <salida>  comprueba el ejecutable y escribe el resultado en un JSON

Un error inesperado se muestra en un diálogo y se guarda sin datos sensibles.
"""

from __future__ import annotations

import json
import os
import platform
import sys
import tempfile
import traceback
from pathlib import Path


def install_exception_handler(app):
    """Un error dentro de un botón no llega al ``try`` que rodea a ``app.exec()``."""
    from PySide6.QtWidgets import QMessageBox

    from zoom2txt import logs
    from zoom2txt.config import DEBUG_DIR
    from zoom2txt.security import redact
    from zoom2txt.storage import atomic_write

    def report(exc_type, value, tb):
        if getattr(app, "_reporting_error", False):
            return
        app._reporting_error = True
        try:
            try:
                diagnostic = "".join(traceback.format_exception(exc_type, value, tb, limit=5))
                atomic_write(DEBUG_DIR / "interface-error.txt", redact(diagnostic))
            except OSError:
                pass
            logs.write(f"[!] Error inesperado: {exc_type.__name__}: {value}")
            QMessageBox.critical(
                app.activeWindow(),
                "No se pudo completar esta acción",
                "Se produjo un error inesperado. Revisa el Historial antes de repetir un trabajo. "
                "Se guardó un diagnóstico con datos sensibles ocultos en la carpeta de datos de Zoom2TXT.\n\n"
                + redact(str(value))[:500],
            )
        finally:
            app._reporting_error = False

    sys.excepthook = report
    return report


# ── La app ────────────────────────────────────────────────────────
def run(app) -> int:
    from PySide6.QtWidgets import QMessageBox

    from zoom2txt import __version__, logs
    from zoom2txt.config import DATA_DIR, Settings, credentials_status
    from zoom2txt.edition_import import import_classic_data
    from zoom2txt.gui.icon import make_app_icon
    from zoom2txt.gui.main_window import MainWindow
    from zoom2txt.gui.single_instance import SingleInstance
    from zoom2txt.gui.style import apply_theme
    from zoom2txt.local_media import is_media

    app.setWindowIcon(make_app_icon())
    files = [path for path in map(Path, sys.argv[1:]) if is_media(path)]
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    instance = SingleInstance(DATA_DIR, app)
    if not instance.acquire():
        if not instance.call_first(files):
            QMessageBox.information(
                None,
                "Zoom2TXT Gemini ya está abierta",
                "Usa la ventana que ya está abierta o búscala junto al reloj.",
            )
        return 0
    try:
        imported = import_classic_data()
    except Exception:  # noqa: BLE001 — sin importación se configura desde cero
        imported = None
    settings = Settings.load()
    logs.write(f"── Zoom2TXT Gemini {__version__} en {platform.platform()}")
    prepare_data(settings, imported)
    apply_theme(app, settings.theme)
    keep = _keep_for_later(app, files)
    instance.activated.connect(keep)
    if not settings.wizard_done and credentials_status(settings):
        run_wizard(settings)
    window = MainWindow(settings)
    instance.activated.disconnect(keep)
    instance.activated.connect(window.open_files)
    show(app, window)
    if files:
        window.open_files(files)
    if imported:
        window.toasts.notify(
            "Datos importados de Zoom2TXT", _import_toast_message(imported), "success", 9000
        )
    code = app.exec()
    instance.release()
    return code


def _keep_for_later(app, files: list[Path]):
    """Lo que se abra con la app durante la bienvenida espera aquí a que exista la ventana."""

    def receive(more: list[Path]) -> None:
        files.extend(more)
        if dialog := app.activeModalWidget():
            dialog.raise_()
            dialog.activateWindow()

    return receive


def show(app, window) -> None:
    app.setQuitOnLastWindowClosed(False)  # puede seguir trabajando junto al reloj
    window.closed.connect(app.quit)
    window.open_where_it_was()
    window.show()


def run_wizard(settings) -> None:
    """Aparece una sola vez: si se deja a medias, Inicio muestra qué falta."""
    from zoom2txt.gui.setup_wizard import SetupWizard

    SetupWizard(settings).exec()
    if not settings.wizard_done:
        settings.wizard_done = True
        settings.save()


def prepare_data(settings, imported: dict | None) -> None:
    """Pone al día lo que dejaron versiones anteriores o un cierre brusco."""
    from zoom2txt.blackboard.registry import Registry
    from zoom2txt.housekeeping import sweep_stale_secrets
    from zoom2txt.library import relink_transcripts

    try:
        sweep_stale_secrets(settings)
    except Exception:  # noqa: BLE001, S110 — se intenta otra vez en el próximo arranque
        pass
    if imported:
        clean_old_transcripts(settings)
    Registry(settings)  # el historial antiguo queda asociado a esta cuenta antes de cambiarla
    relink_transcripts(settings)
    forget_classic_errors(settings)


def forget_classic_errors(settings) -> None:
    """Un fallo de YouTube importado de la edición clásica no impide transcribir la clase aquí."""
    from zoom2txt.storage import StateStore

    store = StateStore(settings)
    for job in store.list("job"):
        if "youtube" in str(job.get("error")).lower():
            store.put("job", job["id"], error="")


def clean_old_transcripts(settings) -> None:
    """La edición clásica guardó un tiempo los subtítulos en bruto dentro del TXT."""
    from zoom2txt.cleaning.subtitle_cleaner import migrar_transcripciones_anteriores
    from zoom2txt.storage import StateStore, digest

    store = StateStore(settings)
    converted = migrar_transcripciones_anteriores(settings.transcripts_dir / store.namespace)
    converted += migrar_transcripciones_anteriores(settings.transcripts_dir, recursive=False)
    if settings.drive_dir:
        migrar_transcripciones_anteriores(Path(settings.drive_dir), recursive=False)
    changed = {path.resolve() for path in converted}
    for job in store.list("job") if changed else ():
        try:
            txt = Path(job.get("txt", ""))
            if txt.resolve() in changed:
                store.put("job", job["id"], txt_hash=digest(txt))
        except (OSError, TypeError, ValueError):
            continue


def _import_toast_message(imported: dict) -> str:
    jobs = imported.get("jobs", 0)
    if imported.get("gemini_key") == "importada":
        return f"{jobs} clases en el historial, sesión de Blackboard y clave de Gemini."
    return f"{jobs} clases en el historial y sesión de Blackboard."


def report_startup_error() -> None:
    from PySide6.QtWidgets import QMessageBox

    from zoom2txt.config import DEBUG_DIR
    from zoom2txt.security import redact
    from zoom2txt.storage import atomic_write

    try:
        atomic_write(DEBUG_DIR / "startup-error.txt", redact(traceback.format_exc(limit=5)))
    except OSError:
        pass
    QMessageBox.critical(
        None,
        "Zoom2TXT — no se pudo iniciar",
        "No se borraron tus clases. Revisa permisos, espacio de disco y el almacén seguro de Windows. "
        "El diagnóstico sin credenciales está en la carpeta de datos de Zoom2TXT.\n\n"
        + redact(str(sys.exc_info()[1])),
    )


# ── Demostración ──────────────────────────────────────────────────
def run_demo(app) -> int:
    with tempfile.TemporaryDirectory(prefix="zoom2txt-demo-", ignore_cleanup_errors=True) as folder:
        os.environ["ZOOM2TXT_DATA_DIR"] = folder  # antes de importar nada que lea los datos
        install_exception_handler(app)
        from zoom2txt.demo import DemoMainWindow, demo_settings
        from zoom2txt.gui.icon import make_app_icon
        from zoom2txt.gui.style import apply_theme

        app.setWindowIcon(make_app_icon())
        apply_theme(app, "dark")
        window = DemoMainWindow(demo_settings())
        show(app, window)
        return app.exec()


def speak_spanish(app) -> None:
    """Pone en español lo que escribe Qt: «Cancelar», «Sí» o el menú del clic derecho."""
    from PySide6.QtCore import QLibraryInfo, QTranslator

    folder = QLibraryInfo.path(QLibraryInfo.LibraryPath.TranslationsPath)
    for name in ("qtbase_es", "qtwebengine_es"):
        translator = QTranslator(app)
        if translator.load(name, folder):
            app.installTranslator(translator)


# ── Comprobación del ejecutable ───────────────────────────────────
def self_test(target: Path) -> int:
    """Crea la app sin mostrarla y comprueba que no falte ninguna pieza en el ejecutable."""
    from zoneinfo import ZoneInfo

    from PySide6.QtGui import QFontDatabase
    from PySide6.QtWidgets import QApplication

    from zoom2txt import __version__
    from zoom2txt.config import DATA_DIR, Settings
    from zoom2txt.gui import lucide, style
    from zoom2txt.gui.main_window import PAGE_WEEKS, MainWindow
    from zoom2txt.gui.settings_dialog import SettingsDialog
    from zoom2txt.security import read_private_json, write_private_json
    from zoom2txt.storage import StateStore, atomic_write
    from zoom2txt.transcription.audio import ffmpeg_path

    settings = Settings(
        zoom_user="self-test",
        videos_dir=DATA_DIR / "videos",
        transcripts_dir=DATA_DIR / "txt",
        materials_dir=DATA_DIR / "material",
    )
    style.apply_theme(QApplication.instance(), "dark")
    window = MainWindow(settings)
    dialog = SettingsDialog(settings, window)
    window.navigate(PAGE_WEEKS)
    window.refresh_inventory()
    secret = DATA_DIR / "dummy-secret.json"
    write_private_json(secret, {"test": "dummy"})
    store = StateStore(settings)
    store.put("test", "one", ok=True)
    checks = {
        "font": "Inter" in QFontDatabase.families(),
        "spanish": QApplication.translate("QPlatformTheme", "Cancel") == "Cancelar",
        "icons": len(lucide.names()) > 100 and not lucide.pixmap("search").isNull(),
        "theme_assets": all(Path(getattr(style, name)).is_file() for name in style.ICON_FILES),
        "ai_stack": _ai_stack_ready(settings),
        "login_browser": _login_browser_ready(),
        "encrypted_storage": read_private_json(secret) == {"test": "dummy"},
        "database": bool(store.get("test", "one").get("ok")),
        "timezone": str(ZoneInfo("America/Lima")) == "America/Lima",
        "gui_created": len(window.nav) == 8,
        "weeks_created": window.stack.page().isAncestorOf(window.weeks.table),
        "health_created": window.health.table.columnCount() == 3,
        "assistant_created": window.assistant is not None,
        "settings_created": dialog.tabs.count() == 6,
        "ffmpeg": ffmpeg_path() is not None,
    }
    passed = all(checks.values())
    atomic_write(target, json.dumps({"version": __version__, **checks, "passed": passed}, indent=2))
    dialog.close()
    window._quit()
    return 0 if passed else 1


def _login_browser_ready() -> bool:
    """Abre una página en el navegador interno: si le falta una pieza, no llega a cargarla."""
    from PySide6.QtCore import QEventLoop, QTimer
    from PySide6.QtWebEngineWidgets import QWebEngineView

    view, loop = QWebEngineView(), QEventLoop()
    view.loadFinished.connect(lambda ok: loop.exit(int(ok)))
    QTimer.singleShot(30_000, loop.quit)
    view.setHtml("<h1>Prueba</h1>")
    opened = bool(loop.exec())
    view.deleteLater()
    return opened


def _ai_stack_ready(settings) -> bool:
    """El SDK de Gemini y los lectores de documentos deben venir dentro; no usa la red."""
    try:
        from docx import Document  # noqa: F401
        from google import genai
        from google.genai import types
        from pptx import Presentation  # noqa: F401
        from pypdf import PdfReader  # noqa: F401

        from zoom2txt.assistant import Assistant
        from zoom2txt.knowledge import ingest_file
        from zoom2txt.search import find_text
        from zoom2txt.storage import atomic_write

        genai.Client(api_key="prueba").close()
        types.GenerateContentConfig(
            system_instruction="x",
            response_mime_type="application/json",
            response_json_schema={"type": "object"},
        )
        sample = settings.transcripts_dir / "Prueba_Semana01_Para_NotebookLM.txt"
        atomic_write(sample, "La fotosíntesis convierte luz en energía química.")
        ingest_file(settings, sample, course_id="self-test", course_name="Prueba")
        assistant = Assistant(settings)
        context = assistant.read("¿Qué es?", assistant.store.list_knowledge_sources("self-test"))
        return bool(find_text(assistant.store, "fotosintesis")) and context.mode == "full"
    except Exception:  # noqa: BLE001 — el resultado se informa en el JSON
        return False


def main() -> int:
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication

    # El inicio de sesión abre un navegador (QtWebEngine), que lo exige antes de crear la app.
    QApplication.setAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts)
    app = QApplication(sys.argv)
    app.setApplicationName("Zoom2TXT Gemini")
    speak_spanish(app)
    if "--demo" in sys.argv:
        return run_demo(app)
    if "--self-test" in sys.argv:
        if not os.environ.get("ZOOM2TXT_DATA_DIR"):
            return 2  # nunca sobre los datos reales
        return self_test(Path(sys.argv[sys.argv.index("--self-test") + 1]))
    install_exception_handler(app)
    try:
        return run(app)
    except Exception:  # noqa: BLE001 — último recurso: un diálogo, no un traceback
        report_startup_error()
        return 1


if __name__ == "__main__":
    try:
        exit_code = main()
    except Exception:
        if "--self-test" not in sys.argv:
            raise
        # Sin esto, un fallo al cargar dejaría la comprobación detenida en un diálogo.
        Path(sys.argv[sys.argv.index("--self-test") + 1]).write_text(
            json.dumps({"passed": False, "error": traceback.format_exc(limit=8)}), encoding="utf-8"
        )
        exit_code = 1
    # Ni un pedido a medias ni el navegador interno deben dejar el proceso vivo sin ventana.
    os._exit(exit_code)
