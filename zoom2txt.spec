# PyInstaller: la app en una carpeta. Quien la usa no necesita Python.
#   python -m PyInstaller --noconfirm --clean zoom2txt.spec
# Como un solo archivo tardaba 22 segundos en abrir, porque se descomprime cada vez; como
# carpeta, 3. El paquete completo, con ffmpeg, lo arma scripts/compilar.ps1.
import os
import sys
from pathlib import Path

import yt_dlp

# Las DLL se buscan solo en Windows y en este Python: otras herramientas del PATH (Poppler,
# Conda) traen una ICU que no es la que espera Qt.
if sys.platform == 'win32':
    windows_root = Path(os.environ['SystemRoot'])
    python_root = Path(sys.executable).resolve().parent
    os.environ['PATH'] = os.pathsep.join(map(str, (
        windows_root / 'System32', windows_root, python_root, python_root / 'Scripts'
    )))

# Paquetes pesados que el proyecto no usa: si el entorno de compilación los tiene instalados,
# alguna dependencia opcional los arrastraría.
UNUSED = ['tkinter', 'scipy', 'pandas', 'matplotlib', 'IPython', 'notebook', 'pytest',
          'torch', 'tensorflow', 'sklearn', 'cv2', 'sympy', 'numba',
          'googleapiclient', 'google_auth_oauthlib', 'httplib2']
# El navegador interno se dibuja con Qt Quick, pero la app no tiene nada escrito en QML.
UNUSED += [f'PySide6.Qt{name}' for name in ('Qml', 'Quick', 'QuickControls2', 'QuickWidgets',
                                            'OpenGL', 'OpenGLWidgets', 'Pdf', 'Positioning')]
LANGUAGES = {'es.pak', 'es-419.pak', 'en-US.pak', 'qtbase_es.qm', 'qtwebengine_es.qm'}


def slim(entries):
    """Sin lo que trae Qt y aquí sobra: piezas para depurar y los demás idiomas."""
    def needed(path):
        if '.debug.' in path.name or 'devtools' in path.name:
            return False
        return 'translations' not in path.parts or path.name in LANGUAGES

    return [entry for entry in entries if needed(Path(entry[0]))]


def program(analysis, name, **options):
    return EXE(PYZ(analysis.pure), analysis.scripts, exclude_binaries=True, name=name,
               upx=False, **options)


app = Analysis(
    ['main.py'],
    datas=[('assets/fonts', 'assets/fonts'), ('assets/ui', 'assets/ui'),
           ('assets/LICENSE.lucide.txt', 'assets')],
    hiddenimports=['keyring.backends.Windows', 'keyring.backends.SecretService',
                   'keyring.backends.kwallet', 'google.genai', 'pypdf', 'pptx', 'docx', 'tzdata'],
    excludes=UNUSED,
)
# yt-dlp va como programa aparte, hecho con la versión que fija requirements.txt.
downloader = Analysis([str(Path(yt_dlp.__file__).with_name('__main__.py'))], excludes=UNUSED)

COLLECT(
    program(app, 'Zoom2TXT-Gemini', console=False, icon='assets/zoom2txt.ico',
            version='assets/version_info.txt' if sys.platform == 'win32' else None),
    program(downloader, 'yt-dlp', console=True),
    app.binaries, slim(app.datas), downloader.binaries, downloader.datas,
    name='Zoom2TXT-Gemini', upx=False,
)
