"""La contraseña del campus, en el almacén seguro del sistema (Administrador de credenciales
en Windows, Secret Service o KWallet en Linux). Nunca se escribe en un archivo."""

from __future__ import annotations

import keyring  # noqa: F401 — conservado para compatibilidad con parches de prueba
from keyring.errors import KeyringError

from zoom2txt import CLASSIC_APP_NAME
from zoom2txt.security import secure_keyring

# Mismo almacén que la edición clásica: la contraseña del campus se guarda una vez.
_SERVICE = CLASSIC_APP_NAME


def _blackboard_key(base_url, user):
    import hashlib

    return "blackboard:" + hashlib.sha256((base_url.rstrip("/") + "\n" + user).encode()).hexdigest()


def set_blackboard_password(base_url, user, password):
    secure_keyring().set_password(_SERVICE, _blackboard_key(base_url, user), password)


def get_blackboard_password(base_url, user):
    try:
        return secure_keyring().get_password(_SERVICE, _blackboard_key(base_url, user))
    except (KeyringError, RuntimeError):
        return None


def delete_blackboard_password(base_url, user):
    try:
        secure_keyring().delete_password(_SERVICE, _blackboard_key(base_url, user))
    except (KeyringError, RuntimeError):
        pass


def get_zoom_password(user: str) -> str | None:
    if not user:
        return None
    try:
        return secure_keyring().get_password(_SERVICE, user)
    except (KeyringError, RuntimeError):
        return None
