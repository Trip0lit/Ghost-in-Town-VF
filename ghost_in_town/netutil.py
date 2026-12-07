"""Validation d'URL et requêtes HTTP sécurisées (protection SSRF, bibliothèque standard)."""

from __future__ import annotations

import ipaddress
import socket
import urllib.error
import urllib.request
from urllib.parse import urlparse


def is_http_url(url: str | None, *, https_only: bool = False) -> bool:
    """Vrai si `url` est une URL http(s) syntaxiquement valide avec un nom d'hôte."""
    if not url:
        return False
    p = urlparse(str(url).strip())
    allowed = ("https",) if https_only else ("http", "https")
    return p.scheme.lower() in allowed and bool(p.hostname)


def is_public_host(host: str | None) -> bool:
    """Vrai si toutes les adresses IP résolues pour `host` sont publiques (globales)."""
    if not host:
        return False
    h = host.strip("[]").lower()
    if h in ("localhost",) or h.endswith(".local") or h.endswith(".internal"):
        return False
    try:
        ip = ipaddress.ip_address(h)
        return ip.is_global
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(h, None, type=socket.SOCK_STREAM)
    except OSError:
        return False
    if not infos:
        return False
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0].split("%", 1)[0])
        except ValueError:
            return False
        if not ip.is_global:
            return False
    return True


def validate_public_url(url: str, *, https_only: bool = False) -> str:
    """Valide schéma et hôte public ; lève ValueError en cas de refus."""
    u = str(url or "").strip()
    if not is_http_url(u, https_only=https_only):
        raise ValueError("URL refusée (schéma non autorisé).")
    host = urlparse(u).hostname
    if not is_public_host(host):
        raise ValueError(f"Hôte non autorisé ou privé : {host}")
    return u


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, *, https_only: bool = False):
        super().__init__()
        self._https_only = https_only

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        validate_public_url(newurl, https_only=self._https_only)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def safe_urlopen(req: urllib.request.Request | str, *, timeout: int = 15, https_only: bool = False):
    """Ouvre une URL publique en vérifiant l'URL initiale et chaque redirection."""
    url = req.full_url if isinstance(req, urllib.request.Request) else str(req)
    validate_public_url(url, https_only=https_only)
    opener = urllib.request.build_opener(_SafeRedirectHandler(https_only=https_only))
    return opener.open(req, timeout=timeout)
