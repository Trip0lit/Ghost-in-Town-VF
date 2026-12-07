"""Tests complets pour les améliorations :
1. Enrichissement FR/UE + registre CPPA + déduplication
2. Redirection d'adresse (moved) avec vérification de domaine
3. Mur de pièce d'identité (id_wall) + mise en demeure finale J+7
4. Mode 'Garder mon compte' (keep_account) + plateformes (export_url/delete_url)
5. Hygiène SMTP (Date, local_hostname='localhost', SMTPRecipientsRefused -> rebond instantané)
7. Workflows GitHub Actions présents
8. Apprentissage local (teach / share / learned_rules)
9. Serveur MCP (JSON-RPC 2.0)
11. Nuance sémantique ('Suppression déclarée')
"""

import json
import os
import smtplib
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

from ghost_in_town import (
    app,
    brokers as brokers_mod,
    classify,
    complaint,
    db,
    engine,
    letters,
    mailer,
    manual,
    mcp_server,
    reports,
)
from ghost_in_town.brokers import Broker
from ghost_in_town.mailer import Incoming

ME = letters.Identity("Alice Martin", "alice@exemple.fr", "10 rue de la Paix, 75002 Paris", "0600000000")
D0 = date(2026, 3, 1)


class FakeMailer:
    def __init__(self, refuse_emails=()):
        self.sent = []
        self.refuse = {e.lower() for e in refuse_emails}
        self.incoming = []
        self._seq = 0

    def send(self, to, subject, body, in_reply_to=None):
        if to.lower() in self.refuse:
            raise smtplib.SMTPRecipientsRefused({to: (550, b"5.1.1 User unknown")})
        self._seq += 1
        mid = f"<out-{self._seq}@exemple.fr>"
        self.sent.append({"to": to, "subject": subject, "body": body, "in_reply_to": in_reply_to, "mid": mid})
        return mid

    def fetch_since(self, since, is_candidate=None):
        return list(self.incoming)

    def file_messages(self, items, label):
        return len(items)


class CatalogExpansionTest(unittest.TestCase):
    def test_new_french_curated_brokers_and_manual_laposte(self):
        bs = {b.slug: b for b in brokers_mod.load_brokers()}
        for slug in ("avanci", "idaia-easyfichiers", "itl-fr", "zecible-notebleue"):
            self.assertIn(slug, bs)
            self.assertEqual(bs[slug].source, "curated")
            self.assertEqual(bs[slug].language, "fr")
        ms = {m.slug for m in brokers_mod.load_manual()}
        self.assertIn("laposte-donnees", ms)

    def test_optional_eu_cppa_and_platform_packs_load_and_deduplicate(self):
        base = brokers_mod.load_brokers()
        with_all = brokers_mod.load_brokers(include_eu=True, include_cppa=True, include_platforms=True)
        self.assertGreater(len(with_all), len(base) + 500)
        sources = {b.source for b in with_all}
        self.assertTrue({"curated", "datenanfragen", "eu", "cppa", "platform"}.issubset(sources))
        # Aucun doublon d'email sur les packs ajoutés
        cppa_brokers = [b for b in with_all if b.source == "cppa"]
        self.assertGreater(len(cppa_brokers), 400)
        # Les plateformes sont marquées account_risk
        plat_brokers = [b for b in with_all if b.source == "platform"]
        self.assertTrue(plat_brokers)
        self.assertTrue(all(b.account_risk for b in plat_brokers))

    def test_parse_cppa_csv_deduplicates_by_name_key_and_email(self):
        csv_text = (
            "Broker ID,Data Broker Name,Primary Contact Email,Data Broker Primary Website,"
            "How Consumers Can Exercise Their Rights\n"
            "101,Acme Data LLC,privacy@acme.example,www.acme.example,https://acme.example/privacy\n"
            "102,ACME DATA INC.,other@acme2.example,acme2.example,\n"
            "103,NewCo Corp,dpo@newco.example,newco.example,https://newco.example/dsar\n"
            "bad,Ignored Row,bad@ignored.example,,\n"
        )
        existing = [Broker("acme", "Acme Data, Inc.", "old@acme.example")]
        parsed = brokers_mod.parse_cppa_csv(csv_text, existing=existing)
        self.assertEqual([b.slug for b in parsed], ["cppa-103"])
        self.assertEqual(parsed[0].email, "dpo@newco.example")
        self.assertEqual(parsed[0].web, "https://newco.example/dsar")

    def test_priority_places_fr_curated_before_eu_and_cppa(self):
        b_cppa = Broker("cppa-1", "US Broker", "p@us.example", categories="addresses", language="en", source="cppa")
        b_eu = Broker("eu-1", "DE Broker", "p@de.example", categories="addresses", language="en", source="eu")
        b_cur = Broker("avanci", "AVANCI", "dpo@avanci.fr", categories="addresses", language="fr", source="curated")
        ordered = sorted([b_cppa, b_eu, b_cur], key=engine._priority)
        self.assertEqual([b.slug for b in ordered], ["avanci", "eu-1", "cppa-1"])


class MovedAndTeachTest(unittest.TestCase):
    def test_moved_reply_accepts_same_domain_and_rejects_external_domain(self):
        fr_reply = "Bonjour, cette boîte n'est plus suivie. Merci d'adresser votre demande à dpo@sous.entreprise.fr."
        res = classify.analyze_rules(fr_reply, "Réponse", current_email="contact@entreprise.fr")
        self.assertEqual(res["category"], "moved")
        self.assertEqual(res["action_url"], "mailto:dpo@sous.entreprise.fr")

        en_reply = "This mailbox is no longer monitored. Please forward your request to privacy@broker.com."
        res_en = classify.analyze_rules(en_reply, "Auto", current_email="info@broker.com")
        self.assertEqual(res_en["category"], "moved")
        self.assertEqual(res_en["action_url"], "mailto:privacy@broker.com")

        # Domaine externe différent : refusé pour éviter le phishing/spoofing
        spoof = "This mailbox is not monitored. Please send your request to attacker@evil.org."
        res_spoof = classify.analyze_rules(spoof, "Auto", current_email="info@broker.com")
        self.assertNotEqual(res_spoof["category"], "moved")

    def test_apply_moved_email_schedules_next_round(self):
        conn = db.connect(":memory:")
        self.addCleanup(conn.close)
        cfg = app.load_config()
        mail = FakeMailer()
        b = Broker("test-mv", "Test Co", "old@testco.fr", language="fr", source="custom")
        app.add_custom_broker(conn, b.name, b.email, "https://testco.fr", "fr", slug=b.slug)
        engine.run(conn, mail, ME, [b], engine.Schedule(), today=D0, check_replies=False)
        app.apply_moved_email(conn, cfg, b.slug, "dpo@testco.fr")
        updated = [x for x in app.all_brokers(conn, cfg) if x.slug == b.slug]
        self.assertEqual(updated[0].email, "dpo@testco.fr")
        due = engine.due_brokers(conn, updated, engine.Schedule(), D0)
        self.assertEqual(len(due), 1)
        self.assertEqual(due[0][1], 2)

    def test_teach_validation_and_priority_in_analyze_rules(self):
        with self.assertRaises(ValueError):
            classify.validate_learned_rule("deleted", "un")  # < 2 mots
        with self.assertRaises(ValueError):
            classify.validate_learned_rule("deleted", "contactez alice@exemple.fr")  # @ interdit
        with self.assertRaises(ValueError):
            classify.validate_learned_rule("deleted", "ticket numero 12345")  # chiffres interdits
        with self.assertRaises(ValueError):
            classify.validate_learned_rule("other", "deux mots propres")  # catégorie other interdite

        conn = db.connect(":memory:")
        self.addCleanup(conn.close)
        res = app.teach_rule(conn, "deleted", "votre fiche a ete purgee")
        self.assertEqual(res["shareable"], ["deleted: votre fiche a ete purgee"])
        rules = db.learned_rules(conn)
        out = classify.analyze_rules("Bonjour, votre fiche a ete purgee hier.", learned=rules)
        self.assertEqual(out["category"], "deleted")
        self.assertEqual(out["analyzed_by"], "learned")


class IdWallFinalNoticeAndKeepAccountTest(unittest.TestCase):
    def test_final_notice_template_has_7_day_deadline(self):
        tpls = letters.reply_templates(ME, "fr", "GIT-ABC123", today=date(2026, 5, 1))
        final = next(t for t in tpls if t["id"] == "final_notice")
        self.assertIn("08/05/2026", final["body"])
        self.assertIn("CNIL", final["body"])

        tpls_en = letters.reply_templates(ME, "en", "GIT-ABC123", today=date(2026, 5, 1))
        final_en = next(t for t in tpls_en if t["id"] == "final_notice")
        self.assertIn("2026-05-08", final_en["body"])

    def test_id_wall_without_email_creates_cnil_complaint(self):
        conn = db.connect(":memory:")
        self.addCleanup(conn.close)
        cfg = app.load_config()
        cfg["identity"].update(full_name="Alice Martin", email="alice@exemple.fr")
        slug = manual.add_custom(conn, "FormOnly Corp", "https://formonly.example/dsar", "webform")
        res = app.report_form_id_wall(conn, cfg, slug, today=D0)
        self.assertEqual(res["mode"], "id_wall")
        self.assertTrue(res["complaint_ready"])
        tasks = {t["slug"]: t for t in manual.table(conn, 90, today=D0)}
        self.assertEqual(tasks[slug]["status"], "id_wall")
        comp = complaint.build(conn, slug, ME)
        self.assertIn("capture d'écran", comp["text"])
        self.assertIn("12, paragraphe 6", comp["text"])

    def test_id_wall_with_known_email_switches_to_email(self):
        conn = db.connect(":memory:")
        self.addCleanup(conn.close)
        cfg = app.load_config()
        cfg["identity"].update(full_name="Alice Martin", email="alice@exemple.fr")
        slug = app.add_custom_broker(conn, "Both Corp", "dpo@both.example", "https://both.example", "fr")
        manual.add_from_reply(conn, slug, "Both Corp", "https://both.example/form", D0, "Utilisez notre formulaire")
        res = app.report_form_id_wall(conn, cfg, slug, today=D0)
        self.assertEqual(res["mode"], "email")
        self.assertEqual(res["email"], "dpo@both.example")
        self.assertIn("12, paragraphe 6", res["body"])

    def test_keep_account_mode_sends_limited_letter(self):
        conn = db.connect(":memory:")
        self.addCleanup(conn.close)
        mail = FakeMailer()
        b = Broker("epicgames", "Epic Games", "privacy@epicgames.com", categories="entertainment,ads", language="en")
        db.set_enabled(conn, [b.slug], True)
        db.set_request_mode(conn, b.slug, "keep_account")
        engine.run(conn, mail, ME, [b], engine.Schedule(), today=D0, check_replies=False)
        self.assertEqual(len(mail.sent), 1)
        self.assertIn("NOT asking you to close it", mail.sent[0]["body"])
        self.assertIn("off-account data", mail.sent[0]["subject"])


class SmtpHygieneAndSemanticWordingTest(unittest.TestCase):
    def test_build_message_has_explicit_date_and_localhost_ehlo(self):
        settings = mailer.MailSettings("alice@exemple.fr", "Alice", "smtp.exemple.fr", 465,
                                       "imap.exemple.fr", 993, "alice@exemple.fr", "pw")
        msg = mailer.build_message(settings, "dpo@broker.fr", "Test", "Corps")
        self.assertTrue(msg["Date"])
        self.assertIn("@exemple.fr>", msg["Message-ID"])

        m = mailer.SmtpImapMailer(settings)
        with mock.patch("ghost_in_town.mailer.smtplib.SMTP_SSL") as mock_ssl:
            m._open_smtp(timeout=10)
            self.assertEqual(mock_ssl.call_args.kwargs.get("local_hostname"), "localhost")

    def test_smtp_recipients_refused_becomes_instant_bounce(self):
        conn = db.connect(":memory:")
        self.addCleanup(conn.close)
        mail = FakeMailer(refuse_emails=["dead@broker.fr"])
        b1 = Broker("dead-co", "Dead Co", "dead@broker.fr", language="fr")
        b2 = Broker("ok-co", "Ok Co", "dpo@ok.fr", language="fr")
        rep = engine.run(conn, mail, ME, [b1, b2], engine.Schedule(), today=D0, check_replies=False)
        self.assertEqual(rep.bounced, ["Dead Co"])
        self.assertEqual(rep.bounced_slugs, ["dead-co"])
        self.assertEqual(rep.sent, ["Ok Co"])
        latest = db.latest_by_slug(conn)
        self.assertEqual(latest["dead-co"]["status"], "bounced")
        self.assertEqual(latest["ok-co"]["status"], "sent")

    def test_semantic_wording_suppression_declaree(self):
        self.assertEqual(classify.LABELS["deleted"], "Suppression déclarée")
        conn = db.connect(":memory:")
        self.addCleanup(conn.close)
        rep = reports.as_text(reports.monthly(conn, "2026-03"))
        self.assertIn("suppression déclarée", rep.lower())
        self.assertIn("pas à une preuve technique", rep)


class McpServerAndWorkflowsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env = mock.patch.dict(os.environ, {"GHOST_HOME": self.tmp.name, "GHOST_MAIL_PASSWORD": ""})
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_mcp_initialize_list_and_tools(self):
        init = mcp_server.handle_message({
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-03-26"},
        })
        self.assertEqual(init["result"]["serverInfo"]["name"], "ghost-in-town")
        self.assertEqual(init["result"]["protocolVersion"], "2025-03-26")

        listed = mcp_server.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        names = {t["name"] for t in listed["result"]["tools"]}
        self.assertTrue({"git_status", "git_list_actions", "git_prepare_cnil", "git_teach", "git_form_demands_id"}.issubset(names))

        st = mcp_server.handle_message({
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": "git_status", "arguments": {}},
        })
        self.assertFalse(st["result"]["isError"])
        payload = json.loads(st["result"]["content"][0]["text"])
        self.assertIn("enabled_brokers", payload)

        taught = mcp_server.handle_message({
            "jsonrpc": "2.0", "id": 4, "method": "tools/call",
            "params": {"name": "git_teach", "arguments": {"category": "deleted", "phrase": "donnees totalement effacees"}},
        })
        self.assertFalse(taught["result"]["isError"])

        bad = mcp_server.handle_message({
            "jsonrpc": "2.0", "id": 5, "method": "tools/call",
            "params": {"name": "git_unknown", "arguments": {}},
        })
        self.assertTrue(bad["result"]["isError"])

    def test_github_workflows_exist(self):
        root = Path(__file__).resolve().parent.parent
        self.assertTrue((root / ".github" / "workflows" / "tests.yml").is_file())
        self.assertTrue((root / ".github" / "workflows" / "check-addresses.yml").is_file())


if __name__ == "__main__":
    unittest.main()
