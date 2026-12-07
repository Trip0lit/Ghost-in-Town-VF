"""Démarches à faire soi-même : entreprises à formulaire ou à courrier, et réponses du type
« merci d'utiliser notre formulaire ». L'outil tient la liste, l'utilisateur fait la démarche
puis clique sur « Fait » ; un rappel revient tous les `renew_days` jours.
"""

from __future__ import annotations

import re
from datetime import date, timedelta

from . import brokers as brokers_mod
from . import letters

FORM_HINTS = re.compile(
    r"web ?form|online form|request form|removal form|opt[- ]?out form|deletion form|"
    r"privacy (portal|center|centre|request form)|data subject (request|access) (form|portal)|"
    r"fill (out|in) (the|our|this) form|submit (a|your) request (via|through|using|on)|"
    r"(?:utiliser|remplir|compl[ée]ter|passer par|soumettre .{0,25}(?:via|par|sur))\s+(?:notre|le|ce|un)\s+formulaire|"
    r"formulaire (?:en ligne|web|d[ée]di[ée]|de demande|rgpd|d'exercice|de droits|de confidentialit)|"
    r"portail (de confidentialit|vie priv|donn)",
    re.IGNORECASE)
URL = re.compile(r"https?://[^\s<>\"')\]]+")
URL_HINTS = re.compile(r"privacy|form|request|dsar|removal|opt-?out|delete|deletion|gdpr|rgpd|"
                       r"donnees|données|confidential|rights|droits", re.IGNORECASE)
TAKEN_IN_CHARGE = re.compile(
    r"(votre demande (?:va [êe]tre|est|a [ée]t[ée]) prise en (?:charge|compte)|"
    r"nous (?:vous )?confirmons la r[ée]ception|we confirm the receipt of your request)",
    re.IGNORECASE,
)


def form_request_in(text: str) -> tuple[bool, str]:
    """La réponse demande-t-elle de passer par un formulaire ? Renvoie (oui/non, lien trouvé)."""
    if not text or not FORM_HINTS.search(text):
        return False, ""
    urls = [u.rstrip(".,;:") for u in URL.findall(text)]
    best = next((u for u in urls if URL_HINTS.search(u)), urls[0] if urls else "")
    # Si le message confirme explicitement que la demande email est prise en charge et ne fournit
    # aucun lien de formulaire dédié, il s'agit d'un simple accusé de réception (ex. pied de page).
    if not best and TAKEN_IN_CHARGE.search(text):
        return False, ""
    return True, best


def _event(conn, slug: str, at: str, kind: str, note: str = "") -> None:
    conn.execute("INSERT INTO manual_events (slug, at, kind, note) VALUES (?,?,?,?)", (slug, at, kind, note))


def sync_list(conn, today: date | None = None) -> None:
    """Ajoute / met à jour les entreprises à formulaire ou à courrier de la liste publique."""
    today_s = (today or date.today()).isoformat()
    listed = brokers_mod.load_manual()
    # entreprises retirées de la liste publique : on les retire aussi de la base locale
    keep = {b.slug for b in listed}
    gone = [r[0] for r in conn.execute("SELECT slug FROM manual_tasks WHERE origin = 'list'") if r[0] not in keep]
    for slug in gone:
        conn.execute("DELETE FROM manual_tasks WHERE slug = ?", (slug,))
        conn.execute("DELETE FROM manual_events WHERE slug = ?", (slug,))
    for b in listed:
        cur = conn.execute(
            "INSERT INTO manual_tasks (slug, name, medium, url, address, categories, language, origin,"
            " created_at) VALUES (?,?,?,?,?,?,?,'list',?) ON CONFLICT(slug) DO NOTHING",
            (b.slug, b.name, b.medium, b.url, b.address, b.categories, b.language, today_s))
        if cur.rowcount:
            _event(conn, b.slug, today_s, "added", "Liste publique")
        else:
            conn.execute("UPDATE manual_tasks SET name=?, medium=?, url=?, address=?, categories=?, language=?"
                         " WHERE slug=? AND origin='list'",
                         (b.name, b.medium, b.url, b.address, b.categories, b.language, b.slug))
    conn.commit()


def add_from_reply(conn, slug: str, name: str, url: str, today: date, subject: str) -> bool:
    """Une entreprise demande de passer par son formulaire : crée (ou rouvre) la démarche."""
    t = today.isoformat()
    row = conn.execute("SELECT done_at, origin FROM manual_tasks WHERE slug = ?", (slug,)).fetchone()
    reason = f"Demandé dans sa réponse « {subject[:120]} »"
    if row is None:
        conn.execute("INSERT INTO manual_tasks (slug, name, medium, url, origin, reason, created_at)"
                     " VALUES (?,?,?,?,'reply',?,?)", (slug, name, "webform", url, reason, t))
        _event(conn, slug, t, "added", reason)
    elif row["done_at"]:
        conn.execute("UPDATE manual_tasks SET done_at = NULL, reason = ?, url = COALESCE(NULLIF(?, ''), url)"
                     " WHERE slug = ?", (reason, url, slug))
        _event(conn, slug, t, "reopened", reason)
    else:
        return False
    conn.commit()
    return True


def add_custom(conn, name: str, url: str, medium: str = "webform", address: str = "",
               today: date | None = None) -> str:
    if not name.strip():
        raise ValueError("Le nom est obligatoire.")
    if medium == "webform" and not url.strip().startswith(("http://", "https://")):
        raise ValueError("Indiquez le lien du formulaire (https://…).")
    slug = "manuel-" + re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:50]
    t = (today or date.today()).isoformat()
    conn.execute("INSERT INTO manual_tasks (slug, name, medium, url, address, language, origin, created_at)"
                 " VALUES (?,?,?,?,?,'fr','custom',?) ON CONFLICT(slug) DO UPDATE SET name=excluded.name,"
                 " medium=excluded.medium, url=excluded.url, address=excluded.address",
                 (slug, name.strip(), medium, url.strip(), address.strip(), t))
    _event(conn, slug, t, "added", "Ajout manuel")
    conn.commit()
    return slug


def delete_custom(conn, slug: str) -> None:
    conn.execute("DELETE FROM manual_tasks WHERE slug = ? AND origin = 'custom'", (slug,))
    conn.commit()


def dismiss_reply_task(conn, slug: str) -> None:
    """Annule une démarche formulaire détectée à tort dans un accusé de réception et remet la demande en attente."""
    conn.execute("DELETE FROM manual_tasks WHERE slug = ? AND origin = 'reply'", (slug,))
    conn.execute("DELETE FROM manual_events WHERE slug = ?", (slug,))
    req = conn.execute("SELECT id, reminder_at FROM requests WHERE slug = ? ORDER BY round DESC LIMIT 1",
                       (slug,)).fetchone()
    if req is not None:
        conn.execute("UPDATE messages SET category = 'ack' WHERE request_id = ? AND category = 'form'", (req["id"],))
        new_st = "reminded" if req["reminder_at"] else "sent"
        conn.execute("UPDATE requests SET status = ?, note = NULL, closed_at = NULL WHERE id = ?",
                     (new_st, req["id"]))
    conn.commit()


def mark_done(conn, slug: str, note: str = "", today: date | None = None) -> None:
    t = (today or date.today()).isoformat()
    row = conn.execute("SELECT origin FROM manual_tasks WHERE slug = ?", (slug,)).fetchone()
    if row is None:
        raise ValueError("Démarche inconnue.")
    conn.execute("UPDATE manual_tasks SET done_at = ?, note = ?, id_wall = 0 WHERE slug = ?", (t, note or None, slug))
    _event(conn, slug, t, "done", note or "")
    if row["origin"] == "reply":
        # la demande email correspondante est considérée comme traitée
        conn.execute("UPDATE requests SET status = 'done', closed_at = ?, note = COALESCE(note, ?)"
                     " WHERE slug = ? AND status IN ('sent', 'reminded', 'replied') AND round ="
                     " (SELECT MAX(round) FROM requests WHERE slug = ?)",
                     (t, "Formulaire rempli", slug, slug))
    conn.commit()


def mark_id_wall(conn, slug: str, today: date | None = None) -> dict:
    """Marque un formulaire sans alternative email comme bloqué par une demande abusive de pièce d'identité."""
    t = (today or date.today()).isoformat()
    row = conn.execute("SELECT * FROM manual_tasks WHERE slug = ?", (slug,)).fetchone()
    if row is None:
        raise ValueError("Démarche inconnue.")
    conn.execute(
        "UPDATE manual_tasks SET id_wall = 1, done_at = NULL, "
        "note = 'Formulaire exigeant une pièce d''identité (refusé — plainte CNIL prête)' WHERE slug = ?",
        (slug,),
    )
    _event(conn, slug, t, "id_wall", "Le formulaire exige une pièce d'identité")
    conn.commit()
    return dict(conn.execute("SELECT * FROM manual_tasks WHERE slug = ?", (slug,)).fetchone())


def set_enabled(conn, slug: str, enabled: bool) -> None:
    conn.execute("UPDATE manual_tasks SET enabled = ?, id_wall = CASE WHEN ? = 0 THEN 0 ELSE id_wall END WHERE slug = ?",
                 (int(enabled), int(enabled), slug))
    conn.commit()


def _risk(row) -> bool:
    return row["origin"] == "list" and brokers_mod.ManualBroker(
        row["slug"], row["name"], row["medium"], categories=row["categories"]).account_risk


def status_of(row, renew_days: int, today: date) -> tuple[str, str | None]:
    """(statut, prochaine échéance). Statuts : todo | id_wall | done | ignored."""
    enabled = bool(row["enabled"]) if row["enabled"] is not None else not _risk(row)
    if not enabled:
        return "ignored", None
    if row["id_wall"]:
        return "id_wall", None
    if not row["done_at"]:
        return "todo", None
    if row["origin"] == "reply":
        return "done", None  # rouverte automatiquement si l'entreprise le redemande
    nxt = date.fromisoformat(row["done_at"]) + timedelta(renew_days)
    return ("todo" if today >= nxt else "done"), nxt.isoformat()


def table(conn, renew_days: int, today: date | None = None) -> list[dict]:
    today = today or date.today()
    sync_list(conn, today)
    out = []
    for r in conn.execute("SELECT * FROM manual_tasks ORDER BY name COLLATE NOCASE"):
        status, nxt = status_of(r, renew_days, today)
        out.append({**dict(r), "status": status, "next_due": nxt, "account_risk": _risk(r)})
    order = {"id_wall": 0, "todo": 1, "done": 2, "ignored": 3}
    return sorted(out, key=lambda x: (order[x["status"]], x["name"].lower()))


def due(conn, renew_days: int, today: date | None = None) -> list[dict]:
    return [t for t in table(conn, renew_days, today) if t["status"] == "todo"]


def events(conn, slug: str) -> list[dict]:
    return [dict(r) for r in conn.execute("SELECT at, kind, note FROM manual_events WHERE slug = ?"
                                          " ORDER BY at, id", (slug,))]


def letter_for(conn, slug: str, identity: letters.Identity) -> dict:
    """Courrier prêt à imprimer pour une entreprise qui n'accepte que la voie postale."""
    r = conn.execute("SELECT * FROM manual_tasks WHERE slug = ?", (slug,)).fetchone()
    if r is None:
        raise ValueError("Démarche inconnue.")
    previous = [dict(x) for x in conn.execute(
        "SELECT round, reference, sent_at, status, replied_at FROM requests WHERE slug = ? ORDER BY round", (slug,))]
    subject, body = letters.erasure(identity, r["language"], "COURRIER-" + date.today().strftime("%Y%m%d"), previous)
    sender = "\n".join(x for x in (identity.full_name, identity.address) if x)
    today = date.today()
    dated = f"Le {today.strftime('%d/%m/%Y')}" if r["language"] == "fr" else today.strftime("%d %B %Y")
    recipient = f"{r['name']}\n{r['address']}" if r["address"] else r["name"]
    header = f"{sender}\n\n{recipient}\n\n{dated}\n\n"
    return {"subject": subject, "text": header + ("Objet : " if r["language"] == "fr" else "Subject: ")
            + subject + "\n\n" + body}
