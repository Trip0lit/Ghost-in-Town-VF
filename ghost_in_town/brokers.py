"""Liste des data brokers.

Source principale : la base ouverte de datarequests.org / datenanfragen.de
(https://github.com/datenanfragen/data, licence CC0). On n'en garde que les
entreprises pertinentes pour la France qui acceptent les demandes par email.
Vous pouvez ajouter vos propres entreprises dans un fichier CSV (voir README).
"""

from __future__ import annotations

import csv
import io
import json
import re
import urllib.error
import urllib.request
import zipfile
from dataclasses import asdict, dataclass
from pathlib import Path
from urllib.parse import urlparse

SNAPSHOT = Path(__file__).parent / "data" / "brokers.json"
# Ajouts vérifiés à la main (brokers français absents de la base datarequests.org) :
# fichier séparé, non écrasé par « brokers --update ».
CURATED = Path(__file__).parent / "data" / "curated_brokers.json"
# Courtiers européens vérifiés (pack activable)
EU_SNAPSHOT = Path(__file__).parent / "data" / "eu_brokers.json"
# Registre officiel des data brokers de Californie (CPPA, pack activable)
CPPA_SNAPSHOT = Path(__file__).parent / "data" / "cppa_brokers.json"
# Grandes plateformes grand public (liens export/suppression + mode « garder mon compte »)
PLATFORMS_SNAPSHOT = Path(__file__).parent / "data" / "platforms.json"
# Entreprises qui n'acceptent pas l'email (formulaire web ou courrier) : démarches à faire soi-même
MANUAL_SNAPSHOT = Path(__file__).parent / "data" / "manual_brokers.json"
CURATED_MANUAL = Path(__file__).parent / "data" / "curated_manual.json"
# Fiches inexploitables ou entreprises disparues (relecture manuelle)
MANUAL_EXCLUDE = {
    "informationgroup",  # pas de lien vers l'entreprise
    "nugg-ad",           # entreprise fermée
    "orionjobs",         # agence d'emploi, pas un courtier en données
    "oracle",            # activité publicitaire fermée en 2024
    "google",            # comptes personnels : une demande d'effacement les supprimerait
    "oculuscom",         # Meta (Facebook, Instagram, WhatsApp) : idem
}
DATENANFRAGEN_ZIP = "https://codeload.github.com/datenanfragen/data/zip/refs/heads/master"
CPPA_REGISTRY_URL = "https://cppa.ca.gov/data_broker_registry/registry.csv"

DEFAULT_CATEGORIES = ["addresses", "credit agency", "collection agency", "ads"]
DEFAULT_COUNTRIES = ["fr", "all"]


# Catégories indiquant un service grand public où l'on peut avoir un compte : une demande
# d'effacement de « toutes les données » peut alors entraîner la suppression du compte.
CONSUMER_CATEGORIES = {"social media", "entertainment", "commerce", "telecommunication",
                       "travel", "finance", "health", "school"}
# Services grand public que la base ne classe que comme publicité (relecture manuelle de la liste)
ACCOUNT_RISK_EXTRA = {
    "sendinblue",            # Brevo : service d'emailing
    "duckduckgo",            # adresses @duck.com (Email Protection)
    "roku",                  # comptes de streaming
    "trustpilot",            # comptes et avis
    "united-internet-media", # groupe GMX, WEB.DE, mail.com
    "ziff-davis",            # IGN, Mashable, Speedtest, PCMag
    "rakutenmarketing",      # groupe Rakuten (Rakuten France, Kobo)
    "burda-forward",         # Focus, Chip
    "spot-im",               # OpenWeb : comptes de commentaires
    "meapp",                 # application « Me » (identification d'appels)
}
ACCOUNT_RISK_EXEMPT = {"amazinghiring", "growbots", "neustar"}   # bases B2B, pas de compte utilisateur


@dataclass
class Broker:
    slug: str
    name: str
    email: str
    web: str = ""
    categories: str = ""
    language: str = "en"
    source: str = "datenanfragen"
    export_url: str = ""
    delete_url: str = ""

    @property
    def domain(self) -> str:
        return self.email.rsplit("@", 1)[-1].lower()

    @property
    def account_risk(self) -> bool:
        """Vrai si l'entreprise propose aussi un service où vous pourriez avoir un compte."""
        if self.source == "custom":
            return False  # ajoutée par vous : vous savez ce que vous faites
        if self.source == "platform":
            return True
        if self.slug in ACCOUNT_RISK_EXTRA:
            return True
        cats = set(self.categories.split(",")) if self.categories else set()
        return bool(cats & CONSUMER_CATEGORIES) and self.slug not in ACCOUNT_RISK_EXEMPT


_LEGAL_SUFFIX_RE = re.compile(
    r"\b(?:inc|incorporated|llc|corp|corporation|co|company|ltd|limited|lp|llp|plc|"
    r"gmbh|bv|sas|sasu|sa|sarl|srl|slu|ag|kg|the)\b"
)
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def name_key(name: str) -> str:
    """Normalise un nom d'entreprise pour dédupliquer entre registres (ex. 'Acme Inc.' == 'ACME LLC')."""
    text = re.sub(r"\bd/?b/?a\b.*$", "", str(name or "").lower())
    text = re.sub(r"[^a-z0-9 ]", " ", text)
    text = _LEGAL_SUFFIX_RE.sub(" ", text)
    return " ".join(text.split())


def _clean_email(value: str) -> str:
    m = _EMAIL_RE.search(str(value or ""))
    return m.group(0).lower() if m else ""


def _clean_web(value: str) -> str:
    u = str(value or "").strip().rstrip(";,.")
    if not u:
        return ""
    if not re.match(r"https?://", u, re.I) and re.match(r"[A-Za-z0-9][A-Za-z0-9.-]*\.[A-Za-z]{2,}(?:[/?#][^\s\"<>]*)?$", u):
        u = "https://" + u
    return u if re.match(r"https?://[^\s\"<>]+$", u, re.I) else ""


def parse_cppa_csv(text: str, existing: list[Broker] | None = None) -> list[Broker]:
    """Parse le CSV officiel du registre des data brokers de Californie (CPPA) et déduplique."""
    rows = list(csv.reader(io.StringIO((text or "").lstrip("\ufeff"))))
    if not rows:
        raise ValueError("Le fichier registre CPPA est vide.")
    header = [" ".join(h.lower().split()) for h in rows[0]]

    def col(pred):
        for i, title in enumerate(header):
            if pred(title):
                return i
        raise ValueError("Les colonnes du registre CPPA ont changé.")

    i_id = col(lambda h: h.startswith("broker id"))
    i_name = col(lambda h: h.startswith("data broker name"))
    i_mail = col(lambda h: "primary contact email" in h)
    i_site = col(lambda h: h.startswith("data broker primary website") and "exercise" not in h)
    i_rights = col(lambda h: "how consumers can exercise" in h)

    seen_emails = {b.email.lower() for b in (existing or []) if b.email}
    seen_names = {name_key(b.name) for b in (existing or []) if b.name}
    out: list[Broker] = []
    for row in rows[1:]:
        get = lambda idx: row[idx].strip() if idx < len(row) else ""
        bid, name, raw_mail, raw_site, raw_rights = get(i_id), get(i_name), get(i_mail), get(i_site), get(i_rights)
        if not bid.isdigit() or not name.split():
            continue
        email = _clean_email(raw_mail)
        if not email or email in seen_emails:
            continue
        nk = name_key(name)
        if not nk or nk in seen_names:
            continue
        seen_emails.add(email)
        seen_names.add(nk)
        rights_url = _clean_web(raw_rights.split()[0] if raw_rights else "")
        web = rights_url or _clean_web(raw_site)
        out.append(Broker(
            slug=f"cppa-{bid}",
            name=" ".join(name.split())[:200],
            email=email,
            web=web[:300],
            categories="addresses,ads",
            language="en",
            source="cppa",
        ))
    return sorted(out, key=lambda b: b.slug)


def download_cppa(url: str = CPPA_REGISTRY_URL, etag: str = "", last_modified: str = "") -> tuple[str | None, dict]:
    """Télécharge poliment le registre public CPPA (ETag / If-Modified-Since)."""
    headers = {"Accept": "text/csv,*/*", "User-Agent": "ghost-in-town (public CPPA registry updater)"}
    if etag:
        headers["If-None-Match"] = etag
    if last_modified:
        headers["If-Modified-Since"] = last_modified
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            text = resp.read(16 * 1024 * 1024).decode("utf-8", "replace")
            return text, {"etag": resp.headers.get("ETag") or "",
                          "last_modified": resp.headers.get("Last-Modified") or ""}
    except urllib.error.HTTPError as exc:
        if exc.code == 304:
            return None, {"etag": etag, "last_modified": last_modified}
        raise


def save_cppa_snapshot(brokers: list[Broker], path: Path = CPPA_SNAPSHOT) -> None:
    save_snapshot(brokers, path)


def load_platforms(path: Path = PLATFORMS_SNAPSHOT) -> list[dict]:
    if not path or not path.exists():
        return []
    return json.loads(path.read_text(encoding="utf-8"))


def platforms_by_domain(path: Path = PLATFORMS_SNAPSHOT) -> dict[str, dict]:
    """Domaine de base -> métadonnées plateforme (rights_url, export_url, delete_url, email)."""
    by_dom: dict[str, dict] = {}
    for p in load_platforms(path):
        for candidate in (p.get("web", ""), p.get("email", "")):
            host = ""
            if "@" in candidate:
                host = candidate.rsplit("@", 1)[-1].lower()
            elif candidate:
                host = (urlparse(candidate if "://" in candidate else "https://" + candidate).hostname or "").lower()
            host = host.removeprefix("www.")
            if host:
                by_dom.setdefault(host, p)
                parts = host.split(".")
                if len(parts) >= 2:
                    by_dom.setdefault(".".join(parts[-2:]), p)
    return by_dom


def _keep(record: dict, categories: list[str], countries: list[str]) -> bool:
    if not record.get("email"):
        return False
    medium = record.get("suggested-transport-medium") or "email"
    if medium != "email":
        return False
    rc = record.get("relevant-countries") or ["all"]
    if not set(rc) & set(countries):
        return False
    return bool(set(record.get("categories") or []) & set(categories))


def _to_broker(record: dict) -> Broker:
    return Broker(
        slug=record["slug"],
        name=record["name"],
        email=record["email"].strip(),
        web=record.get("web", ""),
        categories=",".join(record.get("categories") or []),
        language="fr" if _is_french(record) else "en",
    )


def _is_french(record: dict) -> bool:
    if record.get("request-language"):
        return record["request-language"] == "fr"
    address = (record.get("address") or "").strip().lower()
    return address.endswith("france") or record.get("relevant-countries") == ["fr"]


def filter_records(records, categories=None, countries=None) -> list[Broker]:
    categories = categories or DEFAULT_CATEGORIES
    countries = countries or DEFAULT_COUNTRIES
    found = sorted((_to_broker(r) for r in records if _keep(r, categories, countries)), key=lambda b: b.slug)
    seen_emails, out = set(), []
    for b in found:
        key = b.email.lower()
        if key in seen_emails:
            continue
        seen_emails.add(key)
        out.append(b)
    return out


@dataclass
class ManualBroker:
    """Entreprise à contacter soi-même : formulaire web ou courrier postal."""
    slug: str
    name: str
    medium: str            # webform | letter
    url: str = ""          # page du formulaire (ou politique de confidentialité)
    address: str = ""      # adresse postale pour un courrier
    categories: str = ""
    language: str = "en"

    @property
    def account_risk(self) -> bool:
        return Broker(self.slug, self.name, "", categories=self.categories).account_risk


def filter_manual_records(records, categories=None, countries=None,
                          email_brokers: list[Broker] | None = None) -> list[ManualBroker]:
    """Brokers pertinents qui imposent un formulaire ou un courrier (exclus de la liste email)."""
    categories = categories or DEFAULT_CATEGORIES
    countries = countries or DEFAULT_COUNTRIES
    known = {b.name.lower() for b in email_brokers or []}
    out = []
    for r in records:
        rc = r.get("relevant-countries") or ["all"]
        if not set(rc) & set(countries) or not set(r.get("categories") or []) & set(categories):
            continue
        medium = r.get("suggested-transport-medium") or ("email" if r.get("email") else "letter")
        if medium == "email" and r.get("email"):
            continue
        if medium not in ("webform", "letter") or r["name"].lower() in known or r["slug"] in MANUAL_EXCLUDE:
            continue
        sources = r.get("sources") or []
        out.append(ManualBroker(
            slug=r["slug"], name=r["name"], medium=medium,
            url=r.get("webform") or (sources[0] if sources else r.get("web", "")),
            address=r.get("address", ""), categories=",".join(r.get("categories") or []),
            language="fr" if _is_french(r) else "en"))
    return sorted(out, key=lambda b: b.slug)


def save_manual_snapshot(brokers: list[ManualBroker], path: Path = MANUAL_SNAPSHOT) -> None:
    path.write_text(json.dumps([asdict(b) for b in brokers], ensure_ascii=False, indent=1) + "\n",
                    encoding="utf-8")


def load_manual(path: Path = MANUAL_SNAPSHOT, curated: Path | None = CURATED_MANUAL) -> list[ManualBroker]:
    out: list[ManualBroker] = []
    seen: set[str] = set()
    for p in (curated, path):
        if p and p.exists():
            for raw in json.loads(p.read_text(encoding="utf-8")):
                b = ManualBroker(**raw)
                if b.slug not in seen:
                    seen.add(b.slug)
                    out.append(b)
    return out


def iter_records_from_dir(directory: Path):
    for f in sorted((directory / "companies").glob("*.json")):
        yield json.loads(f.read_text(encoding="utf-8"))


def iter_records_from_zip(data: bytes):
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        for name in sorted(zf.namelist()):
            if "/companies/" in name and name.endswith(".json"):
                yield json.loads(zf.read(name).decode("utf-8"))


def download_records(url: str = DATENANFRAGEN_ZIP):
    req = urllib.request.Request(url, headers={"User-Agent": "ghost-in-town"})
    with urllib.request.urlopen(req, timeout=120) as resp:
        return list(iter_records_from_zip(resp.read()))


def save_snapshot(brokers: list[Broker], path: Path = SNAPSHOT) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps([asdict(b) for b in brokers], ensure_ascii=False, indent=1) + "\n",
        encoding="utf-8",
    )


def load_custom_csv(path: Path) -> list[Broker]:
    """CSV avec en-têtes : slug,name,email[,web][,language]"""
    with open(path, newline="", encoding="utf-8") as fh:
        out = []
        for row in csv.DictReader(fh):
            if not row.get("email"):
                continue
            web = (row.get("web") or "").strip()
            if web and not web.lower().startswith(("http://", "https://")):
                web = ""
            out.append(Broker(
                slug=row["slug"].strip(),
                name=row["name"].strip(),
                email=row["email"].strip(),
                web=web,
                language=(row.get("language") or "fr").strip(),
                source="custom",
            ))
        return out


def load_brokers(snapshot: Path = SNAPSHOT, custom_csv: Path | None = None,
                 exclude: list[str] | None = None, curated: Path | None = CURATED,
                 include_eu: bool = False, include_cppa: bool = False,
                 include_platforms: bool = False) -> list[Broker]:
    brokers = [Broker(**b) for b in json.loads(snapshot.read_text(encoding="utf-8"))]
    if curated and curated.exists():
        brokers += [Broker(**b, source="curated") for b in json.loads(curated.read_text(encoding="utf-8"))]
    if include_eu and EU_SNAPSHOT.exists():
        brokers += [Broker(**b) for b in json.loads(EU_SNAPSHOT.read_text(encoding="utf-8"))]
    if include_cppa and CPPA_SNAPSHOT.exists():
        brokers += [Broker(**b) for b in json.loads(CPPA_SNAPSHOT.read_text(encoding="utf-8"))]
    if include_platforms and PLATFORMS_SNAPSHOT.exists():
        for p in load_platforms():
            if not p.get("email"):
                continue
            brokers.append(Broker(
                slug=p["slug"], name=p["name"], email=p["email"],
                web=p.get("rights_url") or p.get("web", ""),
                categories=p.get("categories", "social media"),
                language=p.get("language", "en"),
                source="platform",
                export_url=p.get("export_url", ""),
                delete_url=p.get("delete_url", ""),
            ))
    if custom_csv and custom_csv.exists():
        brokers += load_custom_csv(custom_csv)
    excluded = set(exclude or [])
    p_by_dom = platforms_by_domain()
    seen_slugs, seen_emails, seen_names, out = set(), set(), set(), []
    for b in brokers:
        if b.slug in excluded or b.slug in seen_slugs:
            continue
        em_lo = b.email.lower()
        nk = name_key(b.name)
        # Déduplication inter-sources (CPPA / EU / plateformes ne doublonnent pas la base principale)
        if b.source in ("cppa", "eu", "platform") and (em_lo in seen_emails or (nk and nk in seen_names)):
            continue
        seen_slugs.add(b.slug)
        seen_emails.add(em_lo)
        if nk:
            seen_names.add(nk)
        if not b.export_url and not b.delete_url:
            pinfo = p_by_dom.get(b.domain) or p_by_dom.get(".".join(b.domain.split(".")[-2:]))
            if pinfo:
                b.export_url = pinfo.get("export_url", "")
                b.delete_url = pinfo.get("delete_url", "")
        out.append(b)
    return out
