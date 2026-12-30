"""Configuración y rutas de usuario multiplataforma.

Todo lo sensible o específico del usuario vive en la carpeta de datos
del SO (AppData en Windows, ~/.local/share en Linux), nunca en el
directorio del proyecto.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from urllib.parse import urlparse

from platformdirs import user_data_dir

from zoom2txt import APP_NAME
from zoom2txt.ai_models import AUTO_MODEL, CATALOG_IDS, is_valid_model_id
from zoom2txt.storage import atomic_write

DATA_DIR = Path(
    os.environ.get("ZOOM2TXT_DATA_DIR") or user_data_dir(APP_NAME, appauthor=False)
).resolve()
SETTINGS_FILE = DATA_DIR / "settings.json"
CLIENT_SECRETS_FILE = DATA_DIR / "client_secrets.json"
TOKEN_FILE = DATA_DIR / "token.json"
# Sesión de Blackboard (cookies) y registro de grabaciones ya procesadas
BB_COOKIES_FILE = DATA_DIR / "bb_cookies.json"
REGISTRY_FILE = DATA_DIR / "processed.json"
WEBENGINE_DIR = DATA_DIR / "webengine"
DEBUG_DIR = DATA_DIR / "debug"

DEFAULT_VIDEOS_DIR = Path.home() / APP_NAME / "Videos clase"
DEFAULT_TRANSCRIPTS_DIR = Path.home() / APP_NAME / "Transcripciones"
DEFAULT_MATERIALS_DIR = Path.home() / APP_NAME / "Material"
DEFAULT_BLACKBOARD_URL = ""

AI_STUDIO_APIKEY_URL = "https://aistudio.google.com/apikey"
# «auto» deja que la app elija el modelo según la tarea y la cuota disponible.
DEFAULT_GEMINI_MODEL = AUTO_MODEL
FREE_TIER_MODELS = CATALOG_IDS
EMBEDDING_MODEL = "gemini-embedding-001"
AI_GROUNDING_MODES = ("strict", "tutor")
# Identificadores que Google ya no sirve; una preferencia guardada con ellos se ignora.
RETIRED_MODELS = frozenset(
    {
        "gemini-3.5-flash",
        "gemini-3.7-flash",
        "gemini-2.5-flash",
        "gemini-2.5-pro",
        "gemini-2.0-flash",
        "gemini-2.0-flash-lite",
        "gemini-1.5-flash",
        "gemini-1.5-pro",
    }
)


def save_gemini_api_key(api_key: str) -> None:
    """Guarda la GEMINI_API_KEY cifrada localmente para el usuario actual."""
    from zoom2txt.security import write_private_json

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    key_file = DATA_DIR / "gemini_key.json"
    cleaned = str(api_key or "").strip()
    if not cleaned:
        key_file.unlink(missing_ok=True)
        return
    try:
        write_private_json(key_file, {"api_key": cleaned})
    except RuntimeError as exc:
        raise RuntimeError(
            "No se pudo proteger la clave con Windows. No se guardó; vuelve a intentarlo."
        ) from exc


def _encrypted_gemini_api_key() -> str:
    """Devuelve la clave solo si DATA_DIR/gemini_key.json está cifrado y es legible."""
    from zoom2txt.security import read_private_json

    key_file = DATA_DIR / "gemini_key.json"
    if not key_file.is_file():
        return ""
    try:
        raw = json.loads(key_file.read_text(encoding="utf-8"))
        if not (isinstance(raw, dict) and raw.get("zoom2txt_encrypted") == 1):
            return ""
        data = read_private_json(key_file, migrate=False)
        if isinstance(data, dict) and isinstance(data.get("api_key"), str):
            return data["api_key"].strip()
    except Exception:  # noqa: BLE001
        return ""
    return ""


def _legacy_settings_gemini_api_key() -> str:
    """Devuelve la clave heredada que todavía permanezca en settings.json, o ''."""
    if not SETTINGS_FILE.is_file():
        return ""
    try:
        raw = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    if isinstance(raw, dict) and isinstance(raw.get("gemini_api_key"), str):
        return raw["gemini_api_key"].strip()
    return ""


def stored_gemini_api_key() -> str:
    """Lee solo DATA_DIR/gemini_key.json (nunca la variable de entorno).

    Si el archivo está en texto plano (versión antigua), devuelve la clave e intenta
    reescribirla cifrada sin perderla nunca si el cifrado falla.
    """
    from zoom2txt.security import read_private_json, write_private_json

    key_file = DATA_DIR / "gemini_key.json"
    if not key_file.is_file():
        return ""
    try:
        raw = json.loads(key_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    if not isinstance(raw, dict):
        return ""
    if raw.get("zoom2txt_encrypted") == 1:
        try:
            data = read_private_json(key_file, migrate=False)
        except Exception:  # noqa: BLE001
            return ""
        if isinstance(data, dict) and isinstance(data.get("api_key"), str):
            return data["api_key"].strip()
        return ""
    plain = raw.get("api_key")
    if isinstance(plain, str):
        cleaned = plain.strip()
        if cleaned:
            try:
                write_private_json(key_file, {"api_key": cleaned})
            except (RuntimeError, OSError):
                pass
            return cleaned
    return ""


def load_gemini_api_key() -> str:
    """Recupera la GEMINI_API_KEY efectiva: almacén local, entorno o legado en settings.json."""
    return (
        stored_gemini_api_key()
        or os.environ.get("GEMINI_API_KEY", "").strip()
        or _legacy_settings_gemini_api_key()
    )


def test_gemini_connection(api_key: str, model: str | None = None) -> tuple[bool, str]:
    """Prueba la clave con una solicitud mínima y actualiza el catálogo de modelos."""
    cleaned = str(api_key or "").strip()
    if not cleaned:
        return False, "Ingresa una GEMINI_API_KEY obtenida en Google AI Studio (aistudio.google.com/apikey)."
    try:
        from zoom2txt.ai_gateway import GeminiGateway
        from zoom2txt.ai_models import ModelRouter
        from zoom2txt.storage import StateStore
    except ImportError:
        return False, "El paquete oficial 'google-genai' no está instalado en este entorno."
    try:
        router = ModelRouter(StateStore())
    except Exception as exc:  # noqa: BLE001 — la prueba nunca debe romper Ajustes
        from zoom2txt.security import redact

        return False, "No se pudo abrir la base local: " + redact(exc)
    return GeminiGateway(lambda: cleaned, router).test_connection(model)


def clean_blackboard_url(value: str) -> str:
    """Extrae la URL base limpia (https://campus.edu) a partir de cualquier enlace del campus."""
    base = str(value or "").strip()
    if not base:
        return ""
    if not base.startswith(("http://", "https://")):
        base = "https://" + base
    parsed = urlparse(base)
    if parsed.hostname:
        return f"https://{parsed.hostname.lower()}"
    return base.rstrip("/")


def validate_blackboard_url(value: str) -> tuple[bool, str]:
    """Accept only credential-free HTTPS Blackboard base URLs."""
    base = str(value or "").strip().rstrip("/")
    parsed = urlparse(base)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        return False, (
            "Escribe la dirección HTTPS de tu campus Blackboard, sin usuario, "
            "contraseña, parámetros ni fragmentos."
        )
    return True, ""


def find_downloaded_client_secrets() -> Path | None:
    """Busca en carpetas de Descargas habituales el archivo client_secret*.json más reciente."""
    home = Path.home()
    download_dirs = [
        home / "Downloads",
        home / "Descargas",
        home / "downloads",
        home / "descargas",
    ]
    candidates: list[Path] = []
    for d in download_dirs:
        if d.is_dir():
            try:
                for f in d.glob("client_secret*.json"):
                    if f.is_file():
                        candidates.append(f)
            except OSError:
                continue
    if not candidates:
        return None
    try:
        candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        return candidates[0]
    except OSError:
        return candidates[0] if candidates else None


def detect_drive_dir() -> str:
    """Detecta Google Drive para Escritorio y propone la carpeta
    compartida PC↔celular. '' si no hay Drive montado."""
    import string

    candidates = []
    for letter in string.ascii_uppercase:
        for mount in ("Mi unidad", "My Drive"):
            candidates.append(Path(f"{letter}:/") / mount)
    for root in candidates:
        try:
            if root.exists():
                return str(root / APP_NAME / "Transcripciones")
        except OSError:
            continue
    return ""


@dataclass
class Settings:
    zoom_user: str = ""
    videos_dir: Path = field(default_factory=lambda: DEFAULT_VIDEOS_DIR)
    transcripts_dir: Path = field(default_factory=lambda: DEFAULT_TRANSCRIPTS_DIR)
    materials_dir: Path = field(default_factory=lambda: DEFAULT_MATERIALS_DIR)
    sub_lang: str = "es"
    wizard_done: bool = False
    blackboard_url: str = DEFAULT_BLACKBOARD_URL
    auto_delete_youtube: bool = True
    term_start: str = ""  # 'YYYY-MM-DD' del lunes de la Semana 1
    theme: str = "dark"  # 'dark' | 'light'
    # Carpeta compartida PC↔celular en Google Drive ('' = desactivado)
    drive_dir: str = ""
    delete_local_video: bool = False
    batch_size: int = 6
    longest_per_day: bool = True
    youtube_private: bool = False
    gemini_api_key: str = ""
    gemini_model: str = DEFAULT_GEMINI_MODEL
    use_semantic_embeddings: bool = True
    # 'strict' = solo mis fuentes · 'tutor' = fuentes + conocimiento general señalado
    ai_grounding: str = "strict"
    # Preferencias de interfaz
    activity_collapsed: bool = False
    scan_on_start: bool = False
    # Edición Gemini: si se agota la cuota diaria de Gemini Transcribe 1,
    # seguir con Gemini 3.5 Transcribe y luego Gemini 3.1 Flash-Lite (cada uno con cuota propia).
    transcribe_fallback: bool = True
    auto_resume_quota: bool = True
    txt_time_marks: bool = True
    notebooklm_compendium: bool = False
    notebooklm_upload: bool = False
    notebooklm_cli: str = ""
    notebooklm_home: str = ""

    def effective_notebooklm_bridge(self) -> tuple[str, str]:
        """Devuelve (cli, home) configurados, o la detección automática si ambos están vacíos."""
        cli = str(self.notebooklm_cli or "").strip()
        home = str(self.notebooklm_home or "").strip()
        if not cli and not home:
            from zoom2txt.notebooklm_upload import detect_bridge

            return detect_bridge()
        return cli, home

    def save(self) -> None:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        payload = {
            "zoom_user": self.zoom_user,
            "videos_dir": str(self.videos_dir),
            "transcripts_dir": str(self.transcripts_dir),
            "materials_dir": str(self.materials_dir),
            "sub_lang": self.sub_lang,
            "wizard_done": self.wizard_done,
            "blackboard_url": self.blackboard_url,
            "auto_delete_youtube": self.auto_delete_youtube,
            "term_start": self.term_start,
            "theme": self.theme,
            "drive_dir": self.drive_dir,
            "delete_local_video": self.delete_local_video,
            "batch_size": self.batch_size,
            "longest_per_day": self.longest_per_day,
            "youtube_private": False,
            "gemini_model": self.gemini_model
            if is_valid_model_id(self.gemini_model)
            else DEFAULT_GEMINI_MODEL,
            "use_semantic_embeddings": bool(self.use_semantic_embeddings),
            "ai_grounding": self.ai_grounding
            if self.ai_grounding in AI_GROUNDING_MODES
            else "strict",
            "activity_collapsed": bool(self.activity_collapsed),
            "scan_on_start": bool(self.scan_on_start),
            "transcribe_fallback": bool(self.transcribe_fallback),
            "auto_resume_quota": bool(self.auto_resume_quota),
            "txt_time_marks": bool(self.txt_time_marks),
            "notebooklm_compendium": bool(self.notebooklm_compendium),
            "notebooklm_upload": bool(self.notebooklm_upload),
            "notebooklm_cli": str(self.notebooklm_cli or "").strip(),
            "notebooklm_home": str(self.notebooklm_home or "").strip(),
            "schema_version": 2,
        }
        legacy_key = _legacy_settings_gemini_api_key()
        if legacy_key and not _encrypted_gemini_api_key():
            payload["gemini_api_key"] = legacy_key
        atomic_write(SETTINGS_FILE, json.dumps(payload, indent=2, ensure_ascii=False))

    @classmethod
    def load(cls) -> Settings:
        """Carga settings.json campo por campo: un valor inválido vuelve a su valor
        por defecto sin arrastrar a los demás. Nunca lanza una excepción."""
        raw = _read_settings_file()

        def flag(key, default=False):
            value = raw.get(key, default)
            return value if isinstance(value, bool) else default

        def text(key, default=""):
            value = raw.get(key, default)
            return value if isinstance(value, str) else default

        def folder(key, default):
            value = text(key).strip()
            try:
                return Path(value).expanduser().resolve() if Path(value).is_absolute() else default
            except (OSError, ValueError, RuntimeError):
                return default

        campus = text("blackboard_url", DEFAULT_BLACKBOARD_URL).strip().rstrip("/")
        model = text("gemini_model", DEFAULT_GEMINI_MODEL).strip()
        # Los modelos retirados por Google vuelven a Automático sin intervención.
        if not is_valid_model_id(model) or model in RETIRED_MODELS:
            model = DEFAULT_GEMINI_MODEL
        grounding = text("ai_grounding", "strict")
        try:
            batch_size = max(1, min(12, int(raw.get("batch_size", 6))))
        except (TypeError, ValueError, OverflowError):
            batch_size = 6
        term_start = text("term_start").strip()
        try:
            date.fromisoformat(term_start)
        except ValueError:
            term_start = ""
        return cls(
            zoom_user=text("zoom_user"),
            videos_dir=folder("videos_dir", DEFAULT_VIDEOS_DIR),
            transcripts_dir=folder("transcripts_dir", DEFAULT_TRANSCRIPTS_DIR),
            materials_dir=folder("materials_dir", DEFAULT_MATERIALS_DIR),
            sub_lang=text("sub_lang", "es") or "es",
            wizard_done=flag("wizard_done"),
            blackboard_url=campus if validate_blackboard_url(campus)[0] else DEFAULT_BLACKBOARD_URL,
            auto_delete_youtube=True,
            term_start=term_start,
            theme="light" if raw.get("theme") == "light" else "dark",
            drive_dir=str(folder("drive_dir", "")),
            delete_local_video=flag("delete_local_video") and raw.get("schema_version") == 2,
            batch_size=batch_size,
            longest_per_day=flag("longest_per_day", True),
            youtube_private=False,
            gemini_api_key=_migrate_legacy_key(raw),
            gemini_model=model,
            use_semantic_embeddings=flag("use_semantic_embeddings", True),
            ai_grounding=grounding if grounding in AI_GROUNDING_MODES else "strict",
            activity_collapsed=flag("activity_collapsed"),
            scan_on_start=flag("scan_on_start"),
            transcribe_fallback=flag("transcribe_fallback", True),
            auto_resume_quota=flag("auto_resume_quota", True),
            txt_time_marks=flag("txt_time_marks", True),
            notebooklm_compendium=flag("notebooklm_compendium"),
            notebooklm_upload=flag("notebooklm_upload"),
            notebooklm_cli=text("notebooklm_cli").strip(),
            notebooklm_home=text("notebooklm_home").strip(),
        )


def _read_settings_file() -> dict:
    """Contenido de settings.json; {} si no existe. Si está dañado, guarda una copia
    antes de que el próximo guardado lo reemplace."""
    data = b""
    for attempt in range(4):
        try:
            data = SETTINGS_FILE.read_bytes()
            break
        except FileNotFoundError:
            return {}
        except OSError:  # otro programa (antivirus, copia de seguridad) lo tiene abierto
            time.sleep(0.05 * (attempt + 1))
    try:
        raw = json.loads(data.decode("utf-8-sig"))
        if isinstance(raw, dict):
            return raw
    except ValueError:
        pass
    if data.strip():
        from zoom2txt.security import redact

        try:
            copy = redact(data.decode("utf-8", "replace"))
            atomic_write(SETTINGS_FILE.with_name("settings-ilegible.json"), copy)
        except OSError:
            pass
    return {}


def _migrate_legacy_key(raw: dict) -> str:
    """Clave de Gemini en uso. Si una versión antigua la dejó en settings.json, la pasa
    al archivo cifrado y solo entonces la quita de ahí."""
    legacy = raw.get("gemini_api_key")
    legacy = legacy.strip() if isinstance(legacy, str) else ""
    if legacy:
        stored = stored_gemini_api_key()
        if not stored:
            try:
                save_gemini_api_key(legacy)
            except (RuntimeError, OSError):
                pass
        encrypted = _encrypted_gemini_api_key()
        if encrypted and (stored or encrypted == legacy):
            cleaned = {k: v for k, v in raw.items() if k != "gemini_api_key"}
            try:
                atomic_write(SETTINGS_FILE, json.dumps(cleaned, indent=2, ensure_ascii=False))
            except OSError:
                pass
    return load_gemini_api_key() or legacy


def validate_client_secrets(path: Path) -> tuple[bool, str]:
    """Valida que el JSON sea una credencial OAuth de tipo
    'Aplicación de escritorio' (clave raíz "installed")."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False, (
            "El archivo no es un JSON válido. Descarga el archivo de "
            "credenciales desde Google Cloud Console sin modificarlo."
        )
    if not isinstance(raw, dict):
        return (
            False,
            "Se necesita un JSON de credenciales OAuth de Aplicación de escritorio, no una lista o un valor vacío.",
        )
    if "installed" in raw:
        info = raw["installed"]
        if (
            isinstance(info, dict)
            and all(
                isinstance(info.get(k), str) and info[k].strip()
                for k in ("client_id", "client_secret")
            )
            and info["client_id"].endswith(".apps.googleusercontent.com")
            and info.get("auth_uri") == "https://accounts.google.com/o/oauth2/auth"
            and info.get("token_uri") == "https://oauth2.googleapis.com/token"
        ):
            return True, ""
        return False, (
            "La credencial está incompleta o no usa los servidores oficiales de Google. "
            "Vuelve a descargar la credencial desde Google Cloud Console."
        )
    if "web" in raw:
        return False, (
            "Esta credencial es de tipo «Aplicación web», pero se necesita "
            "una de tipo «Aplicación de escritorio». En Google Cloud Console "
            "→ Credenciales → Crear credencial → ID de cliente OAuth, elige "
            "«Aplicación de escritorio» y descarga ese JSON."
        )
    return False, (
        "El JSON no tiene el formato de una credencial OAuth de escritorio. "
        "Asegúrate de descargar el archivo desde Google Cloud Console → "
        "Credenciales → tu ID de cliente OAuth de tipo «Aplicación de escritorio»."
    )


def credentials_status(settings: Settings) -> list[str]:
    """Devuelve la lista de piezas de configuración que faltan.
    Lista vacía = todo listo para trabajar."""
    missing: list[str] = []
    if not validate_blackboard_url(settings.blackboard_url)[0]:
        missing.append("blackboard")
    if not settings.wizard_done or not settings.zoom_user:
        missing.append("zoom")
    # Edición Gemini: la transcripción usa la clave de Gemini, no YouTube.
    if not (load_gemini_api_key() or (settings.gemini_api_key or "").strip()):
        missing.append("gemini")
    return missing
