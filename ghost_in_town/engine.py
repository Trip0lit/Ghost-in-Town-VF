"""Cycle de vie d'une demande.

  envoi ──(pas de réponse après reminder_after_days)──> relance
  relance ──(pas de réponse après escalate_after_days)──> no_response (plainte CNIL possible)
  réponse reçue (email du domaine du broker, citant la référence ou dans le fil) ──> replied
  adresse invalide (rebond) ──> bounced
  replied / done / no_response ──(renew_after_days après l'envoi)──> nouvelle demande

Chaque email envoyé ou reçu est enregistré dans la table `messages` (suivi centralisé).
Le cycle est idempotent : le lancer plusieurs fois par jour ne renvoie rien en double.
"""

from __future__ import annotations

import re
import secrets
import smtplib
import time
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import date, timedelta

from . import classify, db, letters, mailbox, manual
from .brokers import Broker

BOUNCE_SENDERS = ("mailer-daemon@", "postmaster@", "mail-daemon@", "bounce@")
FOLLOW_UP_DAYS = 120  # après une réponse, on continue d'enregistrer les échanges pendant ce délai
FULL_ID_CATEGORIES = ("addresses", "credit agency", "collection agency")
PRIVACY_REPLY_RE = re.compile(
    r"privacy|gdpr|rgpd|erasure|deletion|data subject|suppression list|opt[- ]?out|dpo|"
    r"donn[ée]es personnelles|effacement|droit d'acc[èe]s|request confirmation|"
    r"receipt of your request|your (privacy )?request|votre demande|within one month|sous un mois|"
    r"datenschutz|l[öo]schung|solicitud de supresi[óo]n", re.I,
)
PRIVACY_PLATFORMS = ("onetrust.com", "trustarc.com", "transcend.io", "datagrail.io", "zendesk.com",
                     "freshdesk.com", "helpscout.net", "salesforce.com", "servicenow.com", "intercom-mail.com",
                     "myprivacy.com", "privacyportal.onetrust.com")
_GENERIC_BRAND_WORDS = frozenset({
    "group", "groupe", "france", "europe", "media", "digital", "global", "international", "marketing",
    "services", "service", "solutions", "network", "systems", "software", "technologies", "technology",
    "limited", "company", "holding", "online", "mobile", "data", "corp", "gmbh", "sarl", "sasu",
})


@dataclass
class Schedule:
    daily_limit: int = 10
    reminder_after_days: int = 35
    escalate_after_days: int = 15
    renew_after_days: int = 90
    minimize_for_ads: bool = True


@dataclass
class RunReport:
    sent: list[str] = field(default_factory=list)
    reminded: list[str] = field(default_factory=list)
    replied: list[tuple[str, str, str]] = field(default_factory=list)  # nom, expéditeur, sujet
    bounced: list[str] = field(default_factory=list)
    bounced_slugs: list[str] = field(default_factory=list)
    escalated: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    remaining: int = 0
    to_file: list[tuple[str, str]] = field(default_factory=list)  # (dossier, uid) des réponses reconnues
    filed: int = 0
    manual_new: list[str] = field(default_factory=list)  # entreprises qui demandent leur formulaire
    auto_closed: list[tuple[str, str]] = field(default_factory=list)  # (entreprise, motif) clôturées automatiquement
    manual_due: int = 0                                   # démarches à faire soi-même (calculé par app)

    def has_news(self) -> bool:
        return bool(self.replied or self.bounced or self.escalated or self.errors or self.manual_new
                    or self.auto_closed)


def new_reference() -> str:
    return "GIT-" + secrets.token_hex(3).upper()


def _domain_matches(sender: str, broker_email: str) -> bool:
    if "@" not in sender or "@" not in broker_email:
        return False
    sd = sender.lower().rsplit("@", 1)[-1]
    bd = broker_email.lower().rsplit("@", 1)[-1]
    if sd == bd or sd.endswith("." + bd) or bd.endswith("." + sd):
        return True
    # sous-domaines frères (ex. support@help2.avast.com pour info@mail.avast.com)
    sr, br = mailbox.registrable_domain(sd), mailbox.registrable_domain(bd)
    return bool(sr) and sr == br and sr not in mailbox.PERSONAL_DOMAINS


def _watched_requests(conn, today: date):
    """Demandes en cours + demandes récentes (y compris bounced/no_response pour archiver les retours tardifs)."""
    rows = db.open_requests(conn)
    limit = (today - timedelta(FOLLOW_UP_DAYS)).isoformat()
    rows += conn.execute(
        "SELECT * FROM requests WHERE status IN ('replied', 'done', 'bounced', 'no_response') AND sent_at >= ?",
        (limit,),
    ).fetchall()
    # la demande la plus récente d'abord : un email est rattaché au dernier cycle concerné
    return sorted(rows, key=lambda r: (r["sent_at"], r["round"]), reverse=True)


def _brand_tokens(req) -> list[str]:
    tokens = []
    name = (req["broker_name"] or "").lower()
    for tok in re.findall(r"[a-z0-9]{4,}", name):
        if tok not in _GENERIC_BRAND_WORDS and tok not in tokens:
            tokens.append(tok)
    dom = mailbox.registrable_domain(req["email"].lower().rsplit("@", 1)[-1]).split(".")[0]
    if len(dom) >= 4 and dom not in _GENERIC_BRAND_WORDS and dom not in tokens:
        tokens.append(dom)
    return tokens


def _looks_like_privacy_reply(m) -> bool:
    return bool(PRIVACY_REPLY_RE.search(f"{m.subject or ''}\n{m.text or ''}"))


def _matches_exact(req, m) -> bool:
    ids = {req["message_id"], req["reminder_message_id"]} - {None, ""}
    threaded = any(i in m.in_reply_to or i in m.references for i in ids)
    ref = req["reference"]
    return threaded or (bool(ref) and (ref in (m.subject or "") or ref in (m.text or "")))


def _matches(req, m) -> bool:
    if _matches_exact(req, m):
        return True
    if getattr(m, "has_list_unsubscribe", False) and not _looks_like_privacy_reply(m):
        return False  # newsletter / email marketing : ne pas classer ni archiver comme réponse RGPD
    return _domain_matches(m.sender, req["email"])


def _matches_brand_privacy(req, m) -> bool:
    """Rattrape les portails tiers (OneTrust, Zendesk…) ou marques mères quand l'objet/corps cite le broker."""
    if not _looks_like_privacy_reply(m):
        return False
    sender_dom = mailbox.registrable_domain(m.sender.lower().rsplit("@", 1)[-1]) if "@" in m.sender else ""
    if sender_dom in mailbox.PERSONAL_DOMAINS:
        return False
    hay = f"{m.subject or ''}\n{(m.text or '')[:1500]}".lower()
    return any(re.search(rf"\b{re.escape(tok)}\b", hay) for tok in _brand_tokens(req))


def _is_bounce(m) -> bool:
    return bool(getattr(m, "is_dsn", False)) or m.sender.startswith(BOUNCE_SENDERS)


def _bounce_matches(req, m) -> bool:
    if req["status"] not in (*db.OPEN_STATUSES, "bounced"):
        return False
    email_lo = req["email"].lower()
    failed = tuple(getattr(m, "failed_recipients", ()) or ())
    if email_lo in failed or email_lo in (m.text or "").lower():
        return True
    ref = req["reference"]
    haystack = " ".join((m.subject or "", getattr(m, "original_subject", "") or "", m.text or ""))
    if ref and ref in haystack:
        return True
    orig_mid = getattr(m, "original_message_id", "") or ""
    ids = {req["message_id"], req["reminder_message_id"]} - {None, ""}
    return bool(orig_mid and orig_mid in ids) or any(i in m.in_reply_to or i in m.references for i in ids)


def _run_analyzer(analyzer, text: str, subject: str, broker_name: str,
                  current_email: str, learned: list[dict]) -> dict:
    if analyzer is None:
        return classify.analyze(text, subject, broker_name, current_email=current_email, learned=learned)
    try:
        return analyzer(text, subject, broker_name, current_email=current_email, learned=learned)
    except TypeError:
        return analyzer(text, subject, broker_name)


def check_inbox(conn, mailer, report: RunReport, today: date | None = None, analyzer=None) -> None:
    today = today or date.today()
    watched = _watched_requests(conn, today)
    if not watched:
        return
    learned = db.learned_rules(conn)
    # -1 jour : protège contre le décalage horaire IMAP SINCE de Gmail (PST) vs Europe (CET)
    since = min(date.fromisoformat(r["sent_at"]) for r in watched) - timedelta(days=1)
    emails = [r["email"] for r in watched]
    refs = [r["reference"] for r in watched]
    watched_ids = {r["message_id"] for r in watched if r["message_id"]} | {
        r["reminder_message_id"] for r in watched if r["reminder_message_id"]
    }
    all_brand_tokens = {tok for r in watched for tok in _brand_tokens(r)}

    def is_candidate(m) -> bool:
        threaded = any(i in m.in_reply_to or i in m.references for i in watched_ids)
        subj = m.subject or ""
        by_ref = any(ref in subj for ref in refs)
        if _is_bounce(m) or threaded or by_ref:
            return True
        if any(_domain_matches(m.sender, e) for e in emails):
            if getattr(m, "has_list_unsubscribe", False) and not PRIVACY_REPLY_RE.search(subj):
                return False
            return True
        sender_dom = mailbox.registrable_domain(m.sender.lower().rsplit("@", 1)[-1]) if "@" in m.sender else ""
        if sender_dom in PRIVACY_PLATFORMS:
            return True
        if PRIVACY_REPLY_RE.search(subj) and sender_dom not in mailbox.PERSONAL_DOMAINS:
            subj_lo = subj.lower()
            if any(re.search(rf"\b{re.escape(tok)}\b", subj_lo) for tok in all_brand_tokens):
                return True
        return False

    for m in mailer.fetch_since(since, is_candidate):
        if not is_candidate(m):
            continue
        mid = m.message_id or db.fallback_message_id(m.sender, m.subject, m.received.isoformat(),
                                                     m.text[:200])
        if db.message_known(conn, mid):
            # déjà enregistré (passage précédent) : on le range s'il est encore dans la boîte
            report.to_file.append((m.folder, m.uid))
            continue
        bounce = _is_bounce(m)
        # tolérance de -1 jour sur la date pour les serveurs en fuseau UTC/PST répondant le matin CET
        eligible = [req for req in watched if m.received >= date.fromisoformat(req["sent_at"]) - timedelta(days=1)]
        matched = None
        if bounce:
            matched = next((req for req in eligible if _bounce_matches(req, m)), None)
        else:
            # correspondance précise (fil ou référence) prioritaire sur domaine puis portail tiers / marque
            matched = next((req for req in eligible if _matches_exact(req, m)), None)
            if matched is None:
                matched = next((req for req in eligible if _matches(req, m)), None)
            if matched is None:
                matched = next((req for req in eligible if _matches_brand_privacy(req, m)), None)
        if matched is None:
            continue
        req = matched
        if bounce:
            category = summary = action_hint = action_url = analyzed_by = None
        else:
            analysis = _run_analyzer(analyzer, m.text, m.subject, req["broker_name"], req["email"], learned)
            category = analysis["category"]
            summary = analysis.get("summary") or None
            action_hint = analysis.get("action_hint") or None
            action_url = analysis.get("action_url") or None
            analyzed_by = analysis.get("analyzed_by") or "rules"
        db.add_message(conn, req["id"], req["slug"], "in", "bounce" if bounce else "reply",
                       m.received.isoformat(), m.sender, "", m.subject, m.text, mid, category,
                       summary=summary, action_hint=action_hint, action_url=action_url,
                       analyzed_by=analyzed_by)
        report.to_file.append((m.folder, m.uid))
        if bounce:
            if req["status"] != "bounced":
                db.update(conn, req["id"], status="bounced", replied_at=m.received.isoformat(),
                          reply_from=m.sender, reply_subject=m.subject)
                report.bounced.append(req["broker_name"])
                if req["slug"] not in report.bounced_slugs:
                    report.bounced_slugs.append(req["slug"])
        else:
            apply_outcome(conn, req, m, category, report)
            if category == "form":
                url = action_url or manual.form_request_in(classify.strip_quoted(m.text))[1]
                if manual.add_from_reply(conn, req["slug"], req["broker_name"], url,
                                         m.received, m.subject):
                    report.manual_new.append(req["broker_name"])


def apply_outcome(conn, req, m, category: str, report: RunReport) -> None:
    """Met à jour la demande d'après l'ensemble de ses réponses (voir classify)."""
    cats = [r[0] for r in conn.execute("SELECT category FROM messages WHERE request_id = ? AND kind = 'reply'",
                                       (req["id"],)) if r[0]]
    status, note = classify.outcome(cats)
    fields = {"replied_at": m.received.isoformat(), "reply_from": m.sender, "reply_subject": m.subject,
              "reply_excerpt": m.text.strip()[:2000]}
    if req["status"] == "done":
        # déjà clôturée (par vous ou automatiquement) : on signale seulement ce qui demande une action
        if category in ("id", "refused", "form", "confirm_link", "more_info", "moved", "other"):
            report.replied.append((req["broker_name"], m.sender, m.subject))
        return
    if status is None:
        return  # simple accusé de réception : la demande reste en attente, la relance est maintenue
    if status == "done" and category in ("deleted", "no_data"):
        db.update(conn, req["id"], status="done", closed_at=m.received.isoformat(), note=note, **fields)
        report.auto_closed.append((req["broker_name"], classify.LABELS[category]))
    elif category != "ack":
        db.update(conn, req["id"], status="replied", note=req["note"] or note, closed_at=None, **fields)
        report.replied.append((req["broker_name"], m.sender, m.subject))


def _effective_identity(conn, identity: letters.Identity, broker: Broker, minimize_for_ads: bool) -> letters.Identity:
    """Minimisation des données : n'envoie que nom + email aux régies pub et entreprises de Ma boîte mail."""
    if not minimize_for_ads:
        return identity
    cats = {c.strip() for c in broker.categories.split(",") if c.strip()}
    is_ads_only = bool(cats) and broker.source != "curated" and not (cats & set(FULL_ID_CATEGORIES))
    is_from_mailbox = False
    if broker.source == "custom":
        try:
            row = conn.execute("SELECT 1 FROM mailbox_companies WHERE added_slug = ? LIMIT 1", (broker.slug,)).fetchone()
            is_from_mailbox = row is not None
        except Exception:
            is_from_mailbox = False
    if is_ads_only or is_from_mailbox:
        return identity.minimized()
    return identity


def _send_request(conn, mailer, identity, broker: Broker, rnd: int, today: date,
                  report: RunReport, minimize_for_ads: bool = True,
                  modes: dict[str, str] | None = None) -> None:
    ref = new_reference()
    previous = [dict(r) for r in conn.execute(
        "SELECT round, reference, sent_at, status, replied_at FROM requests WHERE slug = ? ORDER BY round",
        (broker.slug,))]
    eff_id = _effective_identity(conn, identity, broker, minimize_for_ads)
    mode = (modes or {}).get(broker.slug, "keep_account" if broker.source == "platform" else "full")
    subject, body = letters.erasure(eff_id, broker.language, ref, previous, keep_account=(mode == "keep_account"))
    try:
        mid = mailer.send(broker.email, subject, body)
    except smtplib.SMTPRecipientsRefused as exc:
        # Adresse refusée immédiatement par le serveur SMTP : enregistrée comme rebond sans bloquer le cycle
        mid = db.fallback_message_id("smtp-refused", broker.slug, broker.email, ref)
        cur = conn.execute(
            "INSERT INTO requests (slug, broker_name, email, language, reference, round, status,"
            " sent_at, message_id, body, replied_at, reply_from, reply_subject) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (broker.slug, broker.name, broker.email, broker.language, ref, rnd, "bounced",
             today.isoformat(), mid, body, today.isoformat(), "smtp",
             "Destinataire refusé par le serveur SMTP"),
        )
        conn.commit()
        db.add_message(conn, cur.lastrowid, broker.slug, "in", "bounce", today.isoformat(),
                       "smtp", identity.email, f"Rebond SMTP ({broker.email})", str(exc),
                       db.fallback_message_id("smtp-bounce", ref, broker.email))
        report.bounced.append(broker.name)
        if broker.slug not in report.bounced_slugs:
            report.bounced_slugs.append(broker.slug)
        return
    except Exception as exc:  # on continue avec les autres brokers
        report.errors.append(f"{broker.name} ({broker.email}) : {exc}")
        return
    cur = conn.execute(
        "INSERT INTO requests (slug, broker_name, email, language, reference, round, status,"
        " sent_at, message_id, body) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (broker.slug, broker.name, broker.email, broker.language, ref, rnd, "sent",
         today.isoformat(), mid, body),
    )
    conn.commit()
    db.add_message(conn, cur.lastrowid, broker.slug, "out", "request", today.isoformat(),
                   identity.email, broker.email, subject, body, mid)
    report.sent.append(broker.name)


PRIORITY_CATEGORIES = ("addresses", "credit agency", "collection agency")
_SOURCE_ORDER = {"custom": 0, "curated": 1, "datenanfragen": 2, "eu": 3, "cppa": 4, "platform": 5}


def _priority(b: Broker) -> tuple:
    """Vos ajouts, puis curatés FR/B2B, puis FR, puis fichiers d'adresses/crédit, puis datarequests, EU, CPPA."""
    cats = b.categories.split(",")
    return (_SOURCE_ORDER.get(b.source, 3), b.language != "fr",
            not any(c in PRIORITY_CATEGORIES for c in cats), b.slug)


def _check_and_file(conn, mailer, report: RunReport, today: date, file_label: str | None,
                    analyzer=None) -> None:
    before = len(report.to_file)
    try:
        check_inbox(conn, mailer, report, today, analyzer=analyzer)
    except Exception as exc:
        report.errors.append(f"Lecture de la boîte mail impossible : {exc}")
    pending = report.to_file[before:]
    if file_label and pending:
        try:
            report.filed += mailer.file_messages(pending, file_label)
        except Exception as exc:
            report.errors.append(f"Rangement des réponses impossible : {exc}")


def run(conn, mailer, identity: letters.Identity, brokers: list[Broker],
        schedule: Schedule, today: date | None = None, check_replies: bool = True,
        file_label: str | None = None, send_new: bool = True, post_send_delay: float = 0.0,
        analyzer=None) -> RunReport:
    """`brokers` = brokers activés. Les demandes en cours chez un broker désactivé ne sont plus relancées.

    `file_label` : si renseigné, les réponses reconnues sont rangées dans ce libellé/dossier.
    `send_new` : False pour uniquement relever et ranger les réponses/rebonds sans rien envoyer.
    `post_send_delay` : si > 0 et des emails ont été envoyés, relève une 2e fois pour capter les
    accusés de réception et rebonds instantanés.
    """
    today = today or date.today()
    report = RunReport()
    budget = schedule.daily_limit
    active = {b.slug for b in brokers}

    # 1. Réponses et rebonds
    if check_replies:
        _check_and_file(conn, mailer, report, today, file_label, analyzer=analyzer)

    if not send_new:
        return report

    # 2. Relances et escalades + 3. Nouvelles demandes (une seule session SMTP si gérée par le mailer)
    session_ctx = getattr(mailer, "smtp_session", None)
    with (session_ctx() if callable(session_ctx) else nullcontext()):
        for req in db.open_requests(conn):
            if req["slug"] not in active:
                continue
            sent = date.fromisoformat(req["sent_at"])
            if req["status"] == "sent" and today >= sent + timedelta(schedule.reminder_after_days):
                if budget <= 0:
                    continue
                subject, body = letters.reminder(identity, req["language"], req["reference"],
                                                 sent, req["body"])
                try:
                    mid = mailer.send(req["email"], subject, body, in_reply_to=req["message_id"])
                except smtplib.SMTPRecipientsRefused as exc:
                    db.update(conn, req["id"], status="bounced", replied_at=today.isoformat(),
                              reply_from="smtp", reply_subject="Destinataire refusé par le serveur SMTP")
                    db.add_message(conn, req["id"], req["slug"], "in", "bounce", today.isoformat(),
                                   "smtp", identity.email, f"Rebond SMTP ({req['email']})", str(exc),
                                   db.fallback_message_id("smtp-bounce-rem", req["reference"], req["email"]))
                    report.bounced.append(req["broker_name"])
                    if req["slug"] not in report.bounced_slugs:
                        report.bounced_slugs.append(req["slug"])
                    continue
                except Exception as exc:
                    report.errors.append(f"Relance {req['broker_name']} : {exc}")
                    continue
                budget -= 1
                db.update(conn, req["id"], status="reminded", reminder_at=today.isoformat(),
                          reminder_message_id=mid)
                db.add_message(conn, req["id"], req["slug"], "out", "reminder", today.isoformat(),
                               identity.email, req["email"], subject, body, mid)
                report.reminded.append(req["broker_name"])
            elif req["status"] == "reminded":
                reminded = date.fromisoformat(req["reminder_at"])
                if today >= reminded + timedelta(schedule.escalate_after_days):
                    db.update(conn, req["id"], status="no_response", closed_at=today.isoformat())
                    report.escalated.append(req["broker_name"])

        due = due_brokers(conn, brokers, schedule, today)
        modes = db.request_modes(conn)
        for b, rnd in due[:max(budget, 0)]:
            _send_request(conn, mailer, identity, b, rnd, today, report,
                          minimize_for_ads=schedule.minimize_for_ads, modes=modes)
        report.remaining = max(len(due) - max(budget, 0), 0)

    # 4. Second passage rapide après envoi : capte et range les rebonds et accusés instantanés
    if check_replies and post_send_delay > 0 and (report.sent or report.reminded):
        time.sleep(post_send_delay)
        _check_and_file(conn, mailer, report, today, file_label, analyzer=analyzer)
    return report


def due_brokers(conn, brokers: list[Broker], schedule: Schedule, today: date):
    """Brokers à qui une (nouvelle) demande est due, par ordre de priorité."""
    latest = db.latest_by_slug(conn)
    due: list[tuple[Broker, int]] = []
    for b in brokers:
        last = latest.get(b.slug)
        if last is None:
            due.append((b, 1))
        elif last["status"] in ("replied", "done", "no_response"):
            if today >= date.fromisoformat(last["sent_at"]) + timedelta(schedule.renew_after_days):
                due.append((b, last["round"] + 1))
        elif last["status"] == "bounced" and last["email"].lower() != b.email.lower():
            due.append((b, last["round"] + 1))  # l'adresse a été corrigée dans la liste
    due.sort(key=lambda item: _priority(item[0]))
    return due
