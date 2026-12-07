"""Fonctions communes à la ligne de commande et à l'interface web."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import tomllib
from contextlib import contextmanager
from dataclasses import asdict
from datetime import date, datetime
from pathlib import Path

from . import brokers as brokers_mod
from . import contacts, db, engine, letters, manual, netutil, reports, wincred
from .letters import Identity
from .mailer import DryRunMailer, MailSettings, SmtpImapMailer


def home() -> Path:
    return Path(os.environ.get("GHOST_HOME") or Path.cwd())


def config_path() -> Path:
    return home() / "config.toml"


def db_path(dry_run: bool = False) -> Path:
    return home() / ("ghost-dryrun.db" if dry_run else "ghost.db")


DEFAULTS = {
    "identity": {"full_name": "", "email": "", "address": "", "phone": "", "birth_date": "",
                 "other_emails": [], "former_addresses": [], "minimize_for_ads": True},
    "mail": {"username": "", "password": "", "smtp_host": "smtp.gmail.com", "smtp_port": 465,
             "imap_host": "imap.gmail.com", "imap_port": 993, "folders": ["INBOX"],
             "file_replies": True, "label": "Ghost-in-town"},
    "schedule": {"daily_limit": 10, "reminder_after_days": 35, "escalate_after_days": 15,
                 "renew_after_days": 90},
    "brokers": {"exclude": [], "custom_csv": "mes_brokers.csv",
                "include_eu": False, "include_cppa": False, "include_platforms": False},
    "report": {"email_summary": True, "monthly": True},
    "ai": {"provider": "none", "model": "", "api_key": "", "endpoint": "http://127.0.0.1:11434"},
}

AI_CRED_TARGETS = ("Ghost-in-town-AI", "Ghost-in-town AI", "GhostInTown-AI")


# ---------------------------------------------------------------- configuration

def load_config(path: Path | None = None) -> dict:
    path = path or config_path()
    cfg = json.loads(json.dumps(DEFAULTS))
    if path.exists():
        with open(path, "rb") as fh:
            for section, values in tomllib.load(fh).items():
                cfg.setdefault(section, {}).update(values)
    return cfg


def is_configured(cfg: dict) -> bool:
    i, m = cfg["identity"], cfg["mail"]
    return bool(i["full_name"] and i["email"] and m["username"] and mail_password(cfg))


def password_source(cfg: dict) -> tuple[str, str]:
    """(mot de passe, origine) : config.toml, variable d'environnement, puis coffre système (Windows / macOS)."""
    if cfg["mail"].get("password"):
        return cfg["mail"]["password"], "config"
    if os.environ.get("GHOST_MAIL_PASSWORD"):
        return os.environ["GHOST_MAIL_PASSWORD"], "env"
    target = cfg["mail"].get("credential_target")
    pw = wincred.find_password((target,) if target else wincred.DEFAULT_TARGETS)
    vault = "keychain" if sys.platform == "darwin" else "windows"
    return (pw, vault) if pw else ("", "")


def mail_password(cfg: dict) -> str:
    return password_source(cfg)[0]


def ai_key_source(cfg: dict) -> tuple[str, str]:
    """(clé API IA, origine) : config.toml, GHOST_AI_API_KEY, puis gestionnaire d'identification Windows."""
    ai = cfg.get("ai") or {}
    if ai.get("api_key"):
        return str(ai["api_key"]).strip(), "config"
    if os.environ.get("GHOST_AI_API_KEY"):
        return os.environ["GHOST_AI_API_KEY"].strip(), "env"
    target = ai.get("credential_target")
    key = wincred.find_password((target,) if target else AI_CRED_TARGETS)
    vault = "keychain" if sys.platform == "darwin" else "windows"
    return (key, vault) if key else ("", "")


def ai_config(cfg: dict) -> dict:
    ai = dict(cfg.get("ai") or {})
    ai["api_key"] = ai_key_source(cfg)[0]
    return ai


def make_analyzer(cfg: dict):
    from . import classify
    acfg = ai_config(cfg)
    return lambda text, subject="", broker_name="", current_email="", learned=(): classify.analyze(
        text, subject, broker_name, ai_cfg=acfg, current_email=current_email, learned=learned
    )


def _toml_value(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, (list, tuple)):
        return "[" + ", ".join(_toml_value(x) for x in v) + "]"
    return json.dumps(str(v), ensure_ascii=False)  # chaîne TOML de base (échappements JSON compatibles)


def save_config(cfg: dict, path: Path | None = None) -> None:
    path = path or config_path()
    out = ["# Configuration Ghost-in-town – modifiable depuis l'interface (Paramètres).",
           "# Contient vos données personnelles et votre mot de passe : ne le partagez pas.", ""]
    for section, values in cfg.items():
        out.append(f"[{section}]")
        out += [f"{k} = {_toml_value(v)}" for k, v in values.items()]
        out.append("")
    tmp = path.with_suffix(".tmp")
    tmp.write_text("\n".join(out), encoding="utf-8")
    if os.name != "nt":
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
    tmp.replace(path)


def identity_from(cfg: dict) -> Identity:
    i = cfg["identity"]
    return Identity(
        full_name=i["full_name"], email=i["email"], address=i.get("address", ""),
        phone=i.get("phone", ""), birth_date=i.get("birth_date", ""),
        other_emails=tuple(i.get("other_emails", [])),
        former_addresses=tuple(i.get("former_addresses", [])),
    )


def mail_settings_from(cfg: dict) -> MailSettings:
    m = cfg["mail"]
    return MailSettings(
        from_addr=cfg["identity"]["email"],
        from_name=m.get("from_name") or cfg["identity"]["full_name"],
        smtp_host=m["smtp_host"], smtp_port=int(m["smtp_port"]),
        imap_host=m["imap_host"], imap_port=int(m["imap_port"]),
        username=m["username"], password=mail_password(cfg),
        folders=tuple(m.get("folders", ["INBOX"])),
    )


def schedule_from(cfg: dict) -> engine.Schedule:
    vals = {k: int(v) for k, v in cfg["schedule"].items()
            if k in engine.Schedule.__dataclass_fields__ and k != "minimize_for_ads"}
    vals["minimize_for_ads"] = bool(cfg.get("identity", {}).get("minimize_for_ads", True))
    return engine.Schedule(**vals)


# ---------------------------------------------------------------- mise à niveau des données

def upgrade_data(conn) -> None:
    """Mises à niveau ponctuelles d'une base créée par une version précédente (une seule fois chacune)."""
    if db.get_meta(conn, "upgrade_html_bodies") != "1":
        # anciennes réponses enregistrées en HTML brut : conversion en texte lisible
        from .textutil import readable
        rows = conn.execute("SELECT m.id, m.body, m.at, m.subject, r.slug, r.broker_name FROM messages m "
                            "JOIN requests r ON r.id = m.request_id WHERE m.direction = 'in'").fetchall()
        for r in rows:
            text = readable(r["body"])
            if text != r["body"]:
                conn.execute("UPDATE messages SET body = ? WHERE id = ?", (text, r["id"]))
                conn.execute("UPDATE requests SET reply_excerpt = ? WHERE slug = ? AND reply_excerpt = ?",
                             (text[:2000], r["slug"], r["body"].strip()[:2000]))
                wants_form, url = manual.form_request_in(text)
                if wants_form:
                    manual.add_from_reply(conn, r["slug"], r["broker_name"], url,
                                          date.fromisoformat(r["at"]), r["subject"])
        db.set_meta(conn, "upgrade_html_bodies", "1")
    if db.get_meta(conn, "upgrade_classify_replies") != "1":
        _classify_existing_replies(conn)
        db.set_meta(conn, "upgrade_classify_replies", "1")
    if db.get_meta(conn, "upgrade_reply_analysis_v3") != "1":
        reanalyze_messages(conn, {"ai": {"provider": "none"}}, respect_manual=True)
        db.set_meta(conn, "upgrade_reply_analysis_v3", "1")


def _classify_existing_replies(conn) -> None:
    """Classe les réponses reçues avant cette version et met à jour les demandes « réponse reçue »."""
    from . import classify
    for m in conn.execute("SELECT id, subject, body FROM messages WHERE kind = 'reply' AND category IS NULL").fetchall():
        res = classify.analyze_rules(m["body"], m["subject"])
        conn.execute(
            "UPDATE messages SET category = ?, summary = ?, action_hint = ?, action_url = ?, analyzed_by = ? "
            "WHERE id = ?",
            (res["category"], res["summary"], res["action_hint"], res["action_url"], res["analyzed_by"], m["id"]),
        )
    conn.commit()
    # seules les demandes encore « réponse reçue » sont concernées : un statut choisi par vous n'est jamais modifié
    for req in conn.execute("SELECT * FROM requests WHERE status = 'replied'").fetchall():
        cats = [r[0] for r in conn.execute("SELECT category FROM messages WHERE request_id = ? AND kind = 'reply'",
                                           (req["id"],)) if r[0]]
        status, note = classify.outcome(cats)
        if status == "done":
            db.update(conn, req["id"], status="done", closed_at=req["replied_at"], note=req["note"] or note)
        elif status is None:  # seulement des accusés de réception : la demande redevient « en attente »
            db.update(conn, req["id"], status="reminded" if req["reminder_at"] else "sent", note=req["note"])
        elif not req["note"]:
            db.update(conn, req["id"], note=note)


def reanalyze_messages(conn, cfg: dict, slug: str | None = None, respect_manual: bool = False) -> dict:
    """Ré-analyse les réponses enregistrées (d'une entreprise ou de toute la base) et corrige les statuts."""
    from . import classify
    acfg = ai_config(cfg)
    where = "WHERE m.kind = 'reply'" + (" AND m.slug = ?" if slug else "")
    params = (slug,) if slug else ()
    learned = db.learned_rules(conn)
    rows = conn.execute(
        f"SELECT m.id, m.request_id, m.slug, m.at, m.subject, m.body, m.category, m.analyzed_by, "
        f"r.broker_name, r.email AS req_email "
        f"FROM messages m JOIN requests r ON r.id = m.request_id {where} ORDER BY m.at, m.id",
        params,
    ).fetchall()
    analyzed = 0
    changed = 0
    touched_reqs: set[int] = set()
    for m in rows:
        if respect_manual and m["analyzed_by"] == "manual":
            continue
        res = classify.analyze(m["body"], m["subject"], m["broker_name"], ai_cfg=acfg,
                               current_email=m["req_email"] or "", learned=learned)
        analyzed += 1
        if res["category"] != m["category"]:
            changed += 1
        conn.execute(
            "UPDATE messages SET category = ?, summary = ?, action_hint = ?, action_url = ?, analyzed_by = ? "
            "WHERE id = ?",
            (res["category"], res["summary"], res["action_hint"], res["action_url"], res["analyzed_by"], m["id"]),
        )
        touched_reqs.add(m["request_id"])
    conn.commit()

    # Ré-évaluer le statut et les éventuelles tâches « formulaire » pour chaque demande concernée
    for rid in touched_reqs:
        req = conn.execute("SELECT * FROM requests WHERE id = ?", (rid,)).fetchone()
        if req is None or req["status"] in ("bounced", "no_response"):
            continue
        replies = conn.execute(
            "SELECT at, subject, category, action_url FROM messages "
            "WHERE request_id = ? AND kind = 'reply' ORDER BY at, id",
            (rid,),
        ).fetchall()
        cats = [r["category"] for r in replies if r["category"]]
        status, note = classify.outcome(cats)

        # Nettoyer un faux positif « formulaire » si aucune réponse de la dernière demande n'est classée form
        is_latest = conn.execute(
            "SELECT MAX(round) FROM requests WHERE slug = ?", (req["slug"],)
        ).fetchone()[0] == req["round"]
        if is_latest:
            form_msgs = [r for r in replies if r["category"] == "form"]
            if form_msgs:
                last_f = form_msgs[-1]
                manual.add_from_reply(conn, req["slug"], req["broker_name"], last_f["action_url"] or "",
                                      date.fromisoformat(last_f["at"][:10]), last_f["subject"])
            else:
                conn.execute("DELETE FROM manual_tasks WHERE slug = ? AND origin = 'reply' AND done_at IS NULL",
                             (req["slug"],))
                conn.commit()

        if req["status"] == "done":
            continue  # ne jamais rouvrir une demande clôturée
        if status == "done":
            db.update(conn, rid, status="done", closed_at=req["replied_at"] or date.today().isoformat(),
                      note=note)
        elif status is None:
            new_st = "reminded" if req["reminder_at"] else "sent"
            if req["status"] != new_st:
                db.update(conn, rid, status=new_st, note=None, closed_at=None)
        else:
            db.update(conn, rid, status="replied", note=note, closed_at=None)

    provider = (acfg.get("provider") or "none").strip().lower()
    return {"analyzed": analyzed, "changed": changed, "provider": provider}


# ---------------------------------------------------------------- brokers

def slugify(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return ("perso-" + s)[:60] or "perso"


def all_brokers(conn, cfg: dict) -> list[brokers_mod.Broker]:
    """Tous les brokers connus (liste publique + packs activés + ajouts), désactivés compris, avec corrections."""
    b = cfg["brokers"]
    custom = b.get("custom_csv")
    found = brokers_mod.load_brokers(
        custom_csv=home() / custom if custom else None,
        include_eu=bool(b.get("include_eu", False)),
        include_cppa=bool(b.get("include_cppa", False)),
        include_platforms=bool(b.get("include_platforms", False)),
    )
    known = {x.slug for x in found}
    for r in conn.execute("SELECT * FROM custom_brokers ORDER BY name"):
        if r["slug"] not in known:
            found.append(brokers_mod.Broker(slug=r["slug"], name=r["name"], email=r["email"],
                                            web=r["web"], language=r["language"], source="custom"))
    overrides = db.email_overrides(conn)
    if overrides:
        for broker in found:
            ov = overrides.get(broker.slug)
            if ov and ov.get("email"):
                broker.email = ov["email"]
    return found


def _is_enabled(b: brokers_mod.Broker, choices: dict[str, bool], excluded: set[str]) -> bool:
    if b.slug in excluded:
        return False
    if b.slug in choices:
        return choices[b.slug]
    # par défaut : les entreprises où vous pourriez avoir un compte restent désactivées
    return not b.account_risk


def enabled_brokers(conn, cfg: dict) -> list[brokers_mod.Broker]:
    choices, excluded = db.enabled_choices(conn), set(cfg["brokers"].get("exclude", []))
    return [b for b in all_brokers(conn, cfg) if _is_enabled(b, choices, excluded)]


def brokers_table(conn, cfg: dict) -> list[dict]:
    choices, excluded = db.enabled_choices(conn), set(cfg["brokers"].get("exclude", []))
    modes = db.request_modes(conn)
    latest = db.latest_by_slug(conn)
    rows = []
    for b in all_brokers(conn, cfg):
        last = latest.get(b.slug)
        mode = modes.get(b.slug, "keep_account" if b.source == "platform" else "full")
        rows.append({**asdict(b), "enabled": _is_enabled(b, choices, excluded),
                     "account_risk": b.account_risk, "mode": mode,
                     "status": last["status"] if last else None,
                     "last_sent": last["sent_at"] if last else None})
    return rows


def add_custom_broker(conn, name: str, email: str, web: str = "", language: str = "fr",
                      slug: str | None = None) -> str:
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email.strip()):
        raise ValueError("Adresse email invalide.")
    if not name.strip():
        raise ValueError("Le nom est obligatoire.")
    web = web.strip()
    if web and not netutil.is_http_url(web):
        raise ValueError("L'adresse du site web doit commencer par http:// ou https://.")
    slug = slug or slugify(name)
    conn.execute("INSERT INTO custom_brokers (slug, name, email, web, language) VALUES (?,?,?,?,?) "
                 "ON CONFLICT(slug) DO UPDATE SET name=excluded.name, email=excluded.email, "
                 "web=excluded.web, language=excluded.language",
                 (slug, name.strip(), email.strip(), web, language if language in ("fr", "en") else "fr"))
    conn.commit()
    return slug


def delete_custom_broker(conn, slug: str) -> None:
    conn.execute("DELETE FROM custom_brokers WHERE slug = ?", (slug,))
    conn.execute("DELETE FROM broker_email_overrides WHERE slug = ?", (slug,))
    conn.execute("DELETE FROM bounce_suggestions WHERE slug = ?", (slug,))
    conn.commit()


def find_bounced_email(conn, cfg: dict, slug: str, *, cache: Path | None = None,
                       download=brokers_mod.download_records, get=contacts._get) -> dict:
    """Recherche le vrai email RGPD (ou formulaire) d'un broker dont l'adresse a rebondi."""
    broker = next((b for b in all_brokers(conn, cfg) if b.slug == slug), None)
    failed = {r[0].strip().lower() for r in conn.execute(
        "SELECT email FROM requests WHERE slug = ? AND status = 'bounced'", (slug,)) if r[0]}
    last_row = conn.execute("SELECT email, broker_name FROM requests WHERE slug = ? ORDER BY round DESC LIMIT 1",
                            (slug,)).fetchone()
    current_email = (broker.email if broker else (last_row["email"] if last_row else "")).strip()
    if current_email:
        failed.add(current_email.lower())
    domain = current_email.rsplit("@", 1)[-1].lower() if "@" in current_email else ""
    web_url = broker.web if broker else ""
    if not domain and web_url:
        from urllib.parse import urlparse
        domain = (urlparse(web_url).hostname or "").lower()
    if not domain:
        raise ValueError("Impossible de déterminer le domaine de cette entreprise.")
    res = contacts.find_replacement(domain, failed, web=web_url,
                                    cache=cache or (home() / "datarequests_cache.json"),
                                    download=download, get=get)
    db.save_bounce_suggestion(conn, slug, res.get("email", ""), res.get("source", ""), res.get("form_url", ""))
    return {"slug": slug, **res}


def apply_broker_email(conn, cfg: dict, slug: str, new_email: str, source: str = "corrigée") -> None:
    """Enregistre la nouvelle adresse d'un broker (intégré ou personnalisé) et le réactive pour relance."""
    cleaned = new_email.strip()
    if not re.fullmatch(r"[^@\s,;<>]+@[^@\s,;<>]+\.[A-Za-z]{2,}", cleaned):
        raise ValueError("Adresse email invalide.")
    db.set_email_override(conn, slug, cleaned, source=source)
    db.set_enabled(conn, [slug], True)


def apply_moved_email(conn, cfg: dict, slug: str, new_email: str) -> None:
    """Enregistre une adresse de redirection vérifiée et programme la relance immédiate sur la nouvelle adresse."""
    apply_broker_email(conn, cfg, slug, new_email, source="redirection réponse")
    req = conn.execute("SELECT id, email FROM requests WHERE slug = ? ORDER BY round DESC LIMIT 1", (slug,)).fetchone()
    if req is not None and req["email"].lower() != new_email.strip().lower():
        db.update(conn, req["id"], status="bounced",
                  note=f"Redirigée vers {new_email.strip()} — relance au prochain passage")


def teach_rule(conn, category: str, phrase: str) -> dict:
    """Enregistre une règle locale apprise (sans PII) pour le moteur hors-ligne."""
    from . import classify
    cat, norm = classify.validate_learned_rule(category, phrase)
    rid = db.add_learned_rule(conn, cat, norm)
    return {"id": rid, "category": cat, "phrase": norm, "rules": db.learned_rules(conn),
            "shareable": db.shareable_learned_rules(conn)}


def report_form_id_wall(conn, cfg: dict, slug: str, today: date | None = None) -> dict:
    """Workflow 'noid' / 'id_wall' : un formulaire web exige une photo de pièce d'identité.

    - Si l'entreprise a déjà une adresse email connue (fil ou catalogue), la demande bascule par email
      (avec courrier juridique art. 12.2 + 12.6 prêt à envoyer).
    - Sinon, la démarche passe en statut 'id_wall' et débloque directement le dossier de plainte CNIL.
    """
    today = today or date.today()
    task = conn.execute("SELECT * FROM manual_tasks WHERE slug = ?", (slug,)).fetchone()
    if task is None:
        raise ValueError("Démarche manuelle introuvable.")
    last_req = conn.execute("SELECT * FROM requests WHERE slug = ? ORDER BY round DESC LIMIT 1", (slug,)).fetchone()
    broker = next((b for b in all_brokers(conn, cfg) if b.slug == slug), None)
    known_email = (broker.email if broker and broker.email else (last_req["email"] if last_req else "")).strip()
    ident = identity_from(cfg)

    if known_email:
        # Poursuite par écrit via email plutôt que de céder au formulaire
        lang = last_req["language"] if last_req else (broker.language if broker else task["language"])
        ref = last_req["reference"] if last_req else engine.new_reference()
        subj, body = letters.id_wall_email(ident, lang, ref, task["url"] or "")
        manual.set_enabled(conn, slug, False)
        conn.execute("UPDATE manual_tasks SET note = ? WHERE slug = ?",
                     ("Formulaire exigeant une pièce d'identité — poursuite par email", slug))
        conn.execute("INSERT INTO manual_events (slug, at, kind, note) VALUES (?,?,?,?)",
                     (slug, today.isoformat(), "id_wall", f"Bascule par email ({known_email})"))
        conn.commit()
        if not last_req:
            db.set_enabled(conn, [slug], True)
        return {
            "mode": "reply" if last_req else "email",
            "slug": slug,
            "email": known_email,
            "subject": subj,
            "body": body,
            "complaint_ready": False,
            "message": f"Vous avez eu raison de refuser. Poursuivez par email à {known_email} (art. 12.6 RGPD).",
        }

    manual.mark_id_wall(conn, slug, today=today)
    return {
        "mode": "id_wall",
        "slug": slug,
        "email": "",
        "complaint_ready": True,
        "message": "Cette entreprise ne publie aucun email et son seul formulaire exige une pièce d'identité : "
                   "le dossier de plainte CNIL est prêt (pensez à joindre une capture d'écran du formulaire).",
    }


def reply_in_thread(conn, cfg: dict, slug: str, subject: str, body: str, mailer=None) -> str:
    """Envoie une réponse directement dans un fil existant et l'enregistre dans l'historique."""
    body = (body or "").strip()
    if not body:
        raise ValueError("Le message est vide.")
    req = conn.execute("SELECT * FROM requests WHERE slug = ? ORDER BY round DESC LIMIT 1", (slug,)).fetchone()
    if req is None:
        raise ValueError("Aucune demande trouvée pour cette entreprise.")
    if not is_configured(cfg):
        raise ValueError("Renseignez d'abord votre accès email dans les Paramètres.")
    last_in = conn.execute(
        "SELECT sender, subject, message_id FROM messages WHERE request_id = ? AND direction = 'in' "
        "ORDER BY at DESC, id DESC LIMIT 1", (req["id"],)).fetchone()
    to_addr = (last_in["sender"] if last_in and last_in["sender"] and "@" in last_in["sender"]
               and not last_in["sender"].startswith(engine.BOUNCE_SENDERS) else req["email"])
    in_reply_to = (last_in["message_id"] if last_in and last_in["message_id"] else req["message_id"])
    subj = (subject or "").strip()
    if not subj:
        base_subj = (last_in["subject"] if last_in and last_in["subject"]
                     else f"Demande d'effacement – réf. {req['reference']}")
        subj = base_subj if base_subj.lower().startswith("re:") else f"Re: {base_subj}"
    if req["reference"] not in subj:
        subj = f"{subj} ({req['reference']})"
    m = mailer or SmtpImapMailer(mail_settings_from(cfg))
    mid = m.send(to_addr, subj, body, in_reply_to=in_reply_to)
    today_s = date.today().isoformat()
    db.add_message(conn, req["id"], slug, "out", "reply", today_s,
                   cfg["identity"]["email"], to_addr, subj, body, mid)
    if req["status"] == "replied":
        db.update(conn, req["id"], status="sent", note="Réponse envoyée par vous — en attente de suite")
    return mid


# ---------------------------------------------------------------- cycle

class AlreadyRunning(RuntimeError):
    pass


@contextmanager
def run_lock(stale_after: int = 3600):
    """Empêche deux cycles simultanés (tâche planifiée + bouton de l'interface)."""
    lock = home() / "ghost.lock"
    try:
        if lock.exists() and time.time() - lock.stat().st_mtime > stale_after:
            lock.unlink()
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        raise AlreadyRunning("Un cycle est déjà en cours.") from None
    try:
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
        yield
    finally:
        lock.unlink(missing_ok=True)


def format_report(r: engine.RunReport) -> str:
    lines = [f"Demandes envoyées : {len(r.sent)}", f"Relances envoyées : {len(r.reminded)}"]
    if r.auto_closed:
        lines.append("\nDemandes clôturées automatiquement d'après la réponse reçue :")
        lines += [f"  - {n} : {why}" for n, why in r.auto_closed]
    if r.manual_new:
        lines.append("\nCes entreprises demandent de passer par leur formulaire (onglet Brokers → À faire soi-même) :")
        lines += [f"  - {n}" for n in r.manual_new]
    if r.manual_due:
        lines.append(f"Démarches à faire vous-même (formulaire ou courrier) : {r.manual_due}")
    if r.filed:
        lines.append(f"Réponses rangées hors de la boîte de réception : {r.filed}")
    if r.remaining:
        lines.append(f"Encore {r.remaining} demande(s) à envoyer lors des prochains passages (limite quotidienne).")
    if r.replied:
        lines.append("\nNouvelles réponses (à lire, certaines demandent une vérification d'identité) :")
        lines += [f"  - {n} — {s} — « {subj} »" for n, s, subj in r.replied]
    if r.bounced:
        lines.append("\nAdresses invalides (à corriger ou désactiver dans l'onglet Brokers) :")
        lines += [f"  - {n}" for n in r.bounced]
    if r.escalated:
        lines.append("\nSans réponse malgré la relance — vous pouvez saisir la CNIL "
                     "(https://www.cnil.fr/fr/adresser-une-plainte) :")
        lines += [f"  - {n}" for n in r.escalated]
    if r.errors:
        lines.append("\nErreurs :")
        lines += [f"  - {e}" for e in r.errors]
    return "\n".join(lines)


def run_cycle(dry_run: bool = False, today: date | None = None,
              check_only: bool = False) -> tuple[engine.RunReport, str]:
    cfg = load_config()
    if not dry_run and not is_configured(cfg):
        raise RuntimeError("Configuration incomplète : renseignez votre identité et votre accès email "
                           "dans les Paramètres.")
    today = today or date.today()
    identity = identity_from(cfg)
    settings = mail_settings_from(cfg)
    with run_lock():
        conn = db.connect(db_path(dry_run))
        upgrade_data(conn)
        # les réglages de l'interface (brokers désactivés) vivent dans la vraie base
        prefs = db.connect(db_path()) if dry_run else conn
        try:
            brokers = enabled_brokers(prefs, cfg)
            mailer = DryRunMailer(settings, home() / "outbox") if dry_run else SmtpImapMailer(settings)
            real_smtp = not dry_run and hasattr(mailer, "send_delay")
            if real_smtp:
                mailer.send_delay = (1.5, 3.5)
            label = (cfg["mail"].get("label") or "Ghost-in-town").strip()
            report = engine.run(conn, mailer, identity, brokers, schedule_from(cfg), today=today,
                                check_replies=not dry_run,
                                file_label=label if cfg["mail"].get("file_replies", True) else None,
                                send_new=not check_only,
                                post_send_delay=10.0 if (real_smtp and not check_only) else 0.0,
                                analyzer=make_analyzer(cfg))
            if not dry_run:
                report.manual_due = len(manual.due(conn, int(cfg["schedule"]["renew_after_days"]), today))
                for bslug in report.bounced_slugs:
                    try:
                        find_bounced_email(conn, cfg, bslug)
                    except Exception:
                        pass
            text = format_report(report)
            if not dry_run:
                db.set_meta(conn, "last_run", datetime.now().isoformat(timespec="minutes"))
                db.set_meta(conn, "last_run_report", text)
                if not check_only:
                    _send_summaries(conn, cfg, mailer, identity, report, text, today)
        finally:
            if dry_run:
                prefs.close()
            conn.close()
    return report, text


def _send_summaries(conn, cfg, mailer, identity, report, text, today) -> None:
    opts = cfg["report"]
    if report.has_news() and opts.get("email_summary", True):
        try:
            mailer.send(identity.email, "Ghost-in-town : du nouveau sur vos demandes RGPD", text)
        except Exception as exc:
            report.errors.append(f"Résumé non envoyé : {exc}")
    key = reports.due_monthly_report(conn, today)
    if key and opts.get("monthly", True):
        r = reports.monthly(conn, key, int(cfg["schedule"]["renew_after_days"]), today)
        try:
            mailer.send(identity.email, f"Ghost-in-town : bilan de {r['label']}", reports.as_text(r))
            db.set_meta(conn, "last_monthly_report", key)
        except Exception as exc:
            report.errors.append(f"Bilan mensuel non envoyé : {exc}")


def test_mail(cfg: dict) -> None:
    SmtpImapMailer(mail_settings_from(cfg)).test_connection()


# ---------------------------------------------------------------- installation Windows

def _is_windows() -> bool:
    return os.name == "nt"


def desktop_dir() -> Path:
    """Vrai dossier Bureau (souvent redirigé vers OneDrive : ...\\OneDrive\\Bureau)."""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders") as key:
            value, _ = winreg.QueryValueEx(key, "Desktop")
        path = Path(os.path.expandvars(value))
        if path.is_dir():
            return path
    except (ImportError, OSError):
        pass
    profile = Path(os.environ.get("USERPROFILE", str(Path.home())))
    for candidate in (profile / "Desktop", profile / "OneDrive" / "Bureau", profile / "OneDrive" / "Desktop",
                      profile / "Bureau"):
        if candidate.is_dir():
            return candidate
    return profile


def _pythonw() -> str:
    exe = Path(sys.executable)
    w = exe.with_name("pythonw.exe")
    return str(w if w.exists() else exe)


def _bat_escape(text: str) -> str:
    return text.replace("%", "%%")


def install_windows(start_hour: str = "13:17") -> list[str]:
    """Raccourci bureau + lancement à l'ouverture de session + passage quotidien de secours."""
    if not _is_windows():
        raise RuntimeError("Cette commande est prévue pour Windows. Sous Linux/macOS, utilisez cron "
                           "(voir le README).")
    done = []
    base = str(home())
    py, pyw = sys.executable, _pythonw()
    b_base, b_py, b_pyw = _bat_escape(base), _bat_escape(py), _bat_escape(pyw)
    desktop = desktop_dir()
    shortcut = desktop / "Ghost-in-town.bat"
    shortcut.write_text(
        f'@echo off\r\nchcp 65001 >nul\r\ncd /d "{b_base}"\r\ntitle Ghost-in-town\r\n'
        f'echo Interface Ghost-in-town ouverte dans votre navigateur.\r\n'
        f'echo Laissez cette fenetre ouverte pendant l\'utilisation ; fermez-la pour quitter.\r\n'
        f'"{b_py}" -m ghost_in_town ui\r\n', encoding="utf-8")
    done.append(f"Raccourci créé sur le bureau : {shortcut}")

    startup = Path(os.environ["APPDATA"]) / "Microsoft/Windows/Start Menu/Programs/Startup"
    startup.mkdir(parents=True, exist_ok=True)
    launcher = startup / "Ghost-in-town (cycle).bat"
    launcher.write_text(
        f'@echo off\r\nchcp 65001 >nul\r\ncd /d "{b_base}"\r\nstart "" "{b_pyw}" -m ghost_in_town run --log\r\n',
        encoding="utf-8")
    done.append(f"Lancement automatique à l'ouverture de session : {launcher}")

    cmd = f'cmd /c cd /d "{base}" && "{pyw}" -m ghost_in_town run --log'
    res = subprocess.run(["schtasks", "/Create", "/F", "/SC", "DAILY", "/ST", start_hour,
                          "/TN", "Ghost-in-town", "/TR", cmd], capture_output=True, text=True)
    if res.returncode == 0:
        done.append(f"Passage quotidien de secours programmé à {start_hour}.")
    else:
        done.append(f"Tâche quotidienne non créée : {res.stderr.strip() or res.stdout.strip()}")
    return done
