"""Recherche de la vraie adresse RGPD d'une entreprise, au lieu de deviner dpo@domaine.

Deux sources, dans l'ordre :
1. la base ouverte de datarequests.org (licence CC0), qui recense l'adresse « données personnelles »
   de milliers d'entreprises grand public (téléchargée une fois, gardée en cache 30 jours) ;
2. la politique de confidentialité du site de l'entreprise : l'outil ouvre la page d'accueil, suit les
   liens « confidentialité », « données personnelles », « RGPD », « mentions légales »… et y relève
   les adresses de type dpo@, privacy@, rgpd@.
"""

from __future__ import annotations

import json
import re
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from html import unescape
from pathlib import Path
from urllib.parse import urljoin, urlparse

from . import brokers as brokers_mod
from . import netutil
from .mailbox import registrable_domain

CACHE_DAYS = 30
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36"

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
# adresses dédiées aux données personnelles, classées par niveaux de spécificité décroissante
PRIVACY_TIERS = (
    re.compile(r"(dpo|dpd)", re.I),
    re.compile(r"(rgpd|gdpr|cnil|informatique[._-]?libertes)", re.I),
    re.compile(r"(privacy|privacidad|datenschutz|dataprotection|data[._-]?protection|"
               r"donnees|données|personaldata|data[._-]?privacy|vieprivee|confidentialite)", re.I),
    re.compile(r"(legal|juridique)", re.I),
)
PRIVACY_LINK = re.compile(r"(confidentialit|privacy|donnees[-_]?personnelles|données[-_ ]?personnelles|rgpd|gdpr|"
                          r"vie[-_ ]?priv|mentions[-_ ]?legales|mentions[-_ ]?légales|legal|datenschutz|cookies?)", re.I)
FORM_LINK = re.compile(r"(dsar|privacy[-_]?(?:request|portal|center|centre|form)|data[-_]?subject|"
                       r"opt[-_]?out|remove|deletion|onetrust|trustarc|transcend|datagrail|yourprivacychoices)", re.I)
FALLBACK_PATHS = ("/privacy", "/privacy-policy", "/politique-de-confidentialite", "/donnees-personnelles",
                  "/mentions-legales", "/legal", "/rgpd", "/gdpr", "/contact")
IGNORED = re.compile(r"(\.png|\.jpg|\.gif|\.webp|\.svg|example\.|sentry|wixpress|@2x)", re.I)


# ---------------------------------------------------------------- datarequests.org

def load_index(cache: Path, download=brokers_mod.download_records) -> dict[str, dict]:
    """Domaine -> {"email", "name"} d'après datarequests.org (cache local de 30 jours)."""
    if cache.exists() and time.time() - cache.stat().st_mtime < CACHE_DAYS * 86400:
        return json.loads(cache.read_text(encoding="utf-8"))
    index: dict[str, dict] = {}
    for r in download():
        email = (r.get("email") or "").strip()
        if not email or "@" not in email:
            continue
        entry = {"email": email, "name": r.get("name", "")}
        domains = {registrable_domain(email.rsplit("@", 1)[1])}
        web = r.get("web") or ""
        if web:
            host = urlparse(web if "://" in web else "https://" + web).hostname or ""
            domains.add(registrable_domain(host))
        for d in domains:
            if d and d not in index:
                index[d] = entry
    cache.write_text(json.dumps(index, ensure_ascii=False), encoding="utf-8")
    return index


# ---------------------------------------------------------------- site de l'entreprise

def _get(url: str, timeout: int = 10) -> tuple[str, str]:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "fr-FR,fr;q=0.9,en;q=0.6"})
    with netutil.safe_urlopen(req, timeout=timeout) as resp:
        ctype = resp.headers.get("Content-Type", "")
        if "html" not in ctype and "text" not in ctype:
            return resp.geturl(), ""
        return resp.geturl(), resp.read(800_000).decode(resp.headers.get_content_charset() or "utf-8", "replace")


def emails_in(html: str) -> list[str]:
    text = re.sub(r"\s*[\[(]\s*(?:at|arobase)\s*[\])]\s*", "@", unescape(html), flags=re.I)
    text = re.sub(r"\s*[\[(]\s*(?:dot|point)\s*[\])]\s*", ".", text, flags=re.I).replace("%40", "@")
    found = []
    for e in EMAIL_RE.findall(text):
        e = e.strip(".").lower()
        if not IGNORED.search(e) and e not in found:
            found.append(e)
    return found


def privacy_links(base_url: str, html: str, limit: int = 4) -> list[str]:
    base_domain = registrable_domain(urlparse(base_url).hostname or "")
    links = []
    for href, label in re.findall(r'<a[^>]+href=["\']([^"\'#]+)["\'][^>]*>(.*?)</a>', html, re.I | re.S):
        label = re.sub(r"<[^>]+>", " ", label)
        if PRIVACY_LINK.search(href) or PRIVACY_LINK.search(label):
            url = urljoin(base_url, href.strip())
            if not netutil.is_http_url(url):
                continue
            target_domain = registrable_domain(urlparse(url).hostname or "")
            if base_domain and target_domain != base_domain:
                continue
            if url not in links:
                links.append(url)
    # les pages « confidentialité / données personnelles » avant « mentions légales » et « cookies »
    links.sort(key=lambda u: (not re.search(r"confidentialit|privacy|donnees|données|rgpd|gdpr", u, re.I),
                              bool(re.search(r"cookie", u, re.I))))
    return links[:limit]


def best_privacy_email(emails: list[str], domain: str, *, extra_domains: set[str] | None = None,
                       exclude: set[str] | None = None) -> str | None:
    """Adresse « données personnelles » la plus probable, appartenant à l'entreprise."""
    own_domains = {domain.lower()} | {d.lower() for d in (extra_domains or set()) if d}
    excluded = {e.lower() for e in (exclude or set()) if e}

    def score(e: str):
        if e.lower() in excluded:
            return None
        local, _, dom = e.partition("@")
        for rank, pat in enumerate(PRIVACY_TIERS):
            m = pat.search(local)
            if m:
                own = registrable_domain(dom) in own_domains
                return (own, -rank, -m.start(), -len(local))
        return None
    scored = [(score(e), e) for e in emails]
    scored = [(s, e) for s, e in scored if s is not None]
    return max(scored)[1] if scored else None


def _privacy_form_in(base_url: str, html: str) -> str:
    for href, label in re.findall(r'<a[^>]+href=["\']([^"\'#]+)["\'][^>]*>(.*?)</a>', html, re.I | re.S):
        label = re.sub(r"<[^>]+>", " ", label)
        url = urljoin(base_url, href.strip())
        if netutil.is_http_url(url) and (FORM_LINK.search(url) or FORM_LINK.search(label)):
            return url
    return ""


def _inspect_website(domain: str, get=_get, *, web: str = "",
                     exclude: set[str] | None = None) -> tuple[str | None, str, str]:
    """Explore le site (en suivant les redirections de marque) et renvoie (email, final_domain, form_url)."""
    starts = []
    if web and netutil.is_http_url(web):
        starts.append(web.strip())
    for s in (f"https://www.{domain}/", f"https://{domain}/"):
        if s not in starts:
            starts.append(s)

    url, first_html = "", ""
    for start in starts:
        try:
            url, first_html = get(start)
            if first_html:
                break
        except Exception:
            continue
    if not first_html:
        return None, domain, ""

    final_domain = registrable_domain(urlparse(url).hostname or "") or domain
    extra = {final_domain}
    emails = emails_in(first_html)
    form_url = _privacy_form_in(url, first_html)
    found = best_privacy_email(emails, domain, extra_domains=extra, exclude=exclude)
    if found:
        return found, final_domain, form_url

    to_visit = privacy_links(url, first_html)
    if not to_visit:
        origin = f"{urlparse(url).scheme}://{urlparse(url).netloc}"
        to_visit = [origin + p for p in FALLBACK_PATHS[:6]]
    for link in to_visit:
        try:
            link_url, html = get(link)
        except Exception:
            continue
        if not html:
            continue
        if not form_url:
            form_url = _privacy_form_in(link_url, html)
        emails += [e for e in emails_in(html) if e not in emails]
        found = best_privacy_email(emails, domain, extra_domains=extra, exclude=exclude)
        if found and registrable_domain(found.split("@")[1]) in ({domain} | extra):
            return found, final_domain, form_url
    return best_privacy_email(emails, domain, extra_domains=extra, exclude=exclude), final_domain, form_url


def from_website(domain: str, get=_get, *, web: str = "", exclude: set[str] | None = None) -> str | None:
    email_found, _, _ = _inspect_website(domain, get, web=web, exclude=exclude)
    return email_found


def _local_catalog_email(domains: set[str], exclude: set[str]) -> tuple[str, str] | None:
    """Cherche dans les brokers déjà connus en local (curated puis snapshot)."""
    try:
        loaded = brokers_mod.load_brokers()
    except Exception:
        return None
    for src, label in (("curated", "liste vérifiée"), ("datenanfragen", "datarequests.org")):
        for b in loaded:
            if b.source != src:
                continue
            e = b.email.strip().lower()
            if e in exclude:
                continue
            b_doms = {registrable_domain(b.domain)}
            if b.web:
                h = urlparse(b.web if "://" in b.web else "https://" + b.web).hostname or ""
                if h:
                    b_doms.add(registrable_domain(h))
            if b_doms & domains:
                return b.email.strip(), label
    return None


def find_replacement(domain: str, failed_emails: set[str] | None = None, *, web: str = "",
                     cache: Path | None = None, download=brokers_mod.download_records,
                     get=_get) -> dict:
    """Cherche la vraie adresse RGPD (ou un formulaire) d'une entreprise dont l'adresse a rebondi."""
    excluded = {e.strip().lower() for e in (failed_emails or set()) if e}
    domains = {registrable_domain(domain)}
    if web and netutil.is_http_url(web):
        h = urlparse(web).hostname or ""
        if h:
            domains.add(registrable_domain(h))
    domains.discard("")

    local_hit = _local_catalog_email(domains, excluded)
    if local_hit:
        return {"email": local_hit[0], "source": local_hit[1], "form_url": ""}

    if cache is not None:
        try:
            index = load_index(cache, download)
        except Exception:
            index = {}
        for d in domains:
            entry = index.get(d)
            if entry and entry.get("email", "").strip().lower() not in excluded:
                return {"email": entry["email"].strip(), "source": "datarequests.org", "form_url": ""}

    email_found, final_dom, form_url = _inspect_website(domain, get, web=web, exclude=excluded)
    if email_found:
        src = f"site de l'entreprise ({final_dom})" if final_dom != domain else "site de l'entreprise"
        return {"email": email_found, "source": src, "form_url": form_url}
    return {"email": "", "source": "", "form_url": form_url}


# ---------------------------------------------------------------- recherche groupée

def find(domains: list[str], cache: Path, progress=None, download=brokers_mod.download_records,
         get=_get, max_workers: int = 6) -> dict[str, tuple[str, str]]:
    """Domaine -> (adresse, source) pour les domaines dont une adresse a été trouvée."""
    found: dict[str, tuple[str, str]] = {}
    try:
        index = load_index(cache, download)
    except Exception:
        index = {}
    total = len(domains)
    done = 0
    to_crawl: list[str] = []
    for d in domains:
        if d in index:
            found[d] = (index[d]["email"], "datarequests.org")
            done += 1
            if progress:
                progress(done, total, d)
        else:
            to_crawl.append(d)

    def _lookup(dom: str) -> tuple[str, str | None]:
        try:
            return dom, from_website(dom, get)
        except Exception:
            return dom, None

    if to_crawl:
        workers = max(1, min(max_workers, len(to_crawl)))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = [pool.submit(_lookup, d) for d in to_crawl]
            for fut in as_completed(futs):
                d, e = fut.result()
                if e:
                    found[d] = (e, "site de l'entreprise")
                done += 1
                if progress:
                    progress(done, total, d)
    return found
