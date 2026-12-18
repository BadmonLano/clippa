"""Local-only token storage.

On Windows the tokens are encrypted with DPAPI (CryptProtectData, tied to this
Windows user account), so the file is useless if copied to another PC or user.
On other systems (only used for development/tests) it falls back to a
file readable only by the current user, with a warning.
The file lives in data/ which is gitignored. Tokens are never printed.
"""
from __future__ import annotations

import base64
import json
import os
import sys

import debuglog
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
TOKEN_FILE = DATA_DIR / "tokens.dat"
_ENTROPY = b"clip-puller-v1"


class TokenStoreError(Exception):
    pass


if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    class _BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    _crypt32 = ctypes.windll.crypt32
    _kernel32 = ctypes.windll.kernel32
    _crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_BLOB), wintypes.LPCWSTR, ctypes.POINTER(_BLOB),
        ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_BLOB)]
    _crypt32.CryptProtectData.restype = wintypes.BOOL
    _crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_BLOB), ctypes.c_void_p, ctypes.POINTER(_BLOB),
        ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_BLOB)]
    _crypt32.CryptUnprotectData.restype = wintypes.BOOL
    _kernel32.LocalFree.argtypes = [ctypes.c_void_p]

    def _blob(data: bytes):
        buf = ctypes.create_string_buffer(data, len(data))
        return _BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf

    def _protect(data: bytes) -> bytes:
        inp, _b1 = _blob(data)
        ent, _b2 = _blob(_ENTROPY)
        out = _BLOB()
        if not _crypt32.CryptProtectData(ctypes.byref(inp), "clip-puller", ctypes.byref(ent),
                                         None, None, 0x1, ctypes.byref(out)):  # UI_FORBIDDEN
            raise TokenStoreError(f"Windows DPAPI encrypt failed (error {ctypes.GetLastError()})")
        try:
            return ctypes.string_at(out.pbData, out.cbData)
        finally:
            _kernel32.LocalFree(out.pbData)

    def _unprotect(data: bytes) -> bytes:
        inp, _b1 = _blob(data)
        ent, _b2 = _blob(_ENTROPY)
        out = _BLOB()
        if not _crypt32.CryptUnprotectData(ctypes.byref(inp), None, ctypes.byref(ent),
                                           None, None, 0x1, ctypes.byref(out)):
            raise TokenStoreError(
                "Couldn't decrypt the saved sign-in (it was made by another Windows user or PC). "
                "Run Set up / Sign in again.")
        try:
            return ctypes.string_at(out.pbData, out.cbData)
        finally:
            _kernel32.LocalFree(out.pbData)

    ENCRYPTED = True
else:
    def _protect(data: bytes) -> bytes:
        return b"PLAIN1" + base64.b64encode(data)

    def _unprotect(data: bytes) -> bytes:
        if not data.startswith(b"PLAIN1"):
            raise TokenStoreError("Saved sign-in was encrypted on Windows; sign in again here.")
        return base64.b64decode(data[6:])

    ENCRYPTED = False


def save(tokens: dict, path: Path | None = None) -> None:
    path = path or TOKEN_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    blob = _protect(json.dumps(tokens).encode("utf-8"))
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(blob)
    if not ENCRYPTED:
        try:
            os.chmod(tmp, 0o600)
        except OSError as e:
            debuglog.app_debug('chmod on token temp skipped: %s', type(e).__name__)
    os.replace(tmp, path)


def load(path: Path | None = None) -> dict | None:
    path = path or TOKEN_FILE
    if not path.exists():
        return None
    try:
        return json.loads(_unprotect(path.read_bytes()).decode("utf-8"))
    except TokenStoreError:
        raise
    except Exception as e:
        raise TokenStoreError(f"Saved sign-in file is damaged ({type(e).__name__}). Sign in again.") from None


def clear(path: Path | None = None) -> bool:
    path = path or TOKEN_FILE
    if path.exists():
        path.unlink()
        return True
    return False
