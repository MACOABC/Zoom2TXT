# PyInstaller spec — genera un único ejecutable por plataforma:
#   pyinstaller zoom2txt.spec
# El usuario final no necesita Python; ffmpeg.exe (y yt-dlp.exe opcional) junto al .exe.
import sys
import os
import json
import hashlib
from pathlib import Path

# Isolate DLL discovery from unrelated tools on the developer's PATH.
# In particular, a Poppler/Conda ICU DLL is not Windows' ICU API used by Qt.
if sys.platform == 'win32':
    windows_root = Path(os.environ['SystemRoot'])
    python_root = Path(sys.executable).resolve().parent
    os.environ['PATH'] = os.pathsep.join(map(str, (
        windows_root / 'System32', windows_root, python_root, python_root / 'Scripts'
    )))

# Edición Gemini: sin Deno (solo lo necesitaba la consulta de subtítulos de YouTube).

a = Analysis(
    ['main.py'],
    pathex=[],
    binaries=[],
    datas=[('assets/fonts','assets/fonts'),('assets/check.svg','assets'),
           ('assets/LICENSE.lucide.txt','assets'),('assets/ui','assets/ui')],
    hiddenimports=[
        'keyring.backends.Windows',
        'keyring.backends.SecretService',
        'keyring.backends.kwallet',
        'googleapiclient',
        'google_auth_oauthlib',
        'google.genai',
        'numpy',
        'pypdf',
        'pptx',
        'docx',
        'tzdata',
    ],
    hooksconfig={},
    # Paquetes pesados que el proyecto no usa: si el entorno de compilación los
    # tiene instalados, alguna dependencia opcional los arrastraría al ejecutable.
    excludes=['tkinter', 'scipy', 'pandas', 'matplotlib', 'IPython', 'notebook', 'pytest',
              'torch', 'tensorflow', 'sklearn', 'cv2', 'sympy', 'numba'],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='Zoom2TXT-Gemini',
    icon='assets/zoom2txt.ico',
    version='assets/version_info.txt' if sys.platform == 'win32' else None,
    debug=False,
    strip=False,
    upx=False,
    console=False,          # app de ventana, sin consola
    disable_windowed_traceback=False,
)
