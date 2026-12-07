"""Analyse de votre boîte mail : quelles entreprises ont votre adresse ?

L'outil lit seulement les en-têtes de vos emails (expéditeur, objet, date, lien de désinscription),
par le même accès IMAP que le reste de Ghost-in-town, et regroupe les expéditeurs par entreprise :

- probabilité qu'un compte existe chez elle (mails de bienvenue, de mot de passe, de commande…) ;
- adresse à contacter (connue, repérée dans vos mails, ou devinée) ;
- lien de désinscription des newsletters.

Les entreprises que vous validez deviennent des « ajouts » de l'onglet Brokers : la demande
d'effacement, les relances, le rangement des réponses et le suivi passent par le moteur habituel.
"""

from __future__ import annotations

import csv
import imaplib
import io
import json
import re
import threading
import unicodedata
import urllib.request
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from email.header import decode_header, make_header
from email.parser import BytesHeaderParser
from email.utils import getaddresses, parseaddr, parsedate_to_datetime
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from . import db, netutil, sectors

HEADER_FIELDS = "FROM REPLY-TO SUBJECT DATE LIST-UNSUBSCRIBE LIST-UNSUBSCRIBE-POST"

SCHEMA = """
CREATE TABLE IF NOT EXISTS mailbox_companies (
    domain        TEXT PRIMARY KEY,
    data          TEXT NOT NULL,      -- résultat de l'analyse (JSON)
    keep          INTEGER,            -- NULL = réglage par défaut
    selected      INTEGER,            -- NULL = réglage par défaut
    contact       TEXT,               -- NULL = adresse suggérée
    account_done  INTEGER NOT NULL DEFAULT 0,
    added_slug    TEXT,               -- ajoutée aux brokers sous ce slug
    added_at      TEXT,
    unsub         TEXT                -- résultat de la désinscription (JSON)
);
"""

# ---------------------------------------------------------------- règles de détection

# Suffixes à deux niveaux les plus courants (approximation de la Public Suffix List)
MULTI_SUFFIXES = {
    "co.uk", "org.uk", "ac.uk", "gov.uk", "me.uk", "com.au", "net.au", "org.au", "co.nz", "co.jp",
    "co.kr", "co.in", "co.za", "com.br", "com.mx", "com.ar", "com.tr", "com.cn", "com.hk", "com.sg",
    "com.tw", "com.es", "com.pl", "com.pt", "co.il", "gouv.fr", "asso.fr", "nom.fr", "presse.fr",
    "tm.fr", "com.fr", "ac.be", "co.at", "or.at",
}
_PERSO = ["hotmail", "outlook", "live", "yahoo", "gmx", "msn"]
PERSONAL_DOMAINS = {
    "gmail.com", "googlemail.com", "ymail.com", "icloud.com", "me.com", "mac.com", "orange.fr",
    "wanadoo.fr", "free.fr", "sfr.fr", "neuf.fr", "laposte.net", "bbox.fr", "aol.com", "aol.fr",
    "protonmail.com", "proton.me", "pm.me", "tutanota.com", "numericable.fr", "club-internet.fr",
    "aliceadsl.fr", "yandex.com", "yandex.ru", "mail.ru", "zoho.com", "hey.com", "fastmail.com",
} | {f"{b}.{t}" for b in _PERSO for t in ("com", "fr", "co.uk", "de", "es", "it", "be", "ch", "net")}

UNUSABLE_LOCAL = re.compile(
    r"(no[-_.]?reply|do[-_.]?not[-_.]?reply|ne[-_.]?pas[-_.]?repondre|nepasrepondre|bounce|mailer[-_.]?daemon|"
    r"postmaster|^notif|notification|^notify|^alert|newsletter|^news$|^marketing|^e?mailing|^automated|"
    r"^auto|^system|^mail$|^email$|^promo|^offres?$|^campaign)", re.I)
PREFERRED_LOCAL = ["dpo", "rgpd", "gdpr", "privacy", "dataprotection", "data-protection", "data.protection",
                   "cnil", "legal", "juridique", "donneespersonnelles", "donnees-personnelles", "support",
                   "contact", "service-client", "serviceclient", "help", "aide", "service", "hello", "bonjour",
                   "info", "infos", "hi"]

# Comptes « socle » : une demande d'effacement y supprimerait le compte (boîte mail, téléphone, photos…).
# Ils sont marqués « Garder » par défaut ; vous pouvez décocher si c'est vraiment voulu.
KEEP_BY_DEFAULT = ["google.com", "youtube.com", "apple.com", "icloud.com", "microsoft.com", "facebookmail.com",
                   "instagram.com", "whatsapp.com"]

# Pages de suppression de compte : seulement celles du pack public des grandes plateformes
# (data/platforms.json) et celles que vous ajoutez dans vos préférences (« deletion_links »).
# Aucune liste d'entreprises n'est intégrée ici.


def strip_accents(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", s) if unicodedata.category(c) != "Mn").lower()


def _kw(words):
    return [strip_accents(w) for w in words]


ACCOUNT_KW = _kw([
    "bienvenue", "welcome", "confirmez votre", "confirmer votre", "confirm your", "verifiez votre",
    "verify your", "verification", "activez votre", "activer votre", "activate your", "mot de passe",
    "password", "reinitialis", "reset", "nouvelle connexion", "new login", "new sign-in", "connexion a votre",
    "sign in to", "log in to", "code de securite", "security code", "code de verification",
    "verification code", "votre compte", "your account", "inscription", "sign up", "registration",
    "creation de compte", "compte cree", "account created", "identifiant", "double authentification",
    "two-factor", "2fa", "adresse e-mail", "email address",
])
PURCHASE_KW = _kw([
    "commande", "order", "facture", "invoice", "recu", "receipt", "reservation", "booking", "billet",
    "e-ticket", "paiement", "payment", "votre achat", "purchase", "abonnement", "subscription",
    "livraison", "shipped", "expedi", "remboursement", "refund",
])
GOOGLE_ACCESS_PATTERNS = [
    re.compile(r"^(.+?) a (?:désormais|maintenant) accès à votre compte Google", re.I),
    re.compile(r"connecté(?:e)? à (.+?) avec (?:votre compte )?Google", re.I),
    re.compile(r"^(.+?) (?:now )?has access to your Google Account", re.I),
    re.compile(r"signed in to (.+?) (?:with|using) (?:your )?Google", re.I),
]


def decode(value) -> str:
    if not value:
        return ""
    try:
        return str(make_header(decode_header(str(value))))
    except Exception:
        return str(value)


def registrable_domain(domain: str) -> str:
    parts = (domain or "").lower().strip().strip(".").split(".")
    if len(parts) <= 2:
        return ".".join(parts)
    if ".".join(parts[-2:]) in MULTI_SUFFIXES:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def domain_matches(domain: str, keyword: str) -> bool:
    """Mot-clé avec un point : domaine exact ou sous-domaine. Sans point : contenu dans une partie du domaine."""
    domain, keyword = domain.lower(), keyword.lower().strip()
    if not keyword:
        return False
    if "." in keyword:
        return domain == keyword or domain.endswith("." + keyword)
    return any(keyword in label for label in domain.split("."))


def is_usable_address(addr: str) -> bool:
    return not UNUSABLE_LOCAL.search(addr.split("@")[0])


def _rank_address(addr: str, company_domain: str) -> int:
    local, _, dom = addr.lower().partition("@")
    score = 0
    for i, pref in enumerate(PREFERRED_LOCAL):
        if local == pref or local.startswith(pref):
            score += 100 - i
            break
    if dom == company_domain:
        score += 20  # adresse au domaine principal plutôt qu'un sous-domaine d'envoi (e.mail.xxx)
    return score


def parse_unsubscribe(value: str, post_value: str) -> dict | None:
    if not value:
        return None
    links = re.findall(r"<([^>]+)>", value) or [v.strip() for v in value.split(",")]
    https = next((l for l in links if l.lower().startswith("https://")), None)
    mailto = next((l for l in links if l.lower().startswith("mailto:")), None)
    if https and post_value and "one-click" in post_value.lower():
        method = "one-click"
    elif mailto:
        method = "mailto"
    elif https:
        method = "lien"
    else:
        return None
    return {"method": method, "https": https, "mailto": mailto}


def _clean_name(name: str, domain: str) -> str:
    name = (name or "").strip().strip('"').strip("'").strip()
    name = re.split(r"\s+(?:via|par)\s+", name, maxsplit=1)[0]
    if not name or "@" in name:
        base = domain.split(".")[0]
        return base[:1].upper() + base[1:]
    return name[:80]


def load_prefs(path: Path) -> dict:
    """Préférences personnelles facultatives (fichier exclu de git) : entreprises à garder,
    déjà contactées, adresses DPO connues."""
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return {}


def analyse(headers: list[dict], my_emails: set[str], prefs: dict | None = None) -> tuple[dict, list]:
    """Regroupe les messages par domaine d'expéditeur.

    `headers` : en-têtes de chaque message (clés en minuscules). Renvoie (entreprises, accès Google).
    """
    prefs = prefs or {}
    my_emails = {e.lower() for e in my_emails if e}
    groups = defaultdict(lambda: {"names": Counter(), "count": 0, "first": "", "last": "", "subjects": [],
                                  "addresses": Counter(), "reply_to": Counter(), "account": 0,
                                  "purchase": 0, "newsletter": 0, "unsub": None, "unsub_date": ""})
    google_access: dict[str, dict] = {}

    for h in headers:
        name, addr = parseaddr(decode(h.get("from", "")))
        addr = addr.lower()
        if "@" not in addr or addr in my_emails:
            continue
        domain = registrable_domain(addr.split("@")[1])
        if domain in PERSONAL_DOMAINS:
            continue
        subject = decode(h.get("subject", "")).replace("\n", " ").replace("\r", "")
        try:
            day = parsedate_to_datetime(h.get("date")).date().isoformat()
        except (TypeError, ValueError, IndexError):
            day = ""

        if domain == "google.com" and "accounts.google.com" in addr:  # « X a accès à votre compte Google »
            for pat in GOOGLE_ACCESS_PATTERNS:
                m = pat.search(subject)
                if m:
                    svc = m.group(1).strip(" «»\"'")
                    if svc and len(svc) < 60 and day >= google_access.get(svc.lower(), {}).get("date", ""):
                        google_access[svc.lower()] = {"name": svc, "date": day}
                    break

        g = groups[domain]
        g["count"] += 1
        g["names"][name] += 1
        g["addresses"][addr] += 1
        for _, rt in getaddresses([decode(h.get("reply-to", ""))]):
            if "@" in rt:
                g["reply_to"][rt.lower()] += 1
        if day:
            g["first"] = min(g["first"] or day, day)
            g["last"] = max(g["last"], day)
        text = strip_accents(subject)
        g["account"] += any(k in text for k in ACCOUNT_KW)
        g["purchase"] += any(k in text for k in PURCHASE_KW)
        unsub = parse_unsubscribe(decode(h.get("list-unsubscribe", "")), decode(h.get("list-unsubscribe-post", "")))
        if unsub:
            g["newsletter"] += 1
            if day >= g["unsub_date"]:
                g["unsub"], g["unsub_date"] = unsub, day
        if len(g["subjects"]) < 6 and subject and subject not in g["subjects"]:
            g["subjects"].append(subject)

    known = prefs.get("known_contacts", {})
    keep = prefs.get("keep_domains", [])
    already = prefs.get("already_contacted", {})
    links = prefs.get("deletion_links", {})
    from .brokers import platforms_by_domain
    platforms = platforms_by_domain()
    google_names = [strip_accents(v["name"]).replace(" ", "") for v in google_access.values()]

    companies = {}
    for domain, g in groups.items():
        name = _clean_name(g["names"].most_common(1)[0][0], domain)
        base = domain.split(".")[0]
        via_google = any(base == gn or strip_accents(name).replace(" ", "") == gn for gn in google_names)
        proba = "forte" if g["account"] or via_google else ("moyenne" if g["purchase"] else "faible")
        if g["account"]:
            category = "compte"
        elif g["purchase"]:
            category = "achat"
        elif g["newsletter"] >= g["count"] * 0.6:
            category = "newsletter"
        else:
            category = "autre"

        contact, source = None, None
        for kw, a in known.items():
            if domain_matches(domain, kw):
                contact, source = a, "connue"
                break
        if not contact:
            candidates = [a for a in list(g["reply_to"]) + list(g["addresses"]) if is_usable_address(a)]
            if candidates:
                contact = max(candidates, key=lambda a: (_rank_address(a, domain), g["addresses"][a] + g["reply_to"][a]))
                source = "vue dans vos mails"
        if not contact:
            contact, source = "dpo@" + domain, "devinée"

        companies[domain] = {
            "domain": domain, "name": name, "count": g["count"], "first": g["first"], "last": g["last"],
            "subjects": g["subjects"], "senders": [a for a, _ in g["addresses"].most_common(5)],
            "account_hits": g["account"], "purchase_hits": g["purchase"], "newsletter_hits": g["newsletter"],
            "google_login": via_google, "proba": proba, "category": category, "unsub": g["unsub"],
            "contact_suggested": contact, "contact_source": source,
            "keep_default": any(domain_matches(domain, k) for k in [*KEEP_BY_DEFAULT, *keep]),
            "already_contacted": next((d for kw, d in already.items() if domain_matches(domain, kw)), None),
            "deletion_link": next((u for kw, u in links.items() if domain_matches(domain, kw)), None)
                             or (platforms.get(domain) or {}).get("delete_url") or None,
        }
    return companies, sorted(google_access.values(), key=lambda v: v["date"], reverse=True)


# ---------------------------------------------------------------- lecture IMAP

def _folder_name(line: bytes) -> tuple[str, str]:
    m = re.match(rb'\((?P<flags>[^)]*)\) (?:"[^"]*"|NIL) (?P<name>.+)$', line)
    if not m:
        return "", ""
    return m.group("flags").decode(errors="replace"), m.group("name").decode(errors="replace").strip()


def _quoted(name: str) -> str:
    if name.startswith('"') and name.endswith('"'):
        return name
    escaped = name.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def all_mail_folder(imap) -> str | None:
    """Dossier « Tous les messages » de Gmail (attribut \\All), quel que soit sa langue."""
    typ, data = imap.list()
    for line in data or []:
        if isinstance(line, bytes):
            flags, name = _folder_name(line)
            if "\\All" in flags:
                return name
    return None


def fetch_headers(settings, limit: int = 0, progress=None) -> list[dict]:
    """En-têtes de tous les messages (Gmail : dossier « Tous les messages », sinon les dossiers configurés)."""
    out: list[dict] = []
    parser = BytesHeaderParser()
    with imaplib.IMAP4_SSL(settings.imap_host, settings.imap_port, timeout=30) as imap:
        imap.login(settings.username, settings.password)
        all_mail = all_mail_folder(imap)
        folders = [all_mail] if all_mail else list(settings.folders)
        for folder in folders:
            if imap.select(_quoted(folder), readonly=True)[0] != "OK":
                continue
            _, data = imap.uid("SEARCH", None, "ALL")
            uids = data[0].split() if data and data[0] else []
            if limit:
                uids = uids[-limit:]  # les plus récents
            for i in range(0, len(uids), 500):
                chunk = b",".join(uids[i:i + 500])
                _, parts = imap.uid("FETCH", chunk, f"(BODY.PEEK[HEADER.FIELDS ({HEADER_FIELDS})])")
                for p in parts or []:
                    if isinstance(p, tuple):
                        msg = parser.parsebytes(p[1])
                        out.append({k.lower(): str(v) for k, v in msg.items()})
                if progress:
                    progress(min(i + 500, len(uids)), len(uids))
    return out


# ---------------------------------------------------------------- base locale

def ensure_schema(conn) -> None:
    conn.executescript(SCHEMA)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(mailbox_companies)")}
    if "contact_found" not in cols:  # bases créées par la version précédente
        conn.execute("ALTER TABLE mailbox_companies ADD COLUMN contact_found TEXT")
        conn.execute("ALTER TABLE mailbox_companies ADD COLUMN contact_found_source TEXT")
        conn.commit()


def save_scan(conn, companies: dict, google_access: list, n_messages: int) -> None:
    ensure_schema(conn)
    for d, c in companies.items():
        conn.execute("INSERT INTO mailbox_companies (domain, data) VALUES (?, ?) "
                     "ON CONFLICT(domain) DO UPDATE SET data = excluded.data",
                     (d, json.dumps(c, ensure_ascii=False)))
    conn.commit()
    db.set_meta(conn, "mailbox_google_access", json.dumps(google_access, ensure_ascii=False))
    db.set_meta(conn, "mailbox_last_scan", json.dumps({"at": datetime.now().isoformat(timespec="minutes"),
                                                       "messages": n_messages}))


def _default_selected(c: dict) -> bool:
    # les comptes sensibles (banque, crypto, grandes plateformes, administration, santé) ne sont jamais cochés
    return (not c["keep_default"] and not c["already_contacted"] and not c["ghost_status"]
            and not c["sensitive"] and c["proba"] in ("forte", "moyenne"))


def companies(conn) -> list[dict]:
    ensure_schema(conn)
    latest = db.latest_by_slug(conn)
    # entreprises déjà contactées par Ghost-in-town (liste des brokers ou ajout), repérées par domaine
    by_domain = {registrable_domain(x["email"].rsplit("@", 1)[-1]): x for x in latest.values()}
    out = []
    for r in conn.execute("SELECT * FROM mailbox_companies"):
        c = json.loads(r["data"])
        c["sector"], c["sensitive"] = sectors.classify(c["domain"], c["name"], c["subjects"], c["category"])
        req = latest.get(r["added_slug"]) if r["added_slug"] else by_domain.get(c["domain"])
        c["ghost_status"] = req["status"] if req else ("queued" if r["added_slug"] else None)
        c["thread_slug"] = req["slug"] if req else None
        c["keep"] = bool(c["keep_default"] if r["keep"] is None else r["keep"])
        if r["contact_found"]:  # adresse trouvée par « Chercher les vraies adresses »
            c["contact_suggested"], c["contact_source"] = r["contact_found"], r["contact_found_source"]
        c["contact"] = r["contact"] if r["contact"] is not None else c["contact_suggested"]
        c["contact_edited"] = r["contact"] is not None
        c["added_slug"], c["added_at"] = r["added_slug"], r["added_at"]
        c["can_add"] = not c["keep"] and not r["added_slug"] and c["ghost_status"] in (None, "bounced")
        c["selected"] = c["can_add"] and bool(_default_selected(c) if r["selected"] is None else r["selected"])
        c["contact_ok"] = valid_email(c["contact"])
        c["account_done"] = bool(r["account_done"])
        c["unsubscribed"] = json.loads(r["unsub"]) if r["unsub"] else None
        out.append(c)
    rank = {"forte": 0, "moyenne": 1, "faible": 2}
    order = {name: i for i, name in enumerate(sectors.SECTORS)}
    return sorted(out, key=lambda c: (order.get(c["sector"], 99), rank.get(c["proba"], 3), -c["count"]))


def valid_email(addr: str | None) -> bool:
    return bool(addr) and re.fullmatch(r"[^@\s,;<>]+@[^@\s,;<>]+\.[A-Za-z]{2,}", addr.strip()) is not None


def update(conn, domains: list[str], fields: dict) -> None:
    ensure_schema(conn)
    for d in domains:
        for k, v in fields.items():
            if k in ("keep", "selected", "account_done"):
                conn.execute(f"UPDATE mailbox_companies SET {k} = ? WHERE domain = ?", (int(bool(v)), d))
            elif k == "contact":
                cleaned = str(v).strip() if v is not None else ""
                conn.execute("UPDATE mailbox_companies SET contact = ? WHERE domain = ?",
                             (cleaned or None, d))
    conn.commit()


def lookup_targets(conn) -> list[str]:
    """Entreprises dont l'adresse n'est que devinée (ni modifiée à la main, ni déjà ajoutée)."""
    return [c["domain"] for c in companies(conn)
            if c["contact_source"] == "devinée" and not c["contact_edited"] and not c["added_slug"] and not c["keep"]]


def save_found(conn, found: dict[str, tuple[str, str]]) -> None:
    for d, (addr, source) in found.items():
        conn.execute("UPDATE mailbox_companies SET contact_found = ?, contact_found_source = ? WHERE domain = ?",
                     (addr, source, d))
    conn.commit()


def mark_added(conn, domain: str, slug: str) -> None:
    conn.execute("UPDATE mailbox_companies SET added_slug = ?, added_at = ?, selected = 0 WHERE domain = ?",
                 (slug, date.today().isoformat(), domain))
    conn.commit()


def _fr(iso: str | None) -> str:
    return date.fromisoformat(iso[:10]).strftime("%d/%m/%Y") if iso else ""


def followup(conn, reminder_days: int = 35) -> list[dict]:
    """Suivi des demandes envoyées aux entreprises trouvées dans la boîte mail."""
    from . import classify
    ensure_schema(conn)
    sugs = db.bounce_suggestions(conn)
    out = []
    for r in conn.execute("SELECT domain, data, added_slug, added_at FROM mailbox_companies "
                          "WHERE added_slug IS NOT NULL"):
        data = json.loads(r["data"])
        slug = r["added_slug"]
        req = conn.execute("SELECT * FROM requests WHERE slug = ? ORDER BY round DESC LIMIT 1", (slug,)).fetchone()
        item = {"domain": r["domain"], "name": data.get("name") or r["domain"], "slug": slug,
                "added_at": r["added_at"], "sent_at": None, "status": "queued", "reply": None,
                "n_replies": 0, "group": "waiting", "action": "", "action_kind": None, "form_url": "",
                "last_activity": r["added_at"], "suggestion": sugs.get(slug)}
        if req is None:
            item["action"] = "En file d'attente : la demande partira lors d'un prochain passage."
            out.append(item)
            continue
        msgs = conn.execute("SELECT at, sender, subject, body, kind, category, summary, action_hint, action_url "
                            "FROM messages WHERE request_id = ? AND kind IN ('reply', 'bounce') ORDER BY at, id",
                            (req["id"],)).fetchall()
        replies = [m for m in msgs if m["kind"] == "reply"]
        real = [m for m in replies if m["category"] != "ack"]
        shown = (real or replies or msgs or [None])[-1]
        item.update(sent_at=req["sent_at"], status=req["status"], n_replies=len(replies), reference=req["reference"],
                    answered=bool(real), email=req["email"],
                    last_activity=(msgs[-1]["at"] if msgs else req["sent_at"]))
        if shown is not None:
            cat = shown["category"] or ("bounce" if shown["kind"] == "bounce" else "other")
            text = re.sub(r"\s+", " ", shown["body"] or "").strip()
            item["reply"] = {"at": shown["at"], "sender": shown["sender"], "subject": shown["subject"],
                             "category": cat, "label": classify.LABELS.get(cat, "Adresse invalide"),
                             "summary": shown["summary"] or "",
                             "action_hint": shown["action_hint"] or "",
                             "action_url": shown["action_url"] or "",
                             "excerpt": (shown["summary"] or (text[:280] + ("…" if len(text) > 280 else "")))}
        cats = {m["category"] for m in replies}
        st = req["status"]
        if st == "done":
            item.update(group="done", action=req["note"] or "Demande terminée.")
        elif st == "bounced":
            item.update(group="action", action_kind="bounce",
                        action="Adresse invalide : cherchez la vraie adresse ou corrigez-la pour relancer.")
        elif st == "no_response":
            item.update(group="action", action_kind="cnil",
                        action="Aucune réponse malgré la relance : vous pouvez préparer une plainte CNIL.")
        elif st == "replied":
            task = conn.execute("SELECT * FROM manual_tasks WHERE slug = ?", (slug,)).fetchone()
            if "refused" in cats:
                item.update(group="action", action_kind="cnil",
                            action="Refus de l'entreprise : lisez sa réponse ; une plainte CNIL est possible.")
            elif "confirm_link" in cats:
                url = (shown["action_url"] if shown is not None and shown["action_url"] else "")
                item.update(group="action", action_kind="confirm_link", form_url=url,
                            action="Lien de confirmation à cliquer pour finaliser l'effacement.")
            elif "id" in cats:
                item.update(group="action", action_kind="id",
                            action="Pièce d'identité demandée : répondez dans le fil (modèle art. 12.6 disponible).")
            elif "more_info" in cats:
                item.update(group="action", action_kind="more_info",
                            action="Informations complémentaires demandées : répondez dans le fil.")
            elif "form" in cats or task is not None:
                done = task is not None and task["done_at"]
                item.update(group="done" if done else "action", action_kind=None if done else "form",
                            form_url=(task["url"] if task is not None and task["url"] else (shown["action_url"] if shown else "")),
                            action="Formulaire rempli." if done else "Formulaire demandé : remplissez-le ou répondez (art. 12.2).")
            else:
                item.update(group="action", action_kind="read",
                            action=(shown["action_hint"] if shown and shown["action_hint"]
                                    else "Réponse à lire : répondez-y ou marquez-la « terminée »."))
        else:
            if st == "reminded":
                item["action"] = f"Relancée le {_fr(req['reminder_at'])} ; réponse attendue."
            else:
                due = date.fromisoformat(req["sent_at"]) + timedelta(days=reminder_days)
                item["action"] = f"En attente de réponse ; relance automatique prévue le {due.strftime('%d/%m/%Y')}."
            if replies:
                item["action"] = "Accusé de réception reçu. " + item["action"]
        out.append(item)
    order = {"action": 0, "waiting": 1, "done": 2}
    out.sort(key=lambda x: x["last_activity"] or "", reverse=True)
    out.sort(key=lambda x: order[x["group"]])
    return out


def google_access(conn) -> list:
    return json.loads(db.get_meta(conn, "mailbox_google_access") or "[]")


def last_scan(conn) -> dict | None:
    v = db.get_meta(conn, "mailbox_last_scan")
    return json.loads(v) if v else None


# ---------------------------------------------------------------- désinscription

def unsubscribe(unsub: dict, send_mail, domain: str | None = None) -> dict:
    """Désinscription : lien « un clic » (RFC 8058) ou mail prévu par l'expéditeur.

    `send_mail(to, subject, body)` envoie un email. Un simple lien web n'est jamais ouvert
    automatiquement (il peut demander une confirmation) : il est renvoyé pour être ouvert à la main.
    """
    result = {"at": date.today().isoformat(), "method": unsub["method"], "ok": False, "detail": ""}
    try:
        if unsub["method"] == "one-click":
            url = netutil.validate_public_url(unsub.get("https") or "", https_only=True)
            req = urllib.request.Request(url, data=b"List-Unsubscribe=One-Click", method="POST",
                                         headers={"Content-Type": "application/x-www-form-urlencoded",
                                                  "User-Agent": "Mozilla/5.0 (unsubscribe)"})
            with netutil.safe_urlopen(req, timeout=20, https_only=True) as resp:
                result["ok"], result["detail"] = resp.status < 400, f"HTTP {resp.status}"
        elif unsub["method"] == "mailto":
            p = urlparse(unsub["mailto"])
            qs = parse_qs(p.query)
            to = unquote(p.path).strip()
            if not valid_email(to):
                raise ValueError(f"Adresse de désinscription invalide : {to}")
            if domain and registrable_domain(to.rsplit("@", 1)[1]) != registrable_domain(domain):
                raise ValueError(f"Adresse de désinscription refusée (domaine tiers : {to})")
            subject = re.sub(r"[\r\n]+", " ", qs.get("subject", ["unsubscribe"])[0]).strip()[:200] or "unsubscribe"
            body = qs.get("body", ["unsubscribe"])[0][:500]
            send_mail(to, subject, body)
            result["ok"], result["detail"] = True, f"email envoyé à {to}"
        else:
            result["detail"] = "lien à ouvrir à la main"
    except Exception as exc:
        result["detail"] = str(exc)[:200]
    return result


def save_unsub(conn, domain: str, result: dict) -> None:
    conn.execute("UPDATE mailbox_companies SET unsub = ? WHERE domain = ?",
                 (json.dumps(result, ensure_ascii=False), domain))
    conn.commit()


# ---------------------------------------------------------------- comptes à supprimer

STATUS_FR = {"queued": "en file d'attente", "sent": "envoyée", "reminded": "relancée", "replied": "réponse reçue",
             "no_response": "sans réponse", "bounced": "adresse invalide", "done": "terminée"}


def account_rows(conn) -> list[dict]:
    rows = []
    for c in companies(conn):
        if c["keep"] or c["proba"] == "faible":
            continue
        clues = []
        if c["account_hits"]:
            clues.append(f"{c['account_hits']} mail(s) de compte (bienvenue, mot de passe, connexion…)")
        if c["purchase_hits"]:
            clues.append(f"{c['purchase_hits']} mail(s) d'achat ou de réservation")
        if c["google_login"]:
            clues.append("connexion avec Google")
        rgpd = STATUS_FR.get(c["ghost_status"], c["ghost_status"] or "")
        if not rgpd and c["already_contacted"]:
            rgpd = f"contactée le {c['already_contacted']}"
        rows.append({"name": c["name"], "domain": c["domain"], "sector": c["sector"], "sensitive": c["sensitive"],
                     "proba": c["proba"], "clues": "; ".join(clues),
                     "last": c["last"], "link": c["deletion_link"] or "", "rgpd": rgpd, "done": c["account_done"]})
    order = {name: i for i, name in enumerate(sectors.SECTORS)}
    rows.sort(key=lambda r: (order.get(r["sector"], 99), r["proba"] != "forte", r["name"].lower()))
    return rows


def export_accounts(conn) -> dict:
    rows, ga = account_rows(conn), google_access(conn)
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    w.writerow(["Service", "Domaine", "Catégorie", "Sensible", "Probabilité d'un compte", "Indices",
                "Dernier mail", "Page de suppression", "Demande RGPD", "Supprimé"])
    for r in rows:
        w.writerow([r["name"], r["domain"], r["sector"], r["sensitive"] or "", r["proba"], r["clues"], r["last"],
                    r["link"], r["rgpd"], "oui" if r["done"] else ""])
    for g in ga:
        w.writerow([g["name"], "", "Accès Google", "", "", f"alerte Google du {g['date']}", "",
                    "https://myaccount.google.com/permissions", "", ""])
    md = ["# Comptes à supprimer", "", f"Généré par Ghost-in-town le {date.today().strftime('%d/%m/%Y')}.", ""]
    if ga:
        md += ["## Accès au compte Google à retirer", "", "Sur https://myaccount.google.com/permissions :", ""]
        md += [f"- [ ] {g['name']} (alerte du {g['date']})" for g in ga] + [""]
    md += ["## Comptes probables", ""]
    current = None
    for r in rows:
        if r["sector"] != current:
            current = r["sector"]
            md += ["", f"### {current}", ""]
        extra = f" · {r['link']}" if r["link"] else ""
        rg = f" · RGPD : {r['rgpd']}" if r["rgpd"] else ""
        warn = f"\n  ⚠ Sensible : {r['sensitive']}" if r["sensitive"] else ""
        md.append(f"- [{'x' if r['done'] else ' '}] **{r['name']}** ({r['domain']}, probabilité {r['proba']}) : "
                  f"{r['clues']}{extra}{rg}{warn}")
    return {"csv": "﻿" + buf.getvalue(), "md": "\n".join(md) + "\n"}


# ---------------------------------------------------------------- tâche de fond

class Job:
    def __init__(self):
        self.lock = threading.Lock()
        self.kind = None
        self.running = False
        self.done = 0
        self.total = 0
        self.message = ""
        self.error = None

    def as_dict(self):
        with self.lock:
            return {"kind": self.kind, "running": self.running, "done": self.done, "total": self.total,
                    "message": self.message, "error": self.error}

    def set_status(self, message: str | None = None, *, done: int | None = None, total: int | None = None):
        with self.lock:
            if message is not None:
                self.message = message
            if done is not None:
                self.done = done
            if total is not None:
                self.total = total

    def start(self, kind: str, fn) -> bool:
        with self.lock:
            if self.running:
                return False
            self.kind, self.running, self.done, self.total, self.message, self.error = kind, True, 0, 0, "", None

        def work():
            try:
                fn(self)
            except Exception as exc:
                with self.lock:
                    self.error = str(exc)
            finally:
                with self.lock:
                    self.running = False

        threading.Thread(target=work, daemon=True).start()
        return True


JOB = Job()
