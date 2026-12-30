# PyInstaller: genera un único ejecutable. Quien lo usa no necesita Python.
#   python -m PyInstaller --noconfirm --clean zoom2txt.spec
# Deja ffmpeg.exe junto al ejecutable (yt-dlp.exe es opcional).
import os
import sys
from pathlib import Path

# Las DLL se buscan solo en Windows y en este Python: otras herramientas del PATH (Poppler,
# Conda) traen una ICU que no es la que espera Qt.
if sys.platform == 'win32':
    windows_root = Path(os.environ['SystemRoot'])
    python_root = Path(sys.executable).resolve().parent
    os.environ['PATH'] = os.pathsep.join(map(str, (
        windows_root / 'System32', windows_root, python_root, python_root / 'Scripts'
    )))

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
              'torch', 'tensorflow', 'sklearn', 'cv2', 'sympy', 'numba',
              'googleapiclient', 'google_auth_oauthlib', 'httplib2'],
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
