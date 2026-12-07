"""Lecture du mot de passe d'application dans le coffre chiffré du système
(Gestionnaire d'identification Windows ou Trousseau d'accès macOS).

Windows :
  cmdkey /generic:Ghost-in-town /user:adresse@gmail.com /pass
macOS :
  security add-generic-password -U -s Ghost-in-town -a adresse@gmail.com -w

Le mot de passe est alors chiffré par le système et lié à la session de l'utilisateur, au lieu
d'être écrit en clair dans config.toml. Bibliothèque standard uniquement.
"""

from __future__ import annotations

import os
import subprocess
import sys

DEFAULT_TARGETS = ("Ghost-in-town", "Ghost in town", "GhostInTown", "ghost_in_town")
CRED_TYPE_GENERIC = 1


def decode_blob(blob: bytes) -> str:
    """Le gestionnaire (interface et cmdkey) enregistre en UTF-16 ; d'autres outils en UTF-8."""
    if not blob:
        return ""
    if len(blob) % 2 == 0 and blob[1::2].count(0) >= len(blob) // 4:
        try:
            return blob.decode("utf-16-le").strip("\x00").strip()
        except UnicodeDecodeError:
            pass
    return blob.decode("utf-8", "replace").strip("\x00").strip()


def read_generic(target: str) -> str | None:
    """Mot de passe générique dans le coffre système (Windows Credential Manager ou macOS Keychain)."""
    if os.name == "posix" and sys.platform == "darwin":
        try:
            res = subprocess.run(
                ["security", "find-generic-password", "-s", target, "-w"],
                capture_output=True, text=True, timeout=5,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        val = (res.stdout or "").strip()
        return val if res.returncode == 0 and val else None
    if os.name != "nt":
        return None
    import ctypes
    from ctypes import wintypes

    class CREDENTIAL(ctypes.Structure):
        _fields_ = [("Flags", wintypes.DWORD), ("Type", wintypes.DWORD), ("TargetName", wintypes.LPWSTR),
                    ("Comment", wintypes.LPWSTR), ("LastWritten", wintypes.FILETIME),
                    ("CredentialBlobSize", wintypes.DWORD),
                    ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
                    ("Persist", wintypes.DWORD), ("AttributeCount", wintypes.DWORD),
                    ("Attributes", ctypes.c_void_p), ("TargetAlias", wintypes.LPWSTR),
                    ("UserName", wintypes.LPWSTR)]

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    cred_read = advapi32.CredReadW
    cred_read.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                          ctypes.POINTER(ctypes.POINTER(CREDENTIAL))]
    cred_read.restype = wintypes.BOOL
    cred_free = advapi32.CredFree
    cred_free.argtypes = [ctypes.c_void_p]

    pcred = ctypes.POINTER(CREDENTIAL)()
    if not cred_read(target, CRED_TYPE_GENERIC, 0, ctypes.byref(pcred)):
        return None  # introuvable (ou accès refusé)
    try:
        c = pcred.contents
        blob = ctypes.string_at(c.CredentialBlob, c.CredentialBlobSize) if c.CredentialBlobSize else b""
    finally:
        cred_free(pcred)
    return decode_blob(blob)


def find_password(targets=DEFAULT_TARGETS) -> str:
    """Cherche le mot de passe sous les noms d'adresse usuels ; espaces retirés (Google les affiche par blocs)."""
    for t in targets:
        try:
            pw = read_generic(t)
        except OSError:
            pw = None
        if pw:
            return pw.replace(" ", "")
    return ""
