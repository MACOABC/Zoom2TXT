"""Limpieza periódica de artefactos temporales de sesión y cookies."""

from __future__ import annotations

import errno
import os
import secrets
import stat
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from zoom2txt import config

_REPARSE_TAG_NAME_SURROGATE = 0x20000000
_REPARSE_LINK_TAGS = frozenset(
    tag
    for tag in (
        getattr(stat, "IO_REPARSE_TAG_SYMLINK", 0),
        getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0),
    )
    if tag
)


def _lstat_safe(path: Path) -> os.stat_result | None:
    try:
        return path.lstat()
    except OSError:
        return None


def _is_single_component(name: str) -> bool:
    return bool(name) and name not in (".", "..") and "/" not in name and "\\" not in name


def _is_link_or_junction(path: Path, info: os.stat_result | None = None) -> bool:
    """True si la entrada es un enlace simbólico, unión de Windows o punto de montaje."""
    try:
        if path.is_symlink():
            return True
        is_junction = getattr(path, "is_junction", None)
        if callable(is_junction) and is_junction():
            return True
    except OSError:
        return True
    st = _lstat_safe(path) if info is None else info
    if st is None:
        return True
    if stat.S_ISLNK(st.st_mode):
        return True
    reparse_tag = getattr(st, "st_reparse_tag", 0)
    return bool(
        reparse_tag
        and (reparse_tag in _REPARSE_LINK_TAGS or (reparse_tag & _REPARSE_TAG_NAME_SURROGATE))
    )


if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    _KERNEL32 = ctypes.WinDLL("kernel32", use_last_error=True)

    _INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value
    _DELETE = 0x00010000
    _FILE_READ_DATA = 0x0001
    _FILE_LIST_DIRECTORY = 0x0001
    _FILE_WRITE_DATA = 0x0002
    _FILE_READ_ATTRIBUTES = 0x0080
    _FILE_WRITE_ATTRIBUTES = 0x0100
    _FILE_SHARE_READ = 0x00000001
    _FILE_SHARE_WRITE = 0x00000002
    # Sin FILE_SHARE_DELETE: mientras el handle permanezca abierto, ni el objeto
    # ni sus directorios padres pueden renombrarse ni sustituirse por una unión.
    _WIN_PIN_SHARE = _FILE_SHARE_READ | _FILE_SHARE_WRITE
    _CREATE_NEW = 1
    _OPEN_EXISTING = 3
    _FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
    _FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000

    _FILE_ATTRIBUTE_READONLY = 0x00000001
    _FILE_ATTRIBUTE_DIRECTORY = 0x00000010
    _FILE_ATTRIBUTE_NORMAL = 0x00000080
    _FILE_ATTRIBUTE_REPARSE_POINT = 0x00000400

    _FILE_BASIC_INFO_CLASS = 0
    _FILE_DISPOSITION_INFO_CLASS = 4
    _FILE_ATTRIBUTE_TAG_INFO_CLASS = 9
    _FILE_DISPOSITION_INFO_EX_CLASS = 21

    _FILE_DISPOSITION_DELETE = 0x00000001
    _FILE_DISPOSITION_POSIX_SEMANTICS = 0x00000002
    _FILE_DISPOSITION_IGNORE_READONLY_ATTRIBUTE = 0x00000010
    _WIN_DELETE_EX_FLAGS = (
        _FILE_DISPOSITION_DELETE
        | _FILE_DISPOSITION_POSIX_SEMANTICS
        | _FILE_DISPOSITION_IGNORE_READONLY_ATTRIBUTE
    )

    _WINDOWS_EPOCH_TICKS = 116_444_736_000_000_000
    _TICKS_PER_SECOND = 10_000_000.0

    class _FILE_BASIC_INFO(ctypes.Structure):
        _fields_ = [
            ("CreationTime", ctypes.c_int64),
            ("LastAccessTime", ctypes.c_int64),
            ("LastWriteTime", ctypes.c_int64),
            ("ChangeTime", ctypes.c_int64),
            ("FileAttributes", wintypes.DWORD),
        ]

    class _FILE_ATTRIBUTE_TAG_INFO(ctypes.Structure):
        _fields_ = [
            ("FileAttributes", wintypes.DWORD),
            ("ReparseTag", wintypes.DWORD),
        ]

    class _FILE_DISPOSITION_INFO(ctypes.Structure):
        _fields_ = [("DeleteFile", wintypes.BOOLEAN)]

    class _FILE_DISPOSITION_INFO_EX(ctypes.Structure):
        _fields_ = [("Flags", wintypes.DWORD)]

    class _BY_HANDLE_FILE_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("dwFileAttributes", wintypes.DWORD),
            ("ftCreationTime", wintypes.FILETIME),
            ("ftLastAccessTime", wintypes.FILETIME),
            ("ftLastWriteTime", wintypes.FILETIME),
            ("dwVolumeSerialNumber", wintypes.DWORD),
            ("nFileSizeHigh", wintypes.DWORD),
            ("nFileSizeLow", wintypes.DWORD),
            ("nNumberOfLinks", wintypes.DWORD),
            ("nFileIndexHigh", wintypes.DWORD),
            ("nFileIndexLow", wintypes.DWORD),
        ]

    _KERNEL32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    _KERNEL32.CreateFileW.restype = wintypes.HANDLE
    _KERNEL32.CloseHandle.argtypes = [wintypes.HANDLE]
    _KERNEL32.CloseHandle.restype = wintypes.BOOL
    _KERNEL32.WriteFile.argtypes = [
        wintypes.HANDLE,
        wintypes.LPCVOID,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        wintypes.LPVOID,
    ]
    _KERNEL32.WriteFile.restype = wintypes.BOOL
    _KERNEL32.FlushFileBuffers.argtypes = [wintypes.HANDLE]
    _KERNEL32.FlushFileBuffers.restype = wintypes.BOOL
    _KERNEL32.GetFileInformationByHandle.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_BY_HANDLE_FILE_INFORMATION),
    ]
    _KERNEL32.GetFileInformationByHandle.restype = wintypes.BOOL
    _KERNEL32.GetFileInformationByHandleEx.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
    ]
    _KERNEL32.GetFileInformationByHandleEx.restype = wintypes.BOOL
    _KERNEL32.SetFileInformationByHandle.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
    ]
    _KERNEL32.SetFileInformationByHandle.restype = wintypes.BOOL
    _KERNEL32.GetFinalPathNameByHandleW.argtypes = [
        wintypes.HANDLE,
        wintypes.LPWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
    ]
    _KERNEL32.GetFinalPathNameByHandleW.restype = wintypes.DWORD

    def _win_is_reparse_link(attrs: int, tag: int) -> bool:
        if not (attrs & _FILE_ATTRIBUTE_REPARSE_POINT):
            return False
        return tag == 0 or tag in _REPARSE_LINK_TAGS or bool(tag & _REPARSE_TAG_NAME_SURROGATE)

    def _win_open_handle(
        path_str: str, access: int, flags: int, disposition: int = _OPEN_EXISTING
    ) -> int | None:
        handle = _KERNEL32.CreateFileW(
            path_str, access, _WIN_PIN_SHARE, None, disposition, flags, None
        )
        if handle == _INVALID_HANDLE_VALUE:
            return None
        return int(handle)

    def _win_get_file_id(handle: int) -> tuple[int, int, int] | None:
        info = _BY_HANDLE_FILE_INFORMATION()
        if not _KERNEL32.GetFileInformationByHandle(handle, ctypes.byref(info)):
            return None
        return (
            int(info.dwVolumeSerialNumber),
            int(info.nFileIndexHigh),
            int(info.nFileIndexLow),
        )

    def _win_write_all_and_flush(handle: int, payload: bytes) -> None:
        view = memoryview(payload)
        written_total = 0
        while written_total < len(view):
            chunk = bytes(view[written_total:])
            chunk_written = wintypes.DWORD(0)
            if (
                not _KERNEL32.WriteFile(
                    handle, chunk, len(chunk), ctypes.byref(chunk_written), None
                )
                or chunk_written.value == 0
            ):
                raise OSError(ctypes.get_last_error(), "No se pudo escribir el archivo de cookies.")
            written_total += int(chunk_written.value)
        if not _KERNEL32.FlushFileBuffers(handle):
            raise OSError(ctypes.get_last_error(), "No se pudo sincronizar el archivo de cookies.")

    def _win_open_for_delete(path_str: str, flags: int) -> int | None:
        for access in (
            _DELETE | _FILE_READ_ATTRIBUTES | _FILE_WRITE_ATTRIBUTES | _FILE_LIST_DIRECTORY,
            _DELETE | _FILE_READ_ATTRIBUTES | _FILE_LIST_DIRECTORY,
            _DELETE | _FILE_READ_ATTRIBUTES,
        ):
            handle = _win_open_handle(path_str, access, flags)
            if handle is not None:
                return handle
        return None

    def _win_close_handle(handle: int) -> None:
        _KERNEL32.CloseHandle(handle)

    def _win_get_attr_tag(handle: int) -> tuple[int, int] | None:
        info = _FILE_ATTRIBUTE_TAG_INFO()
        ok = _KERNEL32.GetFileInformationByHandleEx(
            handle, _FILE_ATTRIBUTE_TAG_INFO_CLASS, ctypes.byref(info), ctypes.sizeof(info)
        )
        if not ok:
            return None
        return int(info.FileAttributes), int(info.ReparseTag)

    def _win_get_mtime(handle: int) -> float | None:
        info = _FILE_BASIC_INFO()
        ok = _KERNEL32.GetFileInformationByHandleEx(
            handle, _FILE_BASIC_INFO_CLASS, ctypes.byref(info), ctypes.sizeof(info)
        )
        if not ok:
            return None
        return (int(info.LastWriteTime) - _WINDOWS_EPOCH_TICKS) / _TICKS_PER_SECOND

    def _win_final_path(handle: int) -> str | None:
        needed = _KERNEL32.GetFinalPathNameByHandleW(handle, None, 0, 0)
        if needed == 0:
            return None
        buf = ctypes.create_unicode_buffer(needed + 1)
        written = _KERNEL32.GetFinalPathNameByHandleW(handle, buf, needed + 1, 0)
        if written == 0 or written >= needed + 1:
            return None
        return buf.value

    def _win_is_direct_child(child_final: str, parent_final: str, root_final: str) -> bool:
        child_p = Path(child_final)
        parent_p = Path(parent_final)
        root_p = Path(root_final)
        return child_p != root_p and child_p.is_relative_to(root_p) and child_p.parent == parent_p

    def _win_list_names(dir_final: str) -> list[str]:
        try:
            with os.scandir(dir_final) as it:
                return [entry.name for entry in it]
        except OSError:
            return []

    def _win_delete_handle(handle: int, attrs: int) -> bool:
        disp_ex = _FILE_DISPOSITION_INFO_EX(_WIN_DELETE_EX_FLAGS)
        if _KERNEL32.SetFileInformationByHandle(
            handle, _FILE_DISPOSITION_INFO_EX_CLASS, ctypes.byref(disp_ex), ctypes.sizeof(disp_ex)
        ):
            return True
        if attrs & _FILE_ATTRIBUTE_READONLY:
            cleared = (attrs & ~_FILE_ATTRIBUTE_READONLY) or _FILE_ATTRIBUTE_NORMAL
            basic = _FILE_BASIC_INFO(0, 0, 0, 0, cleared)
            _KERNEL32.SetFileInformationByHandle(
                handle, _FILE_BASIC_INFO_CLASS, ctypes.byref(basic), ctypes.sizeof(basic)
            )
        disp = _FILE_DISPOSITION_INFO(True)
        return bool(
            _KERNEL32.SetFileInformationByHandle(
                handle, _FILE_DISPOSITION_INFO_CLASS, ctypes.byref(disp), ctypes.sizeof(disp)
            )
        )

    @contextmanager
    def _win_open_root_dir(root: Path) -> Iterator[str | None]:
        handle = _win_open_handle(
            str(root),
            _FILE_LIST_DIRECTORY | _FILE_READ_ATTRIBUTES,
            _FILE_FLAG_BACKUP_SEMANTICS,
        )
        if handle is None:
            yield None
            return
        try:
            attr_tag = _win_get_attr_tag(handle)
            if attr_tag is None or not (attr_tag[0] & _FILE_ATTRIBUTE_DIRECTORY):
                yield None
                return
            yield _win_final_path(handle)
        finally:
            _win_close_handle(handle)

    @contextmanager
    def _win_open_child_dir(parent_final: str, name: str, root_final: str) -> Iterator[str | None]:
        if not _is_single_component(name):
            yield None
            return
        handle = _win_open_handle(
            os.path.join(parent_final, name),
            _FILE_LIST_DIRECTORY | _FILE_READ_ATTRIBUTES,
            _FILE_FLAG_BACKUP_SEMANTICS | _FILE_FLAG_OPEN_REPARSE_POINT,
        )
        if handle is None:
            yield None
            return
        try:
            attr_tag = _win_get_attr_tag(handle)
            if attr_tag is None:
                yield None
                return
            attrs, tag = attr_tag
            if not (attrs & _FILE_ATTRIBUTE_DIRECTORY) or _win_is_reparse_link(attrs, tag):
                yield None
                return
            child_final = _win_final_path(handle)
            if child_final is None or not _win_is_direct_child(
                child_final, parent_final, root_final
            ):
                yield None
                return
            yield child_final
        finally:
            _win_close_handle(handle)

    def _win_rmtree_pinned(handle: int, dir_final: str, attrs: int, root_final: str) -> bool:
        for name in _win_list_names(dir_final):
            if not _is_single_component(name):
                continue
            child_h = _win_open_for_delete(
                os.path.join(dir_final, name),
                _FILE_FLAG_BACKUP_SEMANTICS | _FILE_FLAG_OPEN_REPARSE_POINT,
            )
            if child_h is None:
                continue
            try:
                child_attr_tag = _win_get_attr_tag(child_h)
                child_final = _win_final_path(child_h)
                if (
                    child_attr_tag is None
                    or child_final is None
                    or not _win_is_direct_child(child_final, dir_final, root_final)
                ):
                    continue
                c_attrs, c_tag = child_attr_tag
                if _win_is_reparse_link(c_attrs, c_tag):
                    _win_delete_handle(child_h, c_attrs)
                elif c_attrs & _FILE_ATTRIBUTE_DIRECTORY:
                    _win_rmtree_pinned(child_h, child_final, c_attrs, root_final)
                else:
                    _win_delete_handle(child_h, c_attrs)
            finally:
                _win_close_handle(child_h)
        return _win_delete_handle(handle, attrs)

    def _win_sweep_dirs_in(parent_final: str, root_final: str, prefix: str, cutoff: float) -> int:
        removed = 0
        for name in _win_list_names(parent_final):
            if not name.startswith(prefix) or not _is_single_component(name):
                continue
            handle = _win_open_for_delete(
                os.path.join(parent_final, name),
                _FILE_FLAG_BACKUP_SEMANTICS | _FILE_FLAG_OPEN_REPARSE_POINT,
            )
            if handle is None:
                continue
            try:
                attr_tag = _win_get_attr_tag(handle)
                if attr_tag is None:
                    continue
                attrs, tag = attr_tag
                if not (attrs & _FILE_ATTRIBUTE_DIRECTORY) or _win_is_reparse_link(attrs, tag):
                    continue
                child_final = _win_final_path(handle)
                if child_final is None or not _win_is_direct_child(
                    child_final, parent_final, root_final
                ):
                    continue
                mtime = _win_get_mtime(handle)
                if mtime is None or mtime >= cutoff:
                    continue
                if _win_rmtree_pinned(handle, child_final, attrs, root_final):
                    removed += 1
            finally:
                _win_close_handle(handle)
        return removed

    def _win_sweep_files_in(parent_final: str, root_final: str, prefix: str, cutoff: float) -> int:
        removed = 0
        for name in _win_list_names(parent_final):
            if not name.startswith(prefix) or not _is_single_component(name):
                continue
            handle = _win_open_for_delete(
                os.path.join(parent_final, name),
                _FILE_FLAG_OPEN_REPARSE_POINT,
            )
            if handle is None:
                continue
            try:
                attr_tag = _win_get_attr_tag(handle)
                if attr_tag is None:
                    continue
                attrs, tag = attr_tag
                if (attrs & _FILE_ATTRIBUTE_DIRECTORY) or _win_is_reparse_link(attrs, tag):
                    continue
                child_final = _win_final_path(handle)
                if child_final is None or not _win_is_direct_child(
                    child_final, parent_final, root_final
                ):
                    continue
                mtime = _win_get_mtime(handle)
                if mtime is None or mtime >= cutoff:
                    continue
                if _win_delete_handle(handle, attrs):
                    removed += 1
            finally:
                _win_close_handle(handle)
        return removed

    def _win_display_path(final_path: str) -> str:
        if final_path.startswith("\\\\?\\UNC\\"):
            short = "\\\\" + final_path[8:]
            return short if len(short) < 240 else final_path
        if final_path.startswith("\\\\?\\"):
            short = final_path[4:]
            return short if len(short) < 240 else final_path
        return final_path

    @contextmanager
    def private_session_cookies(
        data_dir: Path, cookie_text: str = "", *, mkdtemp=None
    ) -> Iterator[Path | None]:
        """Crea y escribe ``cookies.txt`` dentro de ``DATA_DIR/tmp/.session-*`` manteniendo
        anclados los handles de directorio y del propio archivo sin ``FILE_SHARE_DELETE``
        durante todo el ciclo de ejecución."""
        if not cookie_text:
            yield None
            return

        base = Path(data_dir)
        base.mkdir(parents=True, exist_ok=True)
        with _win_open_root_dir(base) as base_final:
            if base_final is None:
                raise RuntimeError("No se pudo abrir DATA_DIR de forma segura.")
            try:
                os.mkdir(os.path.join(base_final, "tmp"), 0o700)
            except FileExistsError:
                pass
            with _win_open_child_dir(base_final, "tmp", base_final) as tmp_final:
                if tmp_final is None:
                    raise RuntimeError(
                        "La carpeta temporal privada no es un directorio seguro dentro de DATA_DIR."
                    )
                make_dir = mkdtemp or tempfile.mkdtemp
                session_dir = make_dir(prefix=".session-", dir=_win_display_path(tmp_final))
                session_h = _win_open_for_delete(
                    session_dir,
                    _FILE_FLAG_BACKUP_SEMANTICS | _FILE_FLAG_OPEN_REPARSE_POINT,
                )
                if session_h is None:
                    raise RuntimeError("No se pudo asegurar la carpeta temporal de sesión.")
                session_attr_tag = _win_get_attr_tag(session_h)
                session_final = _win_final_path(session_h)
                if (
                    session_attr_tag is None
                    or session_final is None
                    or not (session_attr_tag[0] & _FILE_ATTRIBUTE_DIRECTORY)
                    or _win_is_reparse_link(session_attr_tag[0], session_attr_tag[1])
                    or not _win_is_direct_child(session_final, tmp_final, base_final)
                ):
                    _win_close_handle(session_h)
                    raise RuntimeError(
                        "La carpeta temporal de sesión apunta fuera de DATA_DIR/tmp."
                    )
                session_attrs = session_attr_tag[0]
                pin_h: int | None = None
                try:
                    cookie_target = os.path.join(session_final, "cookies.txt")
                    write_h = _win_open_handle(
                        cookie_target,
                        _FILE_READ_DATA | _FILE_WRITE_DATA | _FILE_READ_ATTRIBUTES,
                        _FILE_FLAG_OPEN_REPARSE_POINT,
                        disposition=_CREATE_NEW,
                    )
                    if write_h is None:
                        raise RuntimeError(
                            "No se pudo crear de forma exclusiva el archivo temporal de cookies."
                        )
                    try:
                        f_attr_tag = _win_get_attr_tag(write_h)
                        f_final = _win_final_path(write_h)
                        f_id = _win_get_file_id(write_h)
                        if (
                            f_attr_tag is None
                            or f_final is None
                            or f_id is None
                            or (f_attr_tag[0] & _FILE_ATTRIBUTE_DIRECTORY)
                            or _win_is_reparse_link(f_attr_tag[0], f_attr_tag[1])
                            or not _win_is_direct_child(f_final, session_final, tmp_final)
                        ):
                            raise RuntimeError(
                                "El archivo temporal de cookies apunta fuera de DATA_DIR/tmp."
                            )
                        _win_write_all_and_flush(write_h, cookie_text.encode("utf-8"))
                        # Abre un handle de anclaje sin FILE_SHARE_DELETE antes de soltar write_h:
                        # yt-dlp puede leer y reescribir cookies.txt, pero ningún proceso puede
                        # borrarlo, renombrarlo ni sustituirlo mientras dura la descarga.
                        pin_h = _win_open_handle(
                            f_final,
                            _FILE_READ_DATA | _FILE_READ_ATTRIBUTES,
                            _FILE_FLAG_OPEN_REPARSE_POINT,
                        )
                        if pin_h is None:
                            raise RuntimeError(
                                "No se pudo fijar el archivo temporal de cookies."
                            )
                        p_attr_tag = _win_get_attr_tag(pin_h)
                        p_final = _win_final_path(pin_h)
                        p_id = _win_get_file_id(pin_h)
                        if (
                            p_attr_tag is None
                            or p_final != f_final
                            or p_id != f_id
                            or (p_attr_tag[0] & _FILE_ATTRIBUTE_DIRECTORY)
                            or _win_is_reparse_link(p_attr_tag[0], p_attr_tag[1])
                        ):
                            raise RuntimeError(
                                "El archivo temporal de cookies cambió antes de iniciar yt-dlp."
                            )
                    finally:
                        _win_close_handle(write_h)
                    yield Path(_win_display_path(f_final))
                finally:
                    if pin_h is not None:
                        _win_close_handle(pin_h)
                    _win_rmtree_pinned(session_h, session_final, session_attrs, tmp_final)
                    _win_close_handle(session_h)

    def _sweep_platform(data_dir: Path, videos_path: Path | None, cutoff: float) -> int:
        removed = 0
        with _win_open_root_dir(data_dir) as data_final:
            if data_final is not None:
                with _win_open_child_dir(data_final, "tmp", data_final) as tmp_final:
                    if tmp_final is not None:
                        removed += _win_sweep_dirs_in(tmp_final, data_final, ".session-", cutoff)
                        removed += _win_sweep_dirs_in(
                            tmp_final, data_final, "zoom2txt-nlm-", cutoff
                        )

                with _win_open_child_dir(data_final, "sessions", data_final) as sessions_final:
                    if sessions_final is not None:
                        for perfil in _win_list_names(sessions_final):
                            with _win_open_child_dir(
                                sessions_final, perfil, data_final
                            ) as perfil_final:
                                if perfil_final is not None:
                                    removed += _win_sweep_files_in(
                                        perfil_final, data_final, ".cookies-", cutoff
                                    )

        if videos_path is not None:
            with _win_open_root_dir(videos_path) as videos_final:
                if videos_final is not None:
                    for perfil in _win_list_names(videos_final):
                        with _win_open_child_dir(
                            videos_final, perfil, videos_final
                        ) as perfil_final:
                            if perfil_final is None:
                                continue
                            for clase in _win_list_names(perfil_final):
                                with _win_open_child_dir(
                                    perfil_final, clase, videos_final
                                ) as clase_final:
                                    if clase_final is not None:
                                        removed += _win_sweep_dirs_in(
                                            clase_final, videos_final, ".session-", cutoff
                                        )
        return removed

else:
    import ctypes

    _POSIX_DIR_FLAGS = (
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    _POSIX_NOFOLLOW_DIR_FLAGS = _POSIX_DIR_FLAGS | getattr(os, "O_NOFOLLOW", 0)
    _POSIX_NOFOLLOW_FILE_FLAGS = (
        os.O_RDONLY
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    _O_PATH = getattr(os, "O_PATH", 0)
    _POSIX_NOFOLLOW_PATH_FLAGS = (
        (_O_PATH | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)) if _O_PATH else 0
    )

    try:
        _LIBC = ctypes.CDLL(None, use_errno=True)
    except (OSError, TypeError):
        _LIBC = None

    _RENAMEAT2 = (
        getattr(_LIBC, "renameat2", None)
        if _LIBC is not None and sys.platform.startswith("linux")
        else None
    )
    if _RENAMEAT2 is not None:
        _RENAMEAT2.argtypes = [
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_uint,
        ]
        _RENAMEAT2.restype = ctypes.c_int
    _RENAME_NOREPLACE = 1

    _RENAMEATX_NP = (
        getattr(_LIBC, "renameatx_np", None)
        if _LIBC is not None and sys.platform == "darwin"
        else None
    )
    if _RENAMEATX_NP is not None:
        _RENAMEATX_NP.argtypes = [
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_uint,
        ]
        _RENAMEATX_NP.restype = ctypes.c_int
    _RENAME_EXCL = 0x00000004

    _POSIX_NOREPLACE_UNSUPPORTED = frozenset(
        code
        for code in (
            errno.ENOSYS,
            errno.EINVAL,
            getattr(errno, "ENOTSUP", errno.EOPNOTSUPP),
            errno.EOPNOTSUPP,
        )
    )

    def _posix_rename_noreplace_syscall(parent_fd: int, src: str, dst: str) -> int:
        src_b = os.fsencode(src)
        dst_b = os.fsencode(dst)
        if _RENAMEAT2 is not None:
            ctypes.set_errno(0)
            if _RENAMEAT2(parent_fd, src_b, parent_fd, dst_b, _RENAME_NOREPLACE) == 0:
                return 0
            return ctypes.get_errno() or errno.EIO
        if _RENAMEATX_NP is not None:
            ctypes.set_errno(0)
            if _RENAMEATX_NP(parent_fd, src_b, parent_fd, dst_b, _RENAME_EXCL) == 0:
                return 0
            return ctypes.get_errno() or errno.EIO
        return errno.ENOSYS

    def _posix_stage_entry(parent_fd: int, name: str, prefix: str) -> str | None:
        """Mueve ``name`` a un nombre temporal privado dentro de ``parent_fd`` sin sobreescribir."""
        for _ in range(16):
            staged = f"{prefix}z2t-sweep-{os.getpid()}-{secrets.token_hex(12)}"
            err = _posix_rename_noreplace_syscall(parent_fd, name, staged)
            if err == 0:
                return staged
            if err == errno.EEXIST:
                continue
            if err in _POSIX_NOREPLACE_UNSUPPORTED:
                try:
                    os.lstat(staged, dir_fd=parent_fd)
                    continue
                except FileNotFoundError:
                    pass
                except OSError:
                    return None
                try:
                    os.rename(name, staged, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
                    return staged
                except OSError:
                    return None
            return None
        return None

    def _posix_restore_noreplace(parent_fd: int, staged: str, name: str, *, is_dir: bool) -> bool:
        """Restaura ``staged`` a ``name`` solo si ``name`` no fue recreado entre tanto."""
        err = _posix_rename_noreplace_syscall(parent_fd, staged, name)
        if err == 0:
            return True
        if err == errno.EEXIST:
            return False
        if err not in _POSIX_NOREPLACE_UNSUPPORTED:
            return False
        if not is_dir:
            link_kwargs: dict = {"src_dir_fd": parent_fd, "dst_dir_fd": parent_fd}
            if os.link in os.supports_follow_symlinks:
                link_kwargs["follow_symlinks"] = False
            try:
                os.link(staged, name, **link_kwargs)
            except OSError:
                return False
            try:
                os.unlink(staged, dir_fd=parent_fd)
            except OSError:
                pass
            return True
        try:
            os.lstat(name, dir_fd=parent_fd)
            return False
        except FileNotFoundError:
            pass
        except OSError:
            return False
        try:
            os.rename(staged, name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
            return True
        except OSError:
            return False

    def _posix_open_file_nofollow(parent_fd: int, name: str) -> int | None:
        try:
            return os.open(name, _POSIX_NOFOLLOW_FILE_FLAGS, dir_fd=parent_fd)
        except PermissionError:
            if _POSIX_NOFOLLOW_PATH_FLAGS:
                try:
                    return os.open(name, _POSIX_NOFOLLOW_PATH_FLAGS, dir_fd=parent_fd)
                except OSError:
                    return None
            return None
        except OSError:
            return None

    @contextmanager
    def _posix_open_root_dir(root: Path) -> Iterator[int | None]:
        try:
            fd = os.open(root, _POSIX_DIR_FLAGS)
        except OSError:
            yield None
            return
        try:
            try:
                st = os.fstat(fd)
            except OSError:
                st = None
            if st is None or not stat.S_ISDIR(st.st_mode):
                yield None
                return
            yield fd
        finally:
            os.close(fd)

    @contextmanager
    def _posix_open_child_dir(parent_fd: int, name: str) -> Iterator[int | None]:
        if not _is_single_component(name):
            yield None
            return
        try:
            fd = os.open(name, _POSIX_NOFOLLOW_DIR_FLAGS, dir_fd=parent_fd)
        except OSError:
            yield None
            return
        try:
            try:
                st = os.fstat(fd)
            except OSError:
                st = None
            if st is None or not stat.S_ISDIR(st.st_mode):
                yield None
                return
            yield fd
        finally:
            os.close(fd)

    def _posix_list_names(dir_fd: int) -> list[str]:
        try:
            return os.listdir(dir_fd)
        except OSError:
            return []

    def _posix_ensure_owner_rwx(dir_fd: int, dir_st: os.stat_result) -> None:
        if (dir_st.st_mode & 0o700) == 0o700 or not hasattr(os, "fchmod"):
            return
        if hasattr(os, "geteuid") and dir_st.st_uid != os.geteuid():
            return
        try:
            os.fchmod(dir_fd, (dir_st.st_mode & 0o777) | 0o700)
        except OSError:
            pass

    def _posix_empty_dir_fd(dir_fd: int, root_dev: int | None = None) -> bool:
        """Vacía ``dir_fd`` sin seguir enlaces ni cruzar puntos de montaje de otro volumen.

        Devuelve True si todo el contenido pudo borrarse; False si quedó algún obstáculo
        (por ejemplo, un punto de montaje de otro volumen).
        """
        try:
            dir_st = os.fstat(dir_fd)
        except OSError:
            return False
        if not stat.S_ISDIR(dir_st.st_mode):
            return False
        expected_dev = dir_st.st_dev if root_dev is None else root_dev
        if dir_st.st_dev != expected_dev:
            return False
        _posix_ensure_owner_rwx(dir_fd, dir_st)
        ok = True
        for name in _posix_list_names(dir_fd):
            if not _is_single_component(name):
                continue
            try:
                st = os.lstat(name, dir_fd=dir_fd)
            except OSError:
                ok = False
                continue
            if st.st_dev != expected_dev:
                ok = False
                continue
            if stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode):
                try:
                    sub_fd = os.open(name, _POSIX_NOFOLLOW_DIR_FLAGS, dir_fd=dir_fd)
                except OSError:
                    ok = False
                    continue
                try:
                    try:
                        sub_st = os.fstat(sub_fd)
                    except OSError:
                        ok = False
                        continue
                    if not stat.S_ISDIR(sub_st.st_mode) or sub_st.st_dev != expected_dev:
                        ok = False
                        continue
                    if not _posix_empty_dir_fd(sub_fd, expected_dev):
                        ok = False
                        continue
                finally:
                    os.close(sub_fd)
                try:
                    os.rmdir(name, dir_fd=dir_fd)
                except OSError:
                    ok = False
                    continue
            else:
                try:
                    os.unlink(name, dir_fd=dir_fd)
                except OSError:
                    ok = False
                    continue
        return ok

    def _posix_sweep_dirs_in(parent_fd: int, prefix: str, cutoff: float) -> int:
        removed = 0
        try:
            parent_st = os.fstat(parent_fd)
        except OSError:
            return 0
        for name in _posix_list_names(parent_fd):
            if not name.startswith(prefix) or not _is_single_component(name):
                continue
            try:
                target_fd = os.open(name, _POSIX_NOFOLLOW_DIR_FLAGS, dir_fd=parent_fd)
            except OSError:
                continue
            staged_to_remove: str | None = None
            restore_staged: str | None = None
            try:
                st = os.fstat(target_fd)
                if (
                    not stat.S_ISDIR(st.st_mode)
                    or st.st_dev != parent_st.st_dev
                    or st.st_mtime >= cutoff
                ):
                    continue
                staged = _posix_stage_entry(parent_fd, name, prefix)
                if staged is None:
                    continue
                try:
                    st2 = os.lstat(staged, dir_fd=parent_fd)
                except OSError:
                    continue
                if (
                    not stat.S_ISDIR(st2.st_mode)
                    or (st2.st_dev, st2.st_ino) != (st.st_dev, st.st_ino)
                    or st2.st_mtime >= cutoff
                ):
                    _posix_restore_noreplace(
                        parent_fd, staged, name, is_dir=stat.S_ISDIR(st2.st_mode)
                    )
                    continue
                if _posix_empty_dir_fd(target_fd, st.st_dev):
                    staged_to_remove = staged
                else:
                    restore_staged = staged
            except OSError:
                continue
            finally:
                os.close(target_fd)
            if staged_to_remove is not None:
                try:
                    os.rmdir(staged_to_remove, dir_fd=parent_fd)
                    removed += 1
                except OSError:
                    _posix_restore_noreplace(parent_fd, staged_to_remove, name, is_dir=True)
            elif restore_staged is not None:
                _posix_restore_noreplace(parent_fd, restore_staged, name, is_dir=True)
        return removed

    def _posix_sweep_files_in(parent_fd: int, prefix: str, cutoff: float) -> int:
        removed = 0
        try:
            parent_st = os.fstat(parent_fd)
        except OSError:
            return 0
        for name in _posix_list_names(parent_fd):
            if not name.startswith(prefix) or not _is_single_component(name):
                continue
            try:
                pre = os.lstat(name, dir_fd=parent_fd)
            except OSError:
                continue
            if (
                not stat.S_ISREG(pre.st_mode)
                or pre.st_dev != parent_st.st_dev
                or pre.st_mtime >= cutoff
            ):
                continue
            target_fd = _posix_open_file_nofollow(parent_fd, name)
            if target_fd is None:
                continue
            try:
                st = os.fstat(target_fd)
                if (
                    not stat.S_ISREG(st.st_mode)
                    or st.st_dev != parent_st.st_dev
                    or st.st_mtime >= cutoff
                ):
                    continue
                staged = _posix_stage_entry(parent_fd, name, prefix)
                if staged is None:
                    continue
                try:
                    st2 = os.lstat(staged, dir_fd=parent_fd)
                except OSError:
                    continue
                if (
                    not stat.S_ISREG(st2.st_mode)
                    or (st2.st_dev, st2.st_ino) != (st.st_dev, st.st_ino)
                    or st2.st_mtime >= cutoff
                ):
                    _posix_restore_noreplace(
                        parent_fd, staged, name, is_dir=stat.S_ISDIR(st2.st_mode)
                    )
                    continue
                try:
                    os.unlink(staged, dir_fd=parent_fd)
                    removed += 1
                except OSError:
                    continue
            except OSError:
                continue
            finally:
                os.close(target_fd)
        return removed

    @contextmanager
    def private_session_cookies(
        data_dir: Path, cookie_text: str = "", *, mkdtemp=None
    ) -> Iterator[Path | None]:
        """Crea y escribe ``cookies.txt`` directamente sobre descriptores ``dir_fd`` bajo
        ``DATA_DIR/tmp/.session-*`` sin re-resolver rutas intermedias."""
        del mkdtemp
        if not cookie_text:
            yield None
            return
        base = Path(data_dir)
        base.mkdir(parents=True, exist_ok=True)
        with _posix_open_root_dir(base) as base_fd:
            if base_fd is None:
                raise RuntimeError("No se pudo abrir DATA_DIR de forma segura.")
            base_st = os.fstat(base_fd)
            base_resolved = base.resolve(strict=True)
            base_resolved_st = os.stat(base_resolved)
            if (base_resolved_st.st_dev, base_resolved_st.st_ino) != (
                base_st.st_dev,
                base_st.st_ino,
            ):
                raise RuntimeError("No se pudo verificar DATA_DIR de forma segura.")
            try:
                os.mkdir("tmp", 0o700, dir_fd=base_fd)
            except FileExistsError:
                pass
            with _posix_open_child_dir(base_fd, "tmp") as tmp_fd:
                if tmp_fd is None:
                    raise RuntimeError(
                        "La carpeta temporal privada no es un directorio seguro dentro de DATA_DIR."
                    )
                tmp_st = os.fstat(tmp_fd)
                if (tmp_st.st_mode & 0o077) != 0 and hasattr(os, "fchmod"):
                    try:
                        os.fchmod(tmp_fd, 0o700)
                    except PermissionError as exc:
                        raise RuntimeError(
                            "La carpeta temporal privada no pertenece al usuario actual."
                        ) from exc
                    except OSError:
                        pass
                session_name = ""
                for _ in range(32):
                    candidate = f".session-{secrets.token_hex(8)}"
                    try:
                        os.mkdir(candidate, 0o700, dir_fd=tmp_fd)
                        session_name = candidate
                        break
                    except FileExistsError:
                        continue
                if not session_name:
                    raise RuntimeError("No se pudo crear la carpeta temporal de sesión.")
                staged_to_rmdir: str | None = None
                try:
                    with _posix_open_child_dir(tmp_fd, session_name) as session_fd:
                        if session_fd is None:
                            raise RuntimeError(
                                "No se pudo asegurar la carpeta temporal de sesión."
                            )
                        session_st = os.fstat(session_fd)
                        if session_st.st_dev != tmp_st.st_dev:
                            raise RuntimeError(
                                "La carpeta temporal de sesión apunta a otro volumen."
                            )
                        if (session_st.st_mode & 0o077) != 0 and hasattr(os, "fchmod"):
                            try:
                                os.fchmod(session_fd, 0o700)
                            except PermissionError as exc:
                                raise RuntimeError(
                                    "La carpeta temporal de sesión no es privada."
                                ) from exc
                            except OSError:
                                pass
                        created_file = False
                        try:
                            flags = (
                                os.O_WRONLY
                                | os.O_CREAT
                                | os.O_EXCL
                                | getattr(os, "O_NOFOLLOW", 0)
                                | getattr(os, "O_CLOEXEC", 0)
                            )
                            fd = os.open("cookies.txt", flags, 0o600, dir_fd=session_fd)
                            created_file = True
                            try:
                                file_st = os.fstat(fd)
                                if not stat.S_ISREG(file_st.st_mode):
                                    raise RuntimeError(
                                        "El archivo temporal de cookies no es un archivo regular."
                                    )
                                if (file_st.st_mode & 0o077) != 0 and hasattr(os, "fchmod"):
                                    try:
                                        os.fchmod(fd, 0o600)
                                    except OSError:
                                        pass
                                with os.fdopen(fd, "wb") as stream:
                                    fd = -1
                                    stream.write(cookie_text.encode("utf-8"))
                                    stream.flush()
                                    os.fsync(stream.fileno())
                            finally:
                                if fd >= 0:
                                    os.close(fd)
                            if hasattr(os, "fchmod"):
                                try:
                                    os.fchmod(session_fd, 0o500)
                                except OSError:
                                    pass
                            tmp_path = base_resolved / "tmp"
                            session_path = tmp_path / session_name
                            plain = session_path / "cookies.txt"
                            try:
                                cur_tmp = os.lstat(tmp_path)
                                cur_session = os.lstat(session_path)
                                cur_file = os.lstat(plain)
                            except OSError as exc:
                                raise RuntimeError(
                                    "La carpeta temporal de cookies cambió antes de iniciar yt-dlp."
                                ) from exc
                            if (
                                not stat.S_ISDIR(cur_tmp.st_mode)
                                or (cur_tmp.st_dev, cur_tmp.st_ino)
                                != (tmp_st.st_dev, tmp_st.st_ino)
                                or not stat.S_ISDIR(cur_session.st_mode)
                                or (cur_session.st_dev, cur_session.st_ino)
                                != (session_st.st_dev, session_st.st_ino)
                                or not stat.S_ISREG(cur_file.st_mode)
                                or (cur_file.st_dev, cur_file.st_ino)
                                != (file_st.st_dev, file_st.st_ino)
                            ):
                                raise RuntimeError(
                                    "La carpeta temporal de cookies cambió antes de iniciar yt-dlp."
                                )
                            yield plain
                        finally:
                            if hasattr(os, "fchmod"):
                                try:
                                    os.fchmod(session_fd, 0o700)
                                except OSError:
                                    pass
                            staged = _posix_stage_entry(tmp_fd, session_name, ".session-")
                            if staged is not None:
                                try:
                                    st2 = os.lstat(staged, dir_fd=tmp_fd)
                                except OSError:
                                    st2 = None
                                if (
                                    st2 is not None
                                    and stat.S_ISDIR(st2.st_mode)
                                    and (st2.st_dev, st2.st_ino)
                                    == (session_st.st_dev, session_st.st_ino)
                                ):
                                    staged_to_rmdir = staged
                                elif st2 is not None:
                                    _posix_restore_noreplace(
                                        tmp_fd,
                                        staged,
                                        session_name,
                                        is_dir=stat.S_ISDIR(st2.st_mode),
                                    )
                            if staged_to_rmdir is not None or created_file:
                                _posix_empty_dir_fd(session_fd, session_st.st_dev)
                finally:
                    if staged_to_rmdir is not None:
                        try:
                            os.rmdir(staged_to_rmdir, dir_fd=tmp_fd)
                        except OSError:
                            pass

    def _sweep_platform(data_dir: Path, videos_path: Path | None, cutoff: float) -> int:
        removed = 0
        with _posix_open_root_dir(data_dir) as data_fd:
            if data_fd is not None:
                with _posix_open_child_dir(data_fd, "tmp") as tmp_fd:
                    if tmp_fd is not None:
                        removed += _posix_sweep_dirs_in(tmp_fd, ".session-", cutoff)
                        removed += _posix_sweep_dirs_in(tmp_fd, "zoom2txt-nlm-", cutoff)

                with _posix_open_child_dir(data_fd, "sessions") as sessions_fd:
                    if sessions_fd is not None:
                        for perfil in _posix_list_names(sessions_fd):
                            with _posix_open_child_dir(sessions_fd, perfil) as perfil_fd:
                                if perfil_fd is not None:
                                    removed += _posix_sweep_files_in(
                                        perfil_fd, ".cookies-", cutoff
                                    )

        if videos_path is not None:
            with _posix_open_root_dir(videos_path) as videos_fd:
                if videos_fd is not None:
                    for perfil in _posix_list_names(videos_fd):
                        with _posix_open_child_dir(videos_fd, perfil) as perfil_fd:
                            if perfil_fd is None:
                                continue
                            for clase in _posix_list_names(perfil_fd):
                                with _posix_open_child_dir(perfil_fd, clase) as clase_fd:
                                    if clase_fd is not None:
                                        removed += _posix_sweep_dirs_in(
                                            clase_fd, ".session-", cutoff
                                        )
        return removed


def sweep_stale_secrets(
    settings,
    now: float | None = None,
    max_age: float = 6 * 3600,
) -> int:
    """Elimina carpetas y archivos temporales de sesión/cookies más antiguos que ``max_age``.

    Lee ``config.DATA_DIR`` en el momento de la llamada y borra únicamente entradas cuyo
    ``mtime`` sea anterior a ``now - max_age``, manteniendo abiertos los identificadores
    de cada directorio y validando ubicación y antigüedad sobre el mismo handle/descriptor
    sin seguir enlaces simbólicos ni uniones de Windows:
    - ``DATA_DIR / 'tmp' / '.session-*'`` (carpetas)
    - ``DATA_DIR / 'tmp' / 'zoom2txt-nlm-*'`` (carpetas temporales de subida a NotebookLM)
    - ``videos_dir / '*' / '*' / '.session-*'`` (carpetas heredadas)
    - ``DATA_DIR / 'sessions' / '*' / '.cookies-*'`` (archivos)
    """
    current = time.time() if now is None else float(now)
    cutoff = current - float(max_age)
    data_dir = Path(config.DATA_DIR)
    videos_dir = getattr(settings, "videos_dir", None) if settings is not None else None
    videos_path = Path(videos_dir) if videos_dir else None
    return _sweep_platform(data_dir, videos_path, cutoff)
