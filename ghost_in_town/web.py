"""Interface web locale (http://127.0.0.1:8765), sans dépendance.

Sécurité : le serveur n'écoute que sur 127.0.0.1, vérifie l'en-tête Host (contre le
« DNS rebinding ») et exige un jeton secret, généré à chaque démarrage, sur toutes les
requêtes /api : un autre site ouvert dans le navigateur ne peut ni lire ni modifier vos données.
"""

from __future__ import annotations

import json
import secrets
import socket
import threading
import traceback
import webbrowser
from datetime import date, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import __version__, app, brokers as brokers_mod, classify, complaint, contacts, db, letters, mailbox, manual, reports
from .textutil import readable

STATIC = Path(__file__).parent / "web"
TOKEN = secrets.token_urlsafe(24)
MAX_BODY_BYTES = 2 * 1024 * 1024
CSP_HEADER = ("default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
              "img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")


class RunState:
    def __init__(self):
        self.lock = threading.Lock()
        self.running = False
        self.dry_run = False
        self.started = None
        self.finished = None
        self.output = ""
        self.ok = None

    def as_dict(self):
        with self.lock:
            return {"running": self.running, "dry_run": self.dry_run, "started": self.started,
                    "finished": self.finished, "output": self.output, "ok": self.ok}


RUN = RunState()


def _start_run(dry_run: bool, check_only: bool = False) -> bool:
    with RUN.lock:
        if RUN.running:
            return False
        RUN.running, RUN.dry_run, RUN.ok, RUN.output = True, dry_run, None, ""
        RUN.started, RUN.finished = datetime.now().isoformat(timespec="seconds"), None

    def work():
        try:
            report, text = app.run_cycle(dry_run=dry_run, check_only=check_only)
            if dry_run:
                text += f"\n\nSimulation : rien n'a été envoyé. Emails écrits dans {app.home() / 'outbox'}"
            with RUN.lock:
                RUN.output, RUN.ok = text, not report.errors
        except Exception as exc:
            with RUN.lock:
                RUN.output, RUN.ok = str(exc), False
        finally:
            with RUN.lock:
                RUN.running, RUN.finished = False, datetime.now().isoformat(timespec="seconds")

    threading.Thread(target=work, daemon=True).start()
    return True


# ------------------------------------------------------------------ API

_local = threading.local()
_upgraded_paths: set[str] = set()
_upgraded_lock = threading.Lock()


def conn():
    """Une connexion par requête HTTP, fermée à la fin de la requête."""
    if getattr(_local, "conn", None) is None:
        path = app.db_path()
        _local.conn = db.connect(path)
        key = str(path.resolve())
        with _upgraded_lock:
            needs_upgrade = key not in _upgraded_paths
        if needs_upgrade:
            app.upgrade_data(_local.conn)
            with _upgraded_lock:
                _upgraded_paths.add(key)
    return _local.conn


def _close_conn():
    c = getattr(_local, "conn", None)
    if c is not None:
        c.close()
        _local.conn = None


def _renew(cfg=None) -> int:
    return int((cfg or app.load_config())["schedule"]["renew_after_days"])


def api_state(_q, _body):
    cfg = app.load_config()
    c = conn()
    latest = db.latest_by_slug(c)
    counts = {}
    for r in latest.values():
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    brokers = app.enabled_brokers(c, cfg)
    due = app.engine.due_brokers(c, brokers, app.schedule_from(cfg), date.today())
    replies = c.execute(
        "SELECT r.slug, r.broker_name, r.reference, r.reply_subject, r.replied_at, r.note, "
        "(SELECT m.summary FROM messages m WHERE m.request_id = r.id AND m.kind = 'reply' "
        " AND COALESCE(m.category, '') != 'ack' ORDER BY m.at DESC, m.id DESC LIMIT 1) AS latest_summary, "
        "(SELECT m.category FROM messages m WHERE m.request_id = r.id AND m.kind = 'reply' "
        " AND COALESCE(m.category, '') != 'ack' ORDER BY m.at DESC, m.id DESC LIMIT 1) AS latest_category "
        "FROM requests r "
        "WHERE status = 'replied' AND round = (SELECT MAX(round) FROM requests WHERE slug = r.slug) "
        "ORDER BY replied_at DESC").fetchall()
    cnil = c.execute(
        "SELECT r.slug, r.broker_name, r.reference, r.closed_at FROM requests r "
        "WHERE status = 'no_response' AND round = (SELECT MAX(round) FROM requests WHERE slug = r.slug) "
        "ORDER BY closed_at DESC").fetchall()
    bounced = c.execute(
        "SELECT r.slug, r.broker_name, r.email FROM requests r WHERE status = 'bounced' "
        "AND round = (SELECT MAX(round) FROM requests WHERE slug = r.slug)").fetchall()
    sugs = db.bounce_suggestions(c)
    overrides = db.email_overrides(c)
    todo_bounced = []
    for r in bounced:
        d = dict(r)
        # si l'adresse a déjà été corrigée et attend le prochain envoi, on ne la signale plus comme cassée
        ov = overrides.get(r["slug"])
        if ov and ov["email"].lower() != r["email"].lower():
            continue
        d["suggestion"] = sugs.get(r["slug"])
        todo_bounced.append(d)
    recent = [dict(r) for r in c.execute(
        "SELECT m.slug, m.kind, m.at, m.subject, r.broker_name FROM messages m "
        "JOIN requests r ON r.id = m.request_id ORDER BY m.at DESC, m.id DESC LIMIT 12")]
    recent += [{"slug": r["slug"], "kind": "manual_" + r["kind"], "at": r["at"], "subject": r["note"],
                "broker_name": r["name"]} for r in c.execute(
        "SELECT e.slug, e.kind, e.at, e.note, t.name FROM manual_events e JOIN manual_tasks t ON t.slug = e.slug "
        "WHERE e.note NOT LIKE 'Liste publique%' ORDER BY e.at DESC, e.id DESC LIMIT 12")]
    recent = sorted(recent, key=lambda r: r["at"], reverse=True)[:12]
    tasks = manual.table(c, _renew(cfg))
    mailbox.ensure_schema(c)
    mb_total = c.execute("SELECT COUNT(*) FROM mailbox_companies").fetchone()[0]
    mb_slugs = {r[0] for r in c.execute("SELECT added_slug FROM mailbox_companies WHERE added_slug IS NOT NULL")}
    mb_contacted = len(mb_slugs)
    brokers_contacted = sum(1 for slug in latest if slug not in mb_slugs)
    return {
        "version": __version__,
        "configured": app.is_configured(cfg),
        "name": cfg["identity"]["full_name"],
        "counts": counts,
        "contacted": len(latest),
        "brokers_contacted": brokers_contacted,
        "mailbox_total": mb_total,
        "mailbox_contacted": mb_contacted,
        "enabled": len(brokers),
        "due": len(due),
        "daily_limit": int(cfg["schedule"]["daily_limit"]),
        "last_run": db.get_meta(c, "last_run"),
        "last_run_report": db.get_meta(c, "last_run_report"),
        "todo_replies": [dict(r) for r in replies],
        "todo_cnil": [dict(r) for r in cnil],
        "todo_id_wall": [t for t in tasks if t["status"] == "id_wall"],
        "todo_bounced": todo_bounced,
        "recent": recent,
        "todo_manual": [t for t in tasks if t["status"] == "todo"],
        "manual_done": sum(1 for t in tasks if t["status"] == "done"),
        "learned_count": len(db.learned_rules(c)),
        "run": RUN.as_dict(),
    }


def api_brokers(_q, _body):
    cfg = app.load_config()
    bcfg = cfg.get("brokers") or {}
    return {
        "brokers": app.brokers_table(conn(), cfg),
        "packs": {
            "include_eu": bool(bcfg.get("include_eu", False)),
            "include_cppa": bool(bcfg.get("include_cppa", False)),
            "include_platforms": bool(bcfg.get("include_platforms", False)),
        },
    }


def api_brokers_enable(_q, body):
    slugs = body.get("slugs") or []
    db.set_enabled(conn(), slugs, bool(body.get("enabled")))
    return {"ok": True, "count": len(slugs)}


def api_brokers_mode(_q, body):
    slug = (body.get("slug") or "").strip()
    mode = (body.get("mode") or "full").strip()
    if not slug:
        raise ValueError("Entreprise manquante.")
    db.set_request_mode(conn(), slug, mode)
    return {"ok": True, "slug": slug, "mode": mode}


def api_brokers_add(_q, body):
    slug = app.add_custom_broker(conn(), body.get("name", ""), body.get("email", ""),
                                 body.get("web", ""), body.get("language", "fr"))
    return {"ok": True, "slug": slug}


def api_brokers_delete(_q, body):
    app.delete_custom_broker(conn(), body.get("slug", ""))
    return {"ok": True}


def api_requests(q, _body):
    c = conn()
    scope = (q.get("scope") or ["all"])[0]
    mailbox.ensure_schema(c)
    mb_rows = c.execute("SELECT domain, data, added_slug, added_at FROM mailbox_companies "
                        "WHERE added_slug IS NOT NULL").fetchall()
    mb_slugs = {r["added_slug"] for r in mb_rows}
    rows = c.execute(
        "SELECT r.*, (SELECT COUNT(*) FROM messages m WHERE m.slug = r.slug) AS n_messages, "
        "(SELECT MAX(at) FROM messages m WHERE m.slug = r.slug) AS last_activity FROM requests r "
        "WHERE round = (SELECT MAX(round) FROM requests WHERE slug = r.slug) "
        "ORDER BY last_activity DESC").fetchall()
    keep = ("slug", "broker_name", "email", "reference", "round", "status", "sent_at",
            "reminder_at", "replied_at", "closed_at", "note", "n_messages", "last_activity")
    out = [{**{k: r[k] for k in keep}, "origin": "mailbox" if r["slug"] in mb_slugs else "brokers"} for r in rows]
    by_slug = {r["slug"]: r for r in out}
    # entreprises validées dans Ma boîte mail mais encore en file d'attente (pas encore d'email envoyé)
    for mr in mb_rows:
        slug = mr["added_slug"]
        if slug not in by_slug:
            data = json.loads(mr["data"])
            rec = {"slug": slug, "broker_name": data.get("name") or mr["domain"], "email": "",
                   "status": "queued", "n_messages": 0, "last_activity": mr["added_at"], "origin": "mailbox"}
            out.append(rec)
            by_slug[slug] = rec
    last_event = {r[0]: r[1] for r in c.execute("SELECT slug, MAX(at) FROM manual_events GROUP BY slug")}
    for t in manual.table(c, _renew()):
        if t["status"] == "ignored" and t["slug"] not in by_slug:
            continue
        if t["slug"] in by_slug:  # l'entreprise a aussi reçu des emails
            by_slug[t["slug"]]["manual_status"] = t["status"]
            by_slug[t["slug"]]["medium"] = t["medium"]
        else:
            out.append({"slug": t["slug"], "broker_name": t["name"], "email": "", "status": None,
                        "manual_status": t["status"], "medium": t["medium"], "n_messages": 0,
                        "last_activity": t["done_at"] or last_event.get(t["slug"]) or t["created_at"],
                        "origin": "brokers"})
    if scope in ("brokers", "mailbox"):
        out = [r for r in out if r["origin"] == scope]
    out.sort(key=lambda r: r["last_activity"] or "", reverse=True)
    return {"requests": out}


def api_search(q, _body):
    """Recherche unifiée instantanée : fils de suivi, Ma boîte mail et catalogue brokers."""
    term = (q.get("q") or [""])[0].strip().lower()
    if len(term) < 2:
        return {"threads": [], "mailbox": [], "brokers": []}
    c = conn()
    cfg = app.load_config()
    mailbox.ensure_schema(c)
    mb_slugs = {r[0] for r in c.execute("SELECT added_slug FROM mailbox_companies WHERE added_slug IS NOT NULL")}
    latest = db.latest_by_slug(c)
    threads = []
    for slug, r in latest.items():
        hay = f"{r['broker_name']} {r['email']} {r['reference']} {slug}".lower()
        if term in hay:
            threads.append({"slug": slug, "name": r["broker_name"], "email": r["email"], "status": r["status"],
                            "origin": "mailbox" if slug in mb_slugs else "brokers"})
    mb_hits = []
    for comp in mailbox.companies(c):
        hay = f"{comp['name']} {comp['domain']} {comp.get('sector', '')} {comp.get('contact', '')}".lower()
        if term in hay:
            mb_hits.append({"domain": comp["domain"], "name": comp["name"], "sector": comp.get("sector", ""),
                            "contact": comp.get("contact", ""), "ghost_status": comp.get("ghost_status"),
                            "thread_slug": comp.get("thread_slug")})
    broker_hits = []
    for b in app.brokers_table(c, cfg):
        if b["slug"] in mb_slugs:
            continue
        hay = f"{b['name']} {b['email']} {b['categories']} {b['slug']}".lower()
        if term in hay:
            broker_hits.append({"slug": b["slug"], "name": b["name"], "email": b["email"],
                                "enabled": b["enabled"], "status": b["status"]})
    return {"threads": threads[:6], "mailbox": mb_hits[:6], "brokers": broker_hits[:6]}


def api_thread(q, _body):
    slug = q.get("slug", [""])[0]
    c = conn()
    cfg = app.load_config()
    rounds = c.execute("SELECT id, reference, round, status, sent_at, reminder_at, replied_at, "
                       "closed_at, note, broker_name, email, language FROM requests WHERE slug = ? ORDER BY round",
                       (slug,)).fetchall()
    msgs = [{**dict(m), "body": readable(m["body"])} for m in c.execute(
        "SELECT id, request_id, direction, kind, at, sender, recipient, subject, body, category, "
        "summary, action_hint, action_url, analyzed_by "
        "FROM messages WHERE slug = ? ORDER BY at, id", (slug,))]
    task = next((t for t in manual.table(c, _renew(cfg)) if t["slug"] == slug), None)
    if task:
        task["events"] = manual.events(c, slug)
    last = rounds[-1] if rounds else None
    templates = (letters.reply_templates(app.identity_from(cfg), last["language"], last["reference"])
                 if last is not None else [])
    suggestion = db.bounce_suggestions(c).get(slug)
    override = db.email_overrides(c).get(slug)
    ident = app.identity_from(cfg)
    lang = last["language"] if last is not None else (task["language"] if task else "fr")
    stall_in = sum(1 for m in msgs if m["direction"] == "in" and m["kind"] == "reply"
                   and m.get("category") in ("refused", "id"))
    user_replied = any(m["direction"] == "out" and m["kind"] == "reply" for m in msgs)
    escalation_recommended = stall_in >= 2 or (stall_in >= 1 and user_replied)
    return {"slug": slug, "rounds": [dict(r) for r in rounds], "messages": msgs, "labels": classify.LABELS,
            "manual": task, "templates": templates, "suggestion": suggestion, "override": override,
            "identity_text": ident.lines(lang), "configured": app.is_configured(cfg),
            "ai_provider": (cfg.get("ai") or {}).get("provider") or "none",
            "escalation_recommended": escalation_recommended}


def api_thread_reply(_q, body):
    cfg = app.load_config()
    mid = app.reply_in_thread(conn(), cfg, body.get("slug", ""), body.get("subject", ""), body.get("body", ""))
    return {"ok": True, "message_id": mid}


def api_message_category(_q, body):
    mid = int(body.get("id") or 0)
    cat = body.get("category") or ""
    if cat not in classify.LABELS:
        raise ValueError("Catégorie invalide.")
    c = conn()
    cur = c.execute("UPDATE messages SET category = ?, analyzed_by = 'manual' WHERE id = ? AND kind = 'reply'",
                    (cat, mid))
    c.commit()
    if cur.rowcount == 0:
        raise ValueError("Message introuvable.")
    return {"ok": True}


def api_reanalyze(_q, body):
    slug = (body.get("slug") or "").strip() or None
    res = app.reanalyze_messages(conn(), app.load_config(), slug=slug)
    return {"ok": True, **res}


def api_bounced_find(_q, body):
    """Cherche la vraie adresse RGPD (ou formulaire) d'un broker en rebond, ou de tous les rebonds."""
    c = conn()
    cfg = app.load_config()
    slug = (body.get("slug") or "").strip()
    if slug:
        return app.find_bounced_email(c, cfg, slug)
    rows = c.execute(
        "SELECT r.slug FROM requests r WHERE status = 'bounced' "
        "AND round = (SELECT MAX(round) FROM requests WHERE slug = r.slug)").fetchall()
    results = []
    for r in rows:
        try:
            results.append(app.find_bounced_email(c, cfg, r["slug"]))
        except Exception as exc:
            results.append({"slug": r["slug"], "email": "", "source": "", "form_url": "", "error": str(exc)})
    return {"ok": True, "results": results}


def api_bounced_apply(_q, body):
    slug = (body.get("slug") or "").strip()
    email = (body.get("email") or "").strip()
    source = (body.get("source") or "corrigée").strip()
    if not slug:
        raise ValueError("Entreprise manquante.")
    app.apply_broker_email(conn(), app.load_config(), slug, email, source=source)
    return {"ok": True, "slug": slug, "email": email}


def api_moved_apply(_q, body):
    slug = (body.get("slug") or "").strip()
    email = (body.get("email") or "").strip()
    if not slug:
        raise ValueError("Entreprise manquante.")
    app.apply_moved_email(conn(), app.load_config(), slug, email)
    return {"ok": True, "slug": slug, "email": email}


def api_learned_get(_q, _body):
    c = conn()
    return {"rules": db.learned_rules(c), "shareable": db.shareable_learned_rules(c)}


def api_learned_add(_q, body):
    c = conn()
    res = app.teach_rule(c, body.get("category", ""), body.get("phrase", ""))
    reanalyze_slug = (body.get("reanalyze_slug") or "").strip() or None
    if reanalyze_slug:
        res["reanalyzed"] = app.reanalyze_messages(c, app.load_config(), slug=reanalyze_slug)
    return {"ok": True, **res}


def api_learned_delete(_q, body):
    db.delete_learned_rule(conn(), int(body.get("id") or 0))
    return {"ok": True}


def api_bounced_to_form(_q, body):
    slug = (body.get("slug") or "").strip()
    url = (body.get("url") or "").strip()
    if not slug or not url.startswith(("http://", "https://")):
        raise ValueError("Lien de formulaire invalide.")
    c = conn()
    row = c.execute("SELECT broker_name FROM requests WHERE slug = ? ORDER BY round DESC LIMIT 1", (slug,)).fetchone()
    name = row["broker_name"] if row else slug
    manual.add_from_reply(c, slug, name, url, date.today(), "Adresse email invalide — formulaire trouvé sur le site")
    db.set_enabled(c, [slug], False)
    db.clear_bounce_suggestion(c, slug)
    return {"ok": True}


def api_backup(_q, _body):
    c = conn()
    dump = {
        "exported_at": datetime.now().isoformat(timespec="seconds"),
        "version": __version__,
        "requests": [dict(r) for r in c.execute("SELECT * FROM requests ORDER BY id")],
        "messages": [dict(r) for r in c.execute("SELECT * FROM messages ORDER BY id")],
        "custom_brokers": [dict(r) for r in c.execute("SELECT * FROM custom_brokers ORDER BY slug")],
        "broker_email_overrides": [dict(r) for r in c.execute("SELECT * FROM broker_email_overrides ORDER BY slug")],
        "manual_tasks": [dict(r) for r in c.execute("SELECT * FROM manual_tasks ORDER BY slug")],
        "manual_events": [dict(r) for r in c.execute("SELECT * FROM manual_events ORDER BY id")],
        "learned_rules": [dict(r) for r in c.execute("SELECT * FROM learned_rules ORDER BY id")],
    }
    return dump


def api_complaint(q, _body):
    cfg = app.load_config()
    slug = q.get("slug", [""])[0]
    web = next((b.web for b in app.all_brokers(conn(), cfg) if b.slug == slug), "")
    return complaint.build(conn(), slug, app.identity_from(cfg), web)


def api_manual(_q, _body):
    return {"tasks": manual.table(conn(), _renew())}


def api_manual_done(_q, body):
    manual.mark_done(conn(), body.get("slug", ""), body.get("note") or "")
    return {"ok": True}


def api_manual_enable(_q, body):
    manual.set_enabled(conn(), body.get("slug", ""), bool(body.get("enabled")))
    return {"ok": True}


def api_manual_add(_q, body):
    slug = manual.add_custom(conn(), body.get("name", ""), body.get("url", ""),
                             "letter" if body.get("medium") == "letter" else "webform", body.get("address", ""))
    return {"ok": True, "slug": slug}


def api_manual_delete(_q, body):
    manual.delete_custom(conn(), body.get("slug", ""))
    return {"ok": True}


def api_manual_dismiss(_q, body):
    manual.dismiss_reply_task(conn(), body.get("slug", ""))
    return {"ok": True}


def api_manual_id_wall(_q, body):
    slug = (body.get("slug") or "").strip()
    return {"ok": True, **app.report_form_id_wall(conn(), app.load_config(), slug)}


def api_manual_letter(q, _body):
    cfg = app.load_config()
    return manual.letter_for(conn(), q.get("slug", [""])[0], app.identity_from(cfg))


def api_mark(_q, body):
    status = body.get("status")
    if status not in ("done", "replied", "no_response", "bounced"):
        raise ValueError("Statut invalide.")
    c = conn()
    row = c.execute("SELECT id FROM requests WHERE reference = ?", (body.get("reference"),)).fetchone()
    if not row:
        raise ValueError("Référence inconnue.")
    fields = {"status": status, "note": body.get("note") or None}
    fields["closed_at"] = date.today().isoformat() if status in ("done", "no_response") else None
    db.update(c, row["id"], **fields)
    return {"ok": True}


def api_reports(_q, _body):
    c = conn()
    months = reports.months_with_activity(c)
    current = reports.month_key(date.today())
    if current not in months:
        months.insert(0, current)
    return {"months": [{"key": m, "label": reports.month_label(m)} for m in months]}


def api_report(q, _body):
    key = q.get("month", [reports.month_key(date.today())])[0]
    scope = (q.get("scope") or ["all"])[0]
    r = reports.monthly(conn(), key, _renew(), scope=scope)
    r["text"] = reports.as_text(r)
    return r


def api_run_get(_q, _body):
    return RUN.as_dict()


def api_run_post(_q, body):
    if not _start_run(bool(body.get("dry_run")), check_only=bool(body.get("check_only"))):
        raise ValueError("Un cycle est déjà en cours.")
    return RUN.as_dict()


SETTINGS_FIELDS = {
    "identity": {"full_name": str, "email": str, "address": str, "phone": str, "birth_date": str,
                 "other_emails": list, "former_addresses": list, "minimize_for_ads": bool},
    "mail": {"username": str, "smtp_host": str, "smtp_port": int, "imap_host": str,
             "imap_port": int, "folders": list, "file_replies": bool, "label": str},
    "schedule": {"daily_limit": int, "reminder_after_days": int, "escalate_after_days": int,
                 "renew_after_days": int},
    "brokers": {"include_eu": bool, "include_cppa": bool, "include_platforms": bool},
    "report": {"email_summary": bool, "monthly": bool},
    "ai": {"provider": str, "model": str, "endpoint": str},
}
LIMITS = {"daily_limit": (1, 100), "reminder_after_days": (30, 120), "escalate_after_days": (7, 90),
          "renew_after_days": (30, 365), "smtp_port": (1, 65535), "imap_port": (1, 65535)}


def api_settings_get(_q, _body):
    cfg = app.load_config()
    out = {s: {k: cfg[s].get(k) for k in fields} for s, fields in SETTINGS_FIELDS.items()}
    pw, source = app.password_source(cfg)
    out["mail"]["has_password"] = bool(pw)
    out["mail"]["password_source"] = source
    key, key_src = app.ai_key_source(cfg)
    out["ai"]["has_api_key"] = bool(key)
    out["ai"]["api_key_source"] = key_src
    out["ai"]["default_models"] = classify.DEFAULT_MODELS
    return out


def _apply_settings(cfg, body):
    for section, fields in SETTINGS_FIELDS.items():
        for key, typ in fields.items():
            if key not in body.get(section, {}):
                continue
            v = body[section][key]
            if typ is list:
                v = [str(x).strip() for x in (v if isinstance(v, list) else str(v).split("\n")) if str(x).strip()]
            elif typ is int:
                v = int(v)
                lo, hi = LIMITS.get(key, (0, 10**6))
                if not lo <= v <= hi:
                    raise ValueError(f"{key} doit être compris entre {lo} et {hi}.")
            elif typ is bool:
                v = bool(v)
            else:
                v = str(v).strip()
            cfg[section][key] = v
    if not cfg["mail"].get("label"):
        cfg["mail"]["label"] = "Ghost-in-town"
    mail_body = body.get("mail") or {}
    if mail_body.get("clear_password"):
        cfg["mail"]["password"] = ""
    pw = mail_body.get("password")
    if pw:
        cfg["mail"]["password"] = pw.replace(" ", "")  # Google affiche le mot de passe par blocs
    ai_body = body.get("ai") or {}
    prov = (cfg["ai"].get("provider") or "none").lower()
    if prov not in ("none", "ollama", "gemini", "openai_compat"):
        raise ValueError("Fournisseur IA invalide.")
    cfg["ai"]["provider"] = prov
    if ai_body.get("clear_api_key"):
        cfg["ai"]["api_key"] = ""
    api_key = ai_body.get("api_key")
    if api_key:
        cfg["ai"]["api_key"] = str(api_key).strip()
    return cfg


def api_settings_post(_q, body):
    cfg = _apply_settings(app.load_config(), body)
    app.save_config(cfg)
    return {"ok": True, "configured": app.is_configured(cfg)}


def api_settings_test(_q, body):
    cfg = _apply_settings(app.load_config(), body)
    try:
        app.test_mail(cfg)
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    return {"ok": True}


def api_ai_test(_q, body):
    cfg = _apply_settings(app.load_config(), body)
    try:
        res = classify.test_ai(app.ai_config(cfg))
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    return {"ok": True, "result": res}


# ------------------------------------------------------------------ ma boîte mail

def _prefs_path():
    return app.home() / "mes_preferences_boite.json"


def api_mailbox(_q, _body):
    c = conn()
    cfg = app.load_config()
    preview_id = app.identity_from(cfg)
    if cfg.get("identity", {}).get("minimize_for_ads", True):
        preview_id = preview_id.minimized()
    preview = letters.erasure(preview_id, "fr", "GIT-XXXXXX")
    p_by_dom = brokers_mod.platforms_by_domain()
    comps = mailbox.companies(c)
    for comp in comps:
        dom = (comp.get("domain") or "").lower()
        pinfo = p_by_dom.get(dom) or p_by_dom.get(".".join(dom.split(".")[-2:]))
        if pinfo:
            comp["export_url"] = pinfo.get("export_url", "")
            comp["delete_url"] = pinfo.get("delete_url", "")
    return {"job": mailbox.JOB.as_dict(), "last_scan": mailbox.last_scan(c), "google_access": mailbox.google_access(c),
            "companies": comps, "prefs_file": _prefs_path().exists(),
            "followup": mailbox.followup(c, int(cfg["schedule"]["reminder_after_days"])),
            "configured": app.is_configured(cfg), "daily_limit": int(cfg["schedule"]["daily_limit"]),
            "letter": {"subject": preview[0], "body": preview[1]}}


def api_mailbox_scan(_q, body):
    cfg = app.load_config()
    if not app.is_configured(cfg):
        raise ValueError("Renseignez d'abord votre accès email dans les Paramètres.")
    settings = app.mail_settings_from(cfg)
    limit = max(0, int(body.get("limit") or 0))
    me = {cfg["identity"]["email"], cfg["mail"]["username"], *cfg["identity"].get("other_emails", [])}

    def work(job):
        job.set_status("Connexion à la boîte mail…")

        def progress(done, total):
            job.set_status(f"Lecture des en-têtes : {done} / {total}", done=done, total=total)

        headers = mailbox.fetch_headers(settings, limit, progress)
        job.set_status("Analyse des expéditeurs…")
        c = db.connect(app.db_path())
        try:
            found, ga = mailbox.analyse(headers, me, mailbox.load_prefs(_prefs_path()))
            mailbox.save_scan(c, found, ga, len(headers))
        finally:
            c.close()
        job.set_status(f"Terminé : {len(found)} entreprises trouvées dans {len(headers)} emails.")

    if not mailbox.JOB.start("scan", work):
        raise ValueError("Une analyse ou une désinscription est déjà en cours.")
    return mailbox.JOB.as_dict()


def api_mailbox_job(_q, _body):
    return mailbox.JOB.as_dict()


def api_mailbox_update(_q, body):
    fields = {k: v for k, v in (body.get("fields") or {}).items() if k in ("keep", "selected", "contact", "account_done")}
    mailbox.update(conn(), body.get("domains") or [], fields)
    return {"ok": True}


def _unique_slug(name: str, domain: str, taken: set[str]) -> str:
    slug = app.slugify(name)
    if slug not in taken:
        return slug
    dom_part = app.slugify(domain).removeprefix("perso-")
    cand = (slug[:max(10, 59 - len(dom_part))] + "-" + dom_part)[:60].rstrip("-")
    if cand not in taken:
        return cand
    i = 2
    while True:
        suffix = f"-{i}"
        cand = slug[:60 - len(suffix)].rstrip("-") + suffix
        if cand not in taken:
            return cand
        i += 1


def api_mailbox_add(_q, body):
    """Ajoute les entreprises validées aux brokers : le moteur habituel envoie la demande, relance et suit."""
    if (body.get("confirm") or "").strip().upper() != "VALIDER":
        raise ValueError("Tapez VALIDER pour confirmer.")
    c = conn()
    by_domain = {x["domain"]: x for x in mailbox.companies(c)}
    taken = {r["slug"] for r in c.execute("SELECT slug FROM custom_brokers")}
    added = []
    for d in body.get("domains") or []:
        x = by_domain.get(d)
        if not x or not x["can_add"] or not x["contact_ok"]:
            continue
        name = x["name"]
        slug = _unique_slug(name, d, taken)
        if slug != app.slugify(name):
            name = f"{name} ({d})"
        slug = app.add_custom_broker(c, name, x["contact"], "https://" + d, "fr", slug=slug)
        taken.add(slug)
        db.set_enabled(c, [slug], True)
        mailbox.mark_added(c, d, slug)
        added.append(x["name"])
    return {"ok": True, "added": added}


def api_mailbox_unsubscribe(_q, body):
    if (body.get("confirm") or "").strip().upper() != "VALIDER":
        raise ValueError("Tapez VALIDER pour confirmer.")
    cfg = app.load_config()
    if not app.is_configured(cfg):
        raise ValueError("Renseignez d'abord votre accès email dans les Paramètres.")
    mailer = app.SmtpImapMailer(app.mail_settings_from(cfg))
    targets = {x["domain"]: x for x in mailbox.companies(conn()) if x["unsub"] and not x["keep"]}
    domains = [d for d in body.get("domains") or [] if d in targets]

    def work(job):
        job.set_status(total=len(domains))
        c = db.connect(app.db_path())
        try:
            for i, d in enumerate(domains):
                res = mailbox.unsubscribe(targets[d]["unsub"], lambda to, s, b: mailer.send(to, s, b), domain=d)
                mailbox.save_unsub(c, d, res)
                job.set_status(f"{targets[d]['name']} : {res['detail']}", done=i + 1)
        finally:
            c.close()
        job.set_status(f"Terminé : {len(domains)} expéditeur(s) traité(s).")

    if not mailbox.JOB.start("unsubscribe", work):
        raise ValueError("Une analyse ou une désinscription est déjà en cours.")
    return mailbox.JOB.as_dict()


def api_mailbox_find_contacts(_q, _body):
    """Cherche la vraie adresse RGPD des entreprises dont l'adresse n'est que devinée."""
    targets = mailbox.lookup_targets(conn())
    if not targets:
        raise ValueError("Aucune adresse devinée à rechercher.")
    cache = app.home() / "datarequests_cache.json"

    def work(job):
        job.set_status("Téléchargement de la base datarequests.org…", total=len(targets))

        def progress(done, total, domain):
            job.set_status(f"Recherche des adresses : {done} / {total} ({domain})", done=done)

        found = contacts.find(targets, cache, progress)
        c = db.connect(app.db_path())
        try:
            mailbox.save_found(c, found)
        finally:
            c.close()
        job.set_status(f"Terminé : {len(found)} adresse(s) trouvée(s) sur {len(targets)}. "
                       f"Les autres restent devinées : vérifiez-les ou décochez ces entreprises.")

    if not mailbox.JOB.start("contacts", work):
        raise ValueError("Une analyse ou une désinscription est déjà en cours.")
    return mailbox.JOB.as_dict()


def api_mailbox_export(_q, _body):
    return mailbox.export_accounts(conn())


ROUTES = {
    ("GET", "/api/state"): api_state,
    ("GET", "/api/brokers"): api_brokers,
    ("POST", "/api/brokers/enable"): api_brokers_enable,
    ("POST", "/api/brokers/mode"): api_brokers_mode,
    ("POST", "/api/brokers/add"): api_brokers_add,
    ("POST", "/api/brokers/delete"): api_brokers_delete,
    ("GET", "/api/requests"): api_requests,
    ("GET", "/api/search"): api_search,
    ("GET", "/api/thread"): api_thread,
    ("POST", "/api/thread/reply"): api_thread_reply,
    ("POST", "/api/message/category"): api_message_category,
    ("POST", "/api/reanalyze"): api_reanalyze,
    ("POST", "/api/bounced/find"): api_bounced_find,
    ("POST", "/api/bounced/apply"): api_bounced_apply,
    ("POST", "/api/bounced/to-form"): api_bounced_to_form,
    ("POST", "/api/moved/apply"): api_moved_apply,
    ("GET", "/api/learned"): api_learned_get,
    ("POST", "/api/learned/add"): api_learned_add,
    ("POST", "/api/learned/delete"): api_learned_delete,
    ("GET", "/api/backup"): api_backup,
    ("POST", "/api/mark"): api_mark,
    ("GET", "/api/manual"): api_manual,
    ("GET", "/api/complaint"): api_complaint,
    ("POST", "/api/manual/done"): api_manual_done,
    ("POST", "/api/manual/enable"): api_manual_enable,
    ("POST", "/api/manual/add"): api_manual_add,
    ("POST", "/api/manual/delete"): api_manual_delete,
    ("POST", "/api/manual/dismiss"): api_manual_dismiss,
    ("POST", "/api/manual/id-wall"): api_manual_id_wall,
    ("GET", "/api/manual/letter"): api_manual_letter,
    ("GET", "/api/reports"): api_reports,
    ("GET", "/api/report"): api_report,
    ("GET", "/api/run"): api_run_get,
    ("POST", "/api/run"): api_run_post,
    ("GET", "/api/settings"): api_settings_get,
    ("POST", "/api/settings"): api_settings_post,
    ("POST", "/api/settings/test"): api_settings_test,
    ("POST", "/api/ai/test"): api_ai_test,
    ("GET", "/api/mailbox"): api_mailbox,
    ("GET", "/api/mailbox/job"): api_mailbox_job,
    ("POST", "/api/mailbox/scan"): api_mailbox_scan,
    ("POST", "/api/mailbox/update"): api_mailbox_update,
    ("POST", "/api/mailbox/add"): api_mailbox_add,
    ("POST", "/api/mailbox/unsubscribe"): api_mailbox_unsubscribe,
    ("GET", "/api/mailbox/export"): api_mailbox_export,
    ("POST", "/api/mailbox/find-contacts"): api_mailbox_find_contacts,
}


class Handler(BaseHTTPRequestHandler):
    server_version = "GhostInTown"

    def log_message(self, *args):  # pas de journal dans la console
        pass

    def _host_ok(self) -> bool:
        port = self.server.server_address[1]
        return self.headers.get("Host", "") in (f"127.0.0.1:{port}", f"localhost:{port}")

    def _send(self, code, payload, ctype="application/json; charset=utf-8"):
        data = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", CSP_HEADER)
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(data)

    def _handle(self, method):
        if not self._host_ok():
            return self._send(403, {"error": "Hôte refusé."})
        url = urlparse(self.path)
        if method == "GET" and url.path in ("/", "/index.html"):
            html = (STATIC / "index.html").read_text(encoding="utf-8").replace("__GHOST_TOKEN__", TOKEN)
            return self._send(200, html.encode(), "text/html; charset=utf-8")
        route = ROUTES.get((method, url.path))
        if route is None:
            return self._send(404, {"error": "Introuvable."})
        if not secrets.compare_digest(self.headers.get("X-Ghost-Token", ""), TOKEN):
            return self._send(403, {"error": "Jeton manquant ou invalide."})
        body = {}
        if method == "POST":
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                return self._send(400, {"error": "En-tête Content-Length invalide."})
            if n < 0:
                return self._send(400, {"error": "En-tête Content-Length invalide."})
            if n > MAX_BODY_BYTES:
                return self._send(413, {"error": "Requête trop volumineuse."})
            try:
                body = json.loads(self.rfile.read(n) or b"{}")
            except json.JSONDecodeError:
                return self._send(400, {"error": "JSON invalide."})
            if not isinstance(body, dict):
                return self._send(400, {"error": "Un objet JSON est attendu."})
        try:
            result = route(parse_qs(url.query), body)
            return self._send(200, result)
        except (ValueError, app.AlreadyRunning) as exc:
            return self._send(400, {"error": str(exc)})
        except Exception as exc:
            traceback.print_exc()
            return self._send(500, {"error": f"Erreur interne : {exc}"})
        finally:
            _close_conn()

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")


def _port_in_use(port: int) -> bool:
    with socket.socket() as s:
        return s.connect_ex(("127.0.0.1", port)) == 0


def serve(port: int = 8765, open_browser: bool = True) -> None:
    if _port_in_use(port):
        print(f"Le port {port} est déjà utilisé (l'interface est peut-être déjà ouverte).")
        print(f"Essayez http://127.0.0.1:{port} ou lancez avec --port 8766.")
        if open_browser:
            webbrowser.open(f"http://127.0.0.1:{port}")
        return
    httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    url = f"http://127.0.0.1:{port}"
    print(f"Ghost-in-town : interface disponible sur {url}")
    print("Fermez cette fenêtre (ou Ctrl+C) pour arrêter l'interface.")
    if open_browser:
        threading.Timer(0.6, webbrowser.open, args=(url,)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
