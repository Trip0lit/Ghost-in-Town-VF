"""Bilans mensuels, calculés à partir de l'historique des emails et des demandes."""

from __future__ import annotations

from collections import Counter
from datetime import date

from . import brokers as brokers_mod
from . import db, mailbox, manual

MONTHS_FR = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août",
             "septembre", "octobre", "novembre", "décembre"]

STATUS_FR = {
    "sent": "Envoyée, en attente",
    "reminded": "Relancée",
    "replied": "Réponse reçue (à traiter)",
    "no_response": "Sans réponse",
    "bounced": "Adresse invalide",
    "done": "Terminée",
}


def month_key(d: date) -> str:
    return f"{d.year:04d}-{d.month:02d}"


def previous_month(d: date) -> str:
    return month_key(date(d.year - 1, 12, 1) if d.month == 1 else date(d.year, d.month - 1, 1))


def month_label(key: str) -> str:
    y, m = key.split("-")
    return f"{MONTHS_FR[int(m) - 1]} {y}"


def months_with_activity(conn) -> list[str]:
    rows = conn.execute("SELECT DISTINCT substr(at, 1, 7) FROM messages "
                        "UNION SELECT DISTINCT substr(closed_at, 1, 7) FROM requests "
                        "WHERE closed_at IS NOT NULL ORDER BY 1 DESC").fetchall()
    return [r[0] for r in rows if r[0]]


def _mailbox_slugs(conn) -> set[str]:
    try:
        mailbox.ensure_schema(conn)
        return {r[0] for r in conn.execute("SELECT added_slug FROM mailbox_companies WHERE added_slug IS NOT NULL")}
    except Exception:
        return set()


def _in_scope(slug: str, scope: str, mb_slugs: set[str]) -> bool:
    if scope == "mailbox":
        return slug in mb_slugs
    if scope == "brokers":
        return slug not in mb_slugs
    return True


def _mailbox_overview(conn) -> dict:
    """Statistiques globales de la section Ma boîte mail (pour le Bilan boîte mail)."""
    comps = mailbox.companies(conn)
    by_sec: dict[str, dict] = {}
    for c in comps:
        sec = c.get("sector") or "Autre"
        g = by_sec.setdefault(sec, {"sector": sec, "total": 0, "kept": 0, "contacted": 0, "done": 0, "unsub": 0})
        g["total"] += 1
        if c["keep"]:
            g["kept"] += 1
        if c.get("added_slug") or c.get("ghost_status"):
            g["contacted"] += 1
        if c.get("ghost_status") == "done":
            g["done"] += 1
        if c.get("unsubscribed") and c["unsubscribed"].get("ok"):
            g["unsub"] += 1
    probable = [c for c in comps if not c["keep"] and c["proba"] != "faible"]
    return {
        "detected": len(comps),
        "kept": sum(1 for c in comps if c["keep"]),
        "validated": sum(1 for c in comps if c.get("added_slug")),
        "queued": sum(1 for c in comps if c.get("ghost_status") == "queued"),
        "unsub_available": sum(1 for c in comps if c.get("unsub") and not c["keep"]),
        "unsub_done": sum(1 for c in comps if c.get("unsubscribed") and c["unsubscribed"].get("ok")),
        "accounts_probable": len(probable),
        "accounts_done": sum(1 for c in probable if c.get("account_done")),
        "by_sector": sorted(by_sec.values(), key=lambda x: -x["total"]),
    }


def monthly(conn, key: str, renew_days: int = 90, today: date | None = None, scope: str = "all") -> dict:
    scope = scope if scope in ("all", "brokers", "mailbox") else "all"
    mb_slugs = _mailbox_slugs(conn)
    like = key + "%"
    msgs = [m for m in conn.execute(
        "SELECT m.kind, m.at, m.sender, m.subject, r.broker_name, r.reference, r.slug "
        "FROM messages m JOIN requests r ON r.id = m.request_id WHERE m.at LIKE ? ORDER BY m.at",
        (like,)).fetchall() if _in_scope(m["slug"], scope, mb_slugs)]
    kinds = Counter(m["kind"] for m in msgs)
    closed = [r for r in conn.execute(
        "SELECT slug, broker_name, reference, status, note FROM requests "
        "WHERE closed_at LIKE ? ORDER BY closed_at", (like,)).fetchall()
        if _in_scope(r["slug"], scope, mb_slugs)]
    latest_scoped = {s: r for s, r in db.latest_by_slug(conn).items() if _in_scope(s, scope, mb_slugs)}
    snapshot = Counter(r["status"] for r in latest_scoped.values())
    todo_replies = [r for r in conn.execute(
        "SELECT slug, broker_name, reference, reply_subject, replied_at FROM requests r WHERE status = 'replied' "
        "AND round = (SELECT MAX(round) FROM requests WHERE slug = r.slug) ORDER BY replied_at").fetchall()
        if _in_scope(r["slug"], scope, mb_slugs)]
    todo_cnil = [r for r in conn.execute(
        "SELECT slug, broker_name, reference, closed_at FROM requests r WHERE status = 'no_response' "
        "AND round = (SELECT MAX(round) FROM requests WHERE slug = r.slug) ORDER BY closed_at").fetchall()
        if _in_scope(r["slug"], scope, mb_slugs)]
    manual_part = ({"manual_done": [], "manual_new": [], "todo_manual": []} if scope == "mailbox"
                   else _manual_part(conn, key, renew_days, today))
    res = {
        "scope": scope,
        "month": key,
        "label": month_label(key),
        "requests_sent": kinds["request"],
        "reminders_sent": kinds["reminder"],
        "replies_received": kinds["reply"],                                   # emails
        "brokers_replied": len({m["slug"] for m in msgs if m["kind"] == "reply"}),  # entreprises
        "bounces": kinds["bounce"],
        "confirmed": [dict(r) for r in closed if r["status"] == "done"],
        "no_response": [dict(r) for r in closed if r["status"] == "no_response"],
        "replies": [dict(m) for m in msgs if m["kind"] == "reply"],
        "bounced": [dict(m) for m in msgs if m["kind"] == "bounce"],
        "snapshot": {STATUS_FR.get(k, k): v for k, v in snapshot.most_common()},
        "brokers_contacted": len(latest_scoped),
        "todo_replies": [dict(r) for r in todo_replies],
        "todo_cnil": [dict(r) for r in todo_cnil],
        "effectiveness": _effectiveness(conn, scope, mb_slugs),
        **manual_part,
    }
    if scope in ("mailbox", "all"):
        res["mailbox_stats"] = _mailbox_overview(conn)
    return res


def _effectiveness(conn, scope: str = "all", mb_slugs: set[str] | None = None) -> list[dict]:
    """Taux de réponse et de clôture par grande catégorie de brokers."""
    mb_slugs = mb_slugs if mb_slugs is not None else _mailbox_slugs(conn)
    latest = {s: r for s, r in db.latest_by_slug(conn).items() if _in_scope(s, scope, mb_slugs)}
    if not latest:
        return []
    catalog = {b.slug: b for b in brokers_mod.load_brokers()}
    groups: dict[str, dict] = {}
    for slug, req in latest.items():
        b = catalog.get(slug)
        if slug in mb_slugs:
            label = "Ma boîte mail"
        elif b is None or b.source == "custom":
            label = "Ajouts manuels"
        elif b.source == "curated":
            label = "Brokers FR / B2B vérifiés"
        elif any(c in b.categories for c in ("addresses", "credit agency", "collection agency")):
            label = "Fichiers d'adresses & crédit"
        else:
            label = "Régies publicitaires (ads)"
        g = groups.setdefault(label, {"label": label, "total": 0, "done": 0, "replied": 0,
                                      "bounced": 0, "no_response": 0, "waiting": 0})
        g["total"] += 1
        st = req["status"]
        if st == "done":
            g["done"] += 1
        elif st == "replied":
            g["replied"] += 1
        elif st == "bounced":
            g["bounced"] += 1
        elif st == "no_response":
            g["no_response"] += 1
        else:
            g["waiting"] += 1
    return sorted(groups.values(), key=lambda x: -x["total"])


def _manual_part(conn, key: str, renew_days: int, today: date | None) -> dict:
    """Démarches à faire soi-même : faites ce mois-ci, apparues ce mois-ci, et restant à faire."""
    rows = conn.execute(
        "SELECT e.slug, e.at, e.kind, e.note, t.name, t.medium, t.url FROM manual_events e "
        "JOIN manual_tasks t ON t.slug = e.slug WHERE e.at LIKE ? ORDER BY e.at", (key + "%",)).fetchall()
    keep = ("slug", "name", "medium", "url", "reason", "done_at", "next_due", "status")
    return {
        "manual_done": [dict(r) for r in rows if r["kind"] == "done"],
        # « added » d'une entreprise de la liste publique = simple ajout au catalogue, pas une nouveauté
        "manual_new": [dict(r) for r in rows if r["kind"] in ("added", "reopened")
                       and not r["note"].startswith("Liste publique")],
        "todo_manual": [{k: t.get(k) for k in keep} for t in manual.due(conn, renew_days, today)],
    }


def as_text(r: dict) -> str:
    scope_label = {"brokers": " (Data brokers)", "mailbox": " (Ma boîte mail)"}.get(r.get("scope"), "")
    lines = [f"Bilan Ghost-in-town{scope_label} – {r['label']}", "",
             f"Demandes d'effacement envoyées : {r['requests_sent']}",
             f"Relances envoyées : {r['reminders_sent']}",
             f"Entreprises ayant répondu : {r['brokers_replied']} ({r['replies_received']} email(s) reçu(s))",
             f"Demandes clôturées (suppression déclarée ou aucune donnée) : {len(r['confirmed'])}",
             f"Restées sans réponse : {len(r['no_response'])}",
             f"Adresses invalides : {r['bounces']}"]
    if r.get("scope") != "mailbox":
        lines.append(f"Démarches faites vous-même (formulaire/courrier) : {len(r['manual_done'])}")
    mb = r.get("mailbox_stats")
    if mb and r.get("scope") == "mailbox":
        lines += ["", f"Ma boîte mail : {mb['detected']} entreprises détectées · {mb['kept']} gardées · "
                  f"{mb['validated']} validées ({mb['queued']} en file d'attente)",
                  f"Newsletters désinscrites : {mb['unsub_done']} / {mb['unsub_available']}",
                  f"Comptes supprimés à la main : {mb['accounts_done']} / {mb['accounts_probable']}"]
    lines += ["", f"Situation actuelle des {r['brokers_contacted']} entreprises contactées :"]
    lines += [f"  - {k} : {v}" for k, v in r["snapshot"].items()]
    if r["todo_replies"]:
        lines += ["", "Réponses à lire (marquez-les « terminée » une fois traitées) :"]
        lines += [f"  - {t['broker_name']} ({t['reference']}) : « {t['reply_subject']} »"
                  for t in r["todo_replies"]]
    if r["todo_cnil"]:
        lines += ["", "Sans réponse malgré la relance – plainte possible : "
                      "https://www.cnil.fr/fr/adresser-une-plainte"]
        lines += [f"  - {t['broker_name']} ({t['reference']})" for t in r["todo_cnil"]]
    if r["manual_done"]:
        lines += ["", "Démarches faites vous-même ce mois-ci :"]
        lines += [f"  - {t['name']} ({'formulaire' if t['medium'] == 'webform' else 'courrier'}, le {t['at']})"
                  for t in r["manual_done"]]
    if r["todo_manual"]:
        lines += ["", "À faire vous-même (onglet Brokers → À faire soi-même) :"]
        lines += [f"  - {t['name']} : {'formulaire ' + t['url'] if t['medium'] == 'webform' else 'courrier postal'}"
                  for t in r["todo_manual"]]
    lines += ["", "Note : une suppression clôturée correspond à une déclaration de l'entreprise, pas à une preuve technique."]
    return "\n".join(lines)


def due_monthly_report(conn, today: date) -> str | None:
    """Mois précédent si son bilan n'a pas encore été envoyé et qu'il y a eu de l'activité."""
    key = previous_month(today)
    if db.get_meta(conn, "last_monthly_report") == key:
        return None
    first = conn.execute("SELECT MIN(at) FROM messages").fetchone()[0]
    if not first or first[:7] > key:
        return None
    return key
