"""Serveur MCP léger (Model Context Protocol, JSON-RPC 2.0 sur stdin/stdout), zéro dépendance.

Lancement :
    python -m ghost_in_town mcp

Permet à un assistant IA compatible MCP de consulter l'état des demandes RGPD,
lire les réponses, préparer un dossier CNIL, apprendre une règle locale, ou
pré-remplir les formulaires manuels pendant que l'utilisateur valide le CAPTCHA.
"""

from __future__ import annotations

import json
import sys
from collections import Counter
from contextlib import closing
from datetime import date

from . import __version__, app, classify, complaint, db, manual, reports

PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")

INSTRUCTIONS = (
    "Tu assistes l'utilisateur avec Ghost-in-town (suppression locale de données personnelles, RGPD). "
    "Commence par git_status. Demande toujours confirmation explicite à l'utilisateur avant d'envoyer des emails "
    "(git_run avec mode='send'). Ne contourne jamais un CAPTCHA, ne clique jamais sur un lien suspect reçu d'un "
    "broker, et n'envoie jamais de pièce d'identité : si un formulaire exige une pièce d'identité, appelle "
    "git_form_demands_id."
)

TOOLS = [
    (
        "git_status",
        "Résumé global de Ghost-in-town : configuration, demandes par statut, réponses à traiter, rebonds, "
        "dossiers CNIL prêts et démarches manuelles.",
        {},
        [],
    ),
    (
        "git_list_actions",
        "Liste détaillée des éléments qui demandent une action de l'utilisateur : réponses reçues à traiter, "
        "rebonds (adresses invalides), dossiers CNIL (sans réponse ou mur ID) et formulaires manuels.",
        {},
        [],
    ),
    (
        "git_list_manual",
        "Liste les démarches à faire soi-même (formulaires web et courriers postaux) avec leurs liens et les "
        "coordonnées minimisées de l'utilisateur à copier. Ne jamais contourner de CAPTCHA ni envoyer de pièce d'identité.",
        {"only_todo": "Mettre 'yes' pour n'afficher que les démarches à faire ou bloquées (id_wall)"},
        [],
    ),
    (
        "git_show_thread",
        "Affiche l'historique complet des échanges, l'analyse et les modèles de réponse pour une entreprise.",
        {"slug_or_ref": "Slug du broker (ex. 'criteo') ou référence (ex. 'GIT-1A2B3C')"},
        ["slug_or_ref"],
    ),
    (
        "git_prepare_cnil",
        "Génère le dossier complet de plainte CNIL (exposé chronologique + annexe des échanges) pour une entreprise.",
        {"slug": "Slug de l'entreprise concernée"},
        ["slug"],
    ),
    (
        "git_search",
        "Recherche une entreprise dans les fils de suivi, le catalogue de brokers et les démarches manuelles.",
        {"query": "Terme recherché (nom, email, catégorie ou slug)"},
        ["query"],
    ),
    (
        "git_run",
        "Exécute un cycle Ghost-in-town. Par défaut mode='check_only' (relève uniquement les réponses sans rien envoyer). "
        "Utiliser mode='dry_run' pour simuler dans outbox/. Demander confirmation à l'utilisateur avant mode='send'.",
        {"mode": "check_only (défaut) | dry_run | send"},
        [],
    ),
    (
        "git_teach",
        "Apprend au moteur hors-ligne à reconnaître une tournure de réponse (2 à 12 mots sans chiffre, @ ni /). "
        "Catégories valides : " + ", ".join(k for k in classify.LABELS if k != "other") + ".",
        {"category": "Catégorie cible", "phrase": "Expression générique (2 à 12 mots, aucune donnée personnelle)"},
        ["category", "phrase"],
    ),
    (
        "git_form_demands_id",
        "À appeler lorsqu'un formulaire web exige une photo de pièce d'identité : bascule la demande par email "
        "(art. 12.6 RGPD) si un email est connu, ou marque la démarche en mur ID (id_wall) prête pour la CNIL.",
        {"slug": "Slug de la démarche manuelle"},
        ["slug"],
    ),
    (
        "git_apply_email",
        "Enregistre une nouvelle adresse email pour un broker après un rebond ou une redirection (moved) et le réactive.",
        {"slug": "Slug du broker", "email": "Nouvelle adresse email RGPD vérifiée"},
        ["slug", "email"],
    ),
    (
        "git_mark_status",
        "Change le statut d'une demande email (par référence) ou marque une démarche manuelle comme faite (par slug).",
        {
            "reference": "Référence de la demande email (ex. GIT-1A2B3C) — optionnel si manual_slug est fourni",
            "status": "done | replied | no_response | bounced",
            "manual_slug": "Slug d'une démarche manuelle à marquer faite — optionnel",
            "note": "Note facultative",
        },
        [],
    ),
]


def _resolve_slug(conn, slug_or_ref: str) -> str:
    val = (slug_or_ref or "").strip()
    if not val:
        raise ValueError("Paramètre slug_or_ref manquant.")
    row = conn.execute("SELECT slug FROM requests WHERE reference = ?", (val,)).fetchone()
    return row["slug"] if row else val


def call_tool(name: str, args: dict) -> dict:
    cfg = app.load_config()
    renew = int(cfg["schedule"]["renew_after_days"])

    if name == "git_run":
        mode = (args.get("mode") or "check_only").strip().lower()
        if mode not in ("check_only", "dry_run", "send"):
            raise ValueError("mode doit valoir check_only, dry_run ou send.")
        report, text = app.run_cycle(dry_run=(mode == "dry_run"), check_only=(mode == "check_only"))
        return {
            "mode": mode,
            "sent": report.sent,
            "reminded": report.reminded,
            "replied": [{"broker": n, "from": s, "subject": subj} for n, s, subj in report.replied],
            "auto_closed": [{"broker": n, "reason": why} for n, why in report.auto_closed],
            "bounced": report.bounced,
            "escalated": report.escalated,
            "errors": report.errors,
            "summary": text,
        }

    with closing(db.connect(app.db_path())) as conn:
        app.upgrade_data(conn)

        if name == "git_status":
            latest = db.latest_by_slug(conn)
            counts = Counter(r["status"] for r in latest.values())
            tasks = manual.table(conn, renew)
            brokers = app.enabled_brokers(conn, cfg)
            due = app.engine.due_brokers(conn, brokers, app.schedule_from(cfg), date.today())
            return {
                "version": __version__,
                "configured": app.is_configured(cfg),
                "enabled_brokers": len(brokers),
                "due_next_run": len(due),
                "contacted": len(latest),
                "by_status": {reports.STATUS_FR.get(k, k): v for k, v in counts.most_common()},
                "manual_todo": sum(1 for t in tasks if t["status"] == "todo"),
                "manual_id_wall": sum(1 for t in tasks if t["status"] == "id_wall"),
                "manual_done": sum(1 for t in tasks if t["status"] == "done"),
                "learned_rules": len(db.learned_rules(conn)),
                "last_run": db.get_meta(conn, "last_run"),
                "note": "Une demande 'Terminée' signifie que l'entreprise a déclaré la suppression (ou aucune donnée).",
            }

        if name == "git_list_actions":
            replies = [dict(r) for r in conn.execute(
                "SELECT r.slug, r.broker_name, r.reference, r.replied_at, r.note, "
                "(SELECT m.category FROM messages m WHERE m.request_id = r.id AND m.kind = 'reply' "
                " AND COALESCE(m.category, '') != 'ack' ORDER BY m.at DESC, m.id DESC LIMIT 1) AS category, "
                "(SELECT m.summary FROM messages m WHERE m.request_id = r.id AND m.kind = 'reply' "
                " AND COALESCE(m.category, '') != 'ack' ORDER BY m.at DESC, m.id DESC LIMIT 1) AS summary, "
                "(SELECT m.action_url FROM messages m WHERE m.request_id = r.id AND m.kind = 'reply' "
                " AND COALESCE(m.category, '') != 'ack' ORDER BY m.at DESC, m.id DESC LIMIT 1) AS action_url "
                "FROM requests r WHERE r.status = 'replied' "
                "AND r.round = (SELECT MAX(round) FROM requests WHERE slug = r.slug) ORDER BY r.replied_at DESC"
            )]
            bounced = [dict(r) for r in conn.execute(
                "SELECT slug, broker_name, email, reference FROM requests r WHERE status = 'bounced' "
                "AND round = (SELECT MAX(round) FROM requests WHERE slug = r.slug)"
            )]
            cnil = [dict(r) for r in conn.execute(
                "SELECT slug, broker_name, reference, closed_at FROM requests r WHERE status = 'no_response' "
                "AND round = (SELECT MAX(round) FROM requests WHERE slug = r.slug)"
            )]
            tasks = manual.table(conn, renew)
            return {
                "replies_to_handle": replies,
                "bounced": bounced,
                "cnil_ready_email": cnil,
                "cnil_ready_id_wall": [t for t in tasks if t["status"] == "id_wall"],
                "manual_todo": [t for t in tasks if t["status"] == "todo"],
            }

        if name == "git_list_manual":
            only_todo = str(args.get("only_todo") or "").strip().lower() in ("yes", "true", "1", "oui")
            tasks = manual.table(conn, renew)
            if only_todo:
                tasks = [t for t in tasks if t["status"] in ("todo", "id_wall")]
            ident = app.identity_from(cfg).minimized()
            return {
                "tasks": tasks,
                "minimized_identity": {"full_name": ident.full_name, "email": ident.email,
                                       "other_emails": list(ident.other_emails)},
            }

        if name == "git_show_thread":
            slug = _resolve_slug(conn, args.get("slug_or_ref", ""))
            rounds = [dict(r) for r in conn.execute(
                "SELECT id, reference, round, status, sent_at, reminder_at, replied_at, closed_at, note, "
                "broker_name, email, language FROM requests WHERE slug = ? ORDER BY round", (slug,)
            )]
            msgs = [dict(m) for m in conn.execute(
                "SELECT id, direction, kind, at, sender, recipient, subject, category, summary, "
                "action_hint, action_url, analyzed_by, substr(body, 1, 2000) AS body_excerpt "
                "FROM messages WHERE slug = ? ORDER BY at, id", (slug,)
            )]
            task = next((t for t in manual.table(conn, renew) if t["slug"] == slug), None)
            if not rounds and not task:
                raise ValueError(f"Aucun fil trouvé pour '{slug}'.")
            return {"slug": slug, "rounds": rounds, "messages": msgs, "manual": task}

        if name == "git_prepare_cnil":
            slug = (args.get("slug") or "").strip()
            if not slug:
                raise ValueError("Paramètre slug manquant.")
            web = next((b.web for b in app.all_brokers(conn, cfg) if b.slug == slug), "")
            return complaint.build(conn, slug, app.identity_from(cfg), web)

        if name == "git_search":
            q = (args.get("query") or "").strip().lower()
            if not q:
                raise ValueError("Paramètre query manquant.")
            latest = db.latest_by_slug(conn)
            threads = [
                {"slug": s, "name": r["broker_name"], "email": r["email"], "reference": r["reference"],
                 "status": r["status"]}
                for s, r in latest.items()
                if q in f"{r['broker_name']} {r['email']} {r['reference']} {s}".lower()
            ][:20]
            brokers = [
                {"slug": b["slug"], "name": b["name"], "email": b["email"], "enabled": b["enabled"],
                 "source": b["source"], "account_risk": b["account_risk"], "mode": b["mode"]}
                for b in app.brokers_table(conn, cfg)
                if q in f"{b['name']} {b['email']} {b['categories']} {b['slug']}".lower()
            ][:25]
            tasks = [
                {"slug": t["slug"], "name": t["name"], "medium": t["medium"], "status": t["status"], "url": t["url"]}
                for t in manual.table(conn, renew)
                if q in f"{t['name']} {t['slug']} {t['url']}".lower()
            ][:15]
            return {"threads": threads, "brokers": brokers, "manual": tasks}

        if name == "git_teach":
            return app.teach_rule(conn, args.get("category", ""), args.get("phrase", ""))

        if name == "git_form_demands_id":
            slug = (args.get("slug") or "").strip()
            return app.report_form_id_wall(conn, cfg, slug)

        if name == "git_apply_email":
            slug = (args.get("slug") or "").strip()
            email = (args.get("email") or "").strip()
            app.apply_moved_email(conn, cfg, slug, email)
            return {"ok": True, "slug": slug, "email": email,
                    "note": "Adresse enregistrée : la demande repartira au prochain cycle."}

        if name == "git_mark_status":
            manual_slug = (args.get("manual_slug") or "").strip()
            if manual_slug:
                manual.mark_done(conn, manual_slug, args.get("note") or "")
                return {"ok": True, "manual_slug": manual_slug, "status": "done"}
            ref = (args.get("reference") or "").strip()
            st = (args.get("status") or "").strip()
            if st not in ("done", "replied", "no_response", "bounced"):
                raise ValueError("Statut invalide (done | replied | no_response | bounced).")
            row = conn.execute("SELECT id FROM requests WHERE reference = ?", (ref,)).fetchone()
            if not row:
                raise ValueError(f"Référence inconnue : {ref}")
            closed = date.today().isoformat() if st in ("done", "no_response") else None
            db.update(conn, row["id"], status=st, note=args.get("note") or None, closed_at=closed)
            return {"ok": True, "reference": ref, "status": st}

    raise ValueError(f"Outil MCP inconnu : {name}")


def handle_message(message: dict) -> dict | None:
    """Traite un message JSON-RPC 2.0 MCP. Renvoie None pour les notifications (sans id)."""
    method = message.get("method")
    ident = message.get("id")
    if ident is None:
        return None
    if method == "initialize":
        asked = (message.get("params") or {}).get("protocolVersion")
        result = {
            "protocolVersion": asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[-1],
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "ghost-in-town", "version": __version__},
            "instructions": INSTRUCTIONS,
        }
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {
            "tools": [
                {
                    "name": t_name,
                    "description": t_desc,
                    "inputSchema": {
                        "type": "object",
                        "properties": {k: {"type": "string", "description": v} for k, v in t_fields.items()},
                        "required": t_req,
                    },
                }
                for t_name, t_desc, t_fields, t_req in TOOLS
            ]
        }
    elif method == "tools/call":
        params = message.get("params") or {}
        try:
            out = call_tool(params.get("name", ""), params.get("arguments") or {})
            result = {
                "content": [{"type": "text", "text": json.dumps(out, indent=2, ensure_ascii=False)}],
                "isError": False,
            }
        except Exception as exc:
            result = {
                "content": [{"type": "text", "text": str(exc)}],
                "isError": True,
            }
    else:
        return {"jsonrpc": "2.0", "id": ident,
                "error": {"code": -32601, "message": f"Méthode inconnue : {method}"}}
    return {"jsonrpc": "2.0", "id": ident, "result": result}


def serve() -> int:
    for line in sys.stdin:
        raw = line.strip()
        if not raw:
            continue
        try:
            answer = handle_message(json.loads(raw))
        except json.JSONDecodeError:
            answer = {"jsonrpc": "2.0", "id": None,
                      "error": {"code": -32700, "message": "JSON invalide."}}
        if answer is not None:
            print(json.dumps(answer, ensure_ascii=False), flush=True)
    return 0
