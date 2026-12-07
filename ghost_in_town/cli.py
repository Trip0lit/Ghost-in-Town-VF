"""Ligne de commande : python -m ghost_in_town <commande>

La plupart des usages passent par l'interface : python -m ghost_in_town ui
"""

from __future__ import annotations

import argparse
import shutil
import sys
from collections import Counter
from contextlib import closing
from datetime import date, datetime
from pathlib import Path

from . import app, db, reports
from . import brokers as brokers_mod


def cmd_init(args) -> int:
    target = app.config_path()
    if target.exists():
        print("config.toml existe déjà, rien à faire.")
        return 0
    shutil.copy(Path(__file__).parent.parent / "config.example.toml", target)
    print("config.toml créé. Remplissez-le, ou utilisez l'interface : python -m ghost_in_town ui")
    return 0


def cmd_run(args) -> int:
    try:
        report, text = app.run_cycle(dry_run=args.dry_run)
    except app.AlreadyRunning as exc:
        text, code = str(exc), 0
    except RuntimeError as exc:
        text, code = str(exc), 1
    else:
        code = 1 if report.errors else 0
        if args.dry_run:
            text += f"\n\n(Simulation : rien n'a été envoyé, les emails sont dans {app.home() / 'outbox'})"
    if args.log:
        log_path = app.home() / "ghost.log"
        if log_path.exists() and log_path.stat().st_size > 1_000_000:
            log_path.replace(log_path.with_suffix(".log.1"))
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(f"===== {datetime.now():%Y-%m-%d %H:%M}\n{text}\n\n")
    else:
        print(text)
    return code


def cmd_ui(args) -> int:
    from . import web
    web.serve(port=args.port, open_browser=not args.no_browser)
    return 0


def cmd_install(args) -> int:
    try:
        for line in app.install_windows(args.time):
            print(line)
    except RuntimeError as exc:
        print(exc)
        return 1
    return 0


def cmd_status(args) -> int:
    with closing(db.connect(app.db_path())) as conn:
        latest = db.latest_by_slug(conn)
        counts = Counter(r["status"] for r in latest.values())
        print(f"{len(latest)} entreprise(s) contactée(s)")
        for st, n in counts.most_common():
            print(f"  {reports.STATUS_FR.get(st, st)} : {n}")
        if args.all:
            print()
            for r in sorted(latest.values(), key=lambda r: r["status"]):
                print(f"{r['reference']}  {r['sent_at']}  {reports.STATUS_FR.get(r['status'], r['status']):<22} "
                      f"{r['broker_name']} <{r['email']}>")
    return 0


def cmd_report(args) -> int:
    with closing(db.connect(app.db_path())) as conn:
        key = args.month or reports.month_key(date.today())
        renew = int(app.load_config()["schedule"]["renew_after_days"])
        print(reports.as_text(reports.monthly(conn, key, renew)))
    return 0


def cmd_show(args) -> int:
    with closing(db.connect(app.db_path())) as conn:
        r = conn.execute("SELECT * FROM requests WHERE reference = ?", (args.reference,)).fetchone()
        if not r:
            sys.exit("Référence inconnue.")
        print(f"{r['broker_name']} <{r['email']}> – {reports.STATUS_FR.get(r['status'], r['status'])}")
        for m in conn.execute("SELECT * FROM messages WHERE request_id = ? ORDER BY at, id", (r["id"],)):
            who = f"à {m['recipient']}" if m["direction"] == "out" else f"de {m['sender']}"
            print(f"\n--- {m['at']} · {m['kind']} · {who}\n{m['subject']}\n\n{m['body'].strip()}")
    return 0


def cmd_mark(args) -> int:
    with closing(db.connect(app.db_path())) as conn:
        r = conn.execute("SELECT id FROM requests WHERE reference = ?", (args.reference,)).fetchone()
        if not r:
            sys.exit("Référence inconnue.")
        closed = date.today().isoformat() if args.status in ("done", "no_response") else None
        db.update(conn, r["id"], status=args.status, note=args.note, closed_at=closed)
        print(f"{args.reference} → {reports.STATUS_FR[args.status]}")
    return 0


def cmd_brokers(args) -> int:
    if args.update:
        print("Téléchargement de la base datarequests.org…")
        records = brokers_mod.download_records()
        found = brokers_mod.filter_records(records)
        brokers_mod.save_snapshot(found)
        manual = brokers_mod.filter_manual_records(records, email_brokers=found)
        brokers_mod.save_manual_snapshot(manual)
        print(f"{len(found)} entreprises (email) enregistrées dans {brokers_mod.SNAPSHOT}")
        print(f"{len(manual)} entreprises à contacter soi-même enregistrées dans {brokers_mod.MANUAL_SNAPSHOT}")
        return 0
    if getattr(args, "update_cppa", False):
        print("Téléchargement du registre public CPPA (Californie)…")
        text, _meta = brokers_mod.download_cppa()
        if text is None:
            print("Le registre CPPA n'a pas changé.")
            return 0
        base = brokers_mod.load_brokers(include_eu=True)
        cppa = brokers_mod.parse_cppa_csv(text, existing=base)
        if len(cppa) < 100:
            sys.exit(f"Le registre CPPA a renvoyé trop peu d'entrées ({len(cppa)}), mise à jour annulée.")
        brokers_mod.save_cppa_snapshot(cppa)
        print(f"{len(cppa)} entreprises du registre CPPA enregistrées dans {brokers_mod.CPPA_SNAPSHOT}")
        return 0
    with closing(db.connect(app.db_path())) as conn:
        for b in app.brokers_table(conn, app.load_config()):
            risk = "  [peut supprimer un compte]" if b["account_risk"] else ""
            print(f"{'✓' if b['enabled'] else '✗'} {b['slug']:40} {b['email']:45} {b['name']}{risk}")
    return 0


def cmd_teach(args) -> int:
    with closing(db.connect(app.db_path())) as conn:
        try:
            res = app.teach_rule(conn, args.category, args.phrase)
        except ValueError as exc:
            print(exc)
            return 1
        print(f"Règle apprise : {res['category']} ← « {res['phrase']} » ({len(res['rules'])} règle(s) au total).")
    return 0


def cmd_share(_args) -> int:
    with closing(db.connect(app.db_path())) as conn:
        lines = db.shareable_learned_rules(conn)
        print("\n".join(lines) if lines else "Aucune règle locale apprise pour l'instant.")
    return 0


def cmd_noid(args) -> int:
    with closing(db.connect(app.db_path())) as conn:
        try:
            res = app.report_form_id_wall(conn, app.load_config(), args.slug)
        except ValueError as exc:
            print(exc)
            return 1
        print(res["message"])
    return 0


def cmd_mcp(_args) -> int:
    from . import mcp_server
    return mcp_server.serve()


def main(argv=None) -> int:
    # Console Windows redirigée (cp1252) : ne pas planter sur ✓, → ou les emojis
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    p = argparse.ArgumentParser(prog="ghost_in_town",
                                description="Suppression automatique de vos données chez les data brokers (RGPD).")
    sub = p.add_subparsers(dest="cmd", required=True)
    u = sub.add_parser("ui", help="ouvre l'interface dans le navigateur")
    u.add_argument("--port", type=int, default=8765)
    u.add_argument("--no-browser", action="store_true")
    u.set_defaults(func=cmd_ui)
    sub.add_parser("init", help="crée config.toml").set_defaults(func=cmd_init)
    r = sub.add_parser("run", help="un passage : lit les réponses, relance, envoie ce qui est dû")
    r.add_argument("--dry-run", action="store_true", help="simulation : écrit les emails dans outbox/")
    r.add_argument("--log", action="store_true", help="écrit le résultat dans ghost.log au lieu de l'afficher")
    r.set_defaults(func=cmd_run)
    i = sub.add_parser("installer", help="Windows : raccourci bureau + lancement automatique")
    i.add_argument("--time", default="13:17", help="heure du passage quotidien de secours (HH:MM)")
    i.set_defaults(func=cmd_install)
    s = sub.add_parser("status", help="résumé des demandes")
    s.add_argument("--all", action="store_true", help="détail par entreprise")
    s.set_defaults(func=cmd_status)
    rp = sub.add_parser("bilan", help="bilan mensuel (mois en cours par défaut)")
    rp.add_argument("month", nargs="?", help="AAAA-MM")
    rp.set_defaults(func=cmd_report)
    sh = sub.add_parser("show", help="affiche tous les échanges d'une demande")
    sh.add_argument("reference")
    sh.set_defaults(func=cmd_show)
    m = sub.add_parser("mark", help="change le statut d'une demande")
    m.add_argument("reference")
    m.add_argument("status", choices=["done", "replied", "no_response", "bounced"])
    m.add_argument("--note", default=None)
    m.set_defaults(func=cmd_mark)
    b = sub.add_parser("brokers", help="liste les entreprises (--update / --update-cppa)")
    b.add_argument("--update", action="store_true", help="met à jour depuis datarequests.org")
    b.add_argument("--update-cppa", action="store_true", help="met à jour le registre public CPPA (Californie)")
    b.set_defaults(func=cmd_brokers)
    t = sub.add_parser("teach", help="apprend une tournure de réponse au moteur local (sans PII)")
    t.add_argument("category", help="catégorie (deleted, no_data, moved, confirm_link, more_info, id, refused, form, ack)")
    t.add_argument("phrase", help="2 à 12 mots tirés de la réponse")
    t.set_defaults(func=cmd_teach)
    sub.add_parser("share", help="affiche vos règles locales apprises (sans PII) pour partage").set_defaults(func=cmd_share)
    n = sub.add_parser("noid", help="signale qu'un formulaire manuel exige une pièce d'identité")
    n.add_argument("slug", help="slug de la démarche manuelle")
    n.set_defaults(func=cmd_noid)
    sub.add_parser("mcp", help="lance le serveur MCP (JSON-RPC sur stdin/stdout) pour un assistant IA").set_defaults(func=cmd_mcp)
    args = p.parse_args(argv)
    return args.func(args)
