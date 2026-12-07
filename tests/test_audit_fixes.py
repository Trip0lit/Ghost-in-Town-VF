import io
import json
import os
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from datetime import timedelta
from email.message import EmailMessage
from unittest import mock

from ghost_in_town import app, brokers as brokers_mod, classify, cli, contacts, db, engine, letters, mailbox, mailer, netutil, web
from ghost_in_town.brokers import Broker
from ghost_in_town.mailer import Incoming, parse_incoming

from test_engine import D0, ME, FakeMailer, brokers


class SecurityHardeningTest(unittest.TestCase):
    def test_netutil_blocks_private_and_non_http_urls(self):
        for bad in ("http://127.0.0.1:8765/api/state", "https://localhost/x", "http://192.168.1.1/",
                    "http://169.254.169.254/latest/meta-data/", "javascript:alert(1)", "file:///etc/passwd", ""):
            with self.assertRaises(ValueError, msg=bad):
                netutil.validate_public_url(bad)
        with self.assertRaises(ValueError):
            netutil.validate_public_url("http://example.com/", https_only=True)

    def test_unsubscribe_blocks_third_party_mailto_and_ssrf(self):
        sent = []
        r = mailbox.unsubscribe(
            {"method": "mailto", "mailto": "mailto:victim@other.com?subject=hi%0d%0abcc:x&body=spam", "https": None},
            lambda to, s, b: sent.append((to, s, b)),
            domain="shop.fr",
        )
        self.assertFalse(r["ok"])
        self.assertIn("domaine tiers", r["detail"])
        self.assertEqual(sent, [])

        r_ok = mailbox.unsubscribe(
            {"method": "mailto", "mailto": "mailto:unsub@mail.shop.fr?subject=stop%0d%0anow", "https": None},
            lambda to, s, b: sent.append((to, s, b)),
            domain="shop.fr",
        )
        self.assertTrue(r_ok["ok"])
        self.assertEqual(sent[0][0], "unsub@mail.shop.fr")
        self.assertNotIn("\n", sent[0][1])

        r_ssrf = mailbox.unsubscribe(
            {"method": "one-click", "https": "https://127.0.0.1:8765/api/run", "mailto": None},
            None,
            domain="shop.fr",
        )
        self.assertFalse(r_ssrf["ok"])

    def test_add_custom_broker_rejects_javascript_web(self):
        conn = db.connect(":memory:")
        self.addCleanup(conn.close)
        with self.assertRaises(ValueError):
            app.add_custom_broker(conn, "Test", "dpo@test.fr", "javascript:alert(1)")
        slug = app.add_custom_broker(conn, "Test", "dpo@test.fr", "https://test.fr")
        self.assertEqual(slug, "perso-test")

    def test_db_update_rejects_unknown_column(self):
        conn = db.connect(":memory:")
        self.addCleanup(conn.close)
        with self.assertRaises(ValueError):
            db.update(conn, 1, **{"status; DROP TABLE requests--": "done"})


class EngineAndLogicFixesTest(unittest.TestCase):
    def test_is_candidate_ignores_unrelated_personal_threads(self):
        conn = db.connect(":memory:")
        self.addCleanup(conn.close)
        mail = FakeMailer()
        engine.run(conn, mail, ME, brokers(1), engine.Schedule(), today=D0)

        checked = []

        def spy_fetch(since, is_candidate=None):
            personal_reply = Incoming("ami@gmail.com", "Re: vacances", D0 + timedelta(1),
                                      "<other-thread@gmail.com>", "<other-thread@gmail.com>", "Salut", "<p1@g>")
            broker_reply = Incoming("ticket@zendesk.com", "Re: ticket", D0 + timedelta(1),
                                    "<m0@example.fr>", "", "Your data has been deleted.", "<b1@z>")
            for msg in (personal_reply, broker_reply):
                checked.append((msg.sender, is_candidate(msg)))
            return [m for m in (personal_reply, broker_reply) if is_candidate(m)]

        mail.fetch_since = spy_fetch
        r = engine.run(conn, mail, ME, brokers(1), engine.Schedule(), today=D0 + timedelta(1))
        self.assertEqual(checked, [("ami@gmail.com", False), ("ticket@zendesk.com", True)])
        self.assertEqual(r.auto_closed, [("Broker 0", "Suppression déclarée")])

    def test_newsletter_with_list_unsubscribe_not_archived_as_gdpr_reply(self):
        conn = db.connect(":memory:")
        self.addCleanup(conn.close)
        mail = FakeMailer()
        bs = [Broker("shop", "Shop", "dpo@shop.fr", language="fr")]
        engine.run(conn, mail, ME, bs, engine.Schedule(), today=D0)
        raw = EmailMessage()
        raw["From"] = "Shop <news@shop.fr>"
        raw["Subject"] = "Soldes d'hiver"
        raw["Date"] = "Tue, 06 Jan 2026 10:00:00 +0100"
        raw["List-Unsubscribe"] = "<https://shop.fr/unsub>"
        raw.set_content("Profitez de -50% !")
        inc = parse_incoming(bytes(raw))
        inc.folder, inc.uid = "INBOX", "99"
        mail.inbox.append(inc)
        r = engine.run(conn, mail, ME, bs, engine.Schedule(), today=D0 + timedelta(1), file_label="Ghost-in-town")
        self.assertEqual(r.replied, [])
        self.assertIsNone(mail.filed)

    def test_shared_domain_prefers_exact_reference_match(self):
        conn = db.connect(":memory:")
        self.addCleanup(conn.close)
        mail = FakeMailer()
        bs = [Broker("solocal", "Solocal", "dpo@solocal.com", language="fr"),
              Broker("solocal-ms", "Solocal MS", "dpo.soms@solocal.com", language="fr")]
        engine.run(conn, mail, ME, bs, engine.Schedule(daily_limit=5), today=D0)
        refs = dict(conn.execute("SELECT slug, reference FROM requests").fetchall())
        mail.inbox.append(Incoming("dpo@solocal.com", f"Re: {refs['solocal-ms']}", D0 + timedelta(1),
                                   "", "", "Vos données ont bien été supprimées.", "<s1@solocal>"))
        r = engine.run(conn, mail, ME, bs, engine.Schedule(), today=D0 + timedelta(1))
        self.assertEqual(r.auto_closed, [("Solocal MS", "Suppression déclarée")])

    def test_manual_reopen_not_auto_closed_by_subsequent_ack(self):
        conn = db.connect(":memory:")
        self.addCleanup(conn.close)
        mail = FakeMailer()
        bs = brokers(1)
        engine.run(conn, mail, ME, bs, engine.Schedule(), today=D0)
        mail.inbox.append(Incoming("dpo@b0.com", "Done", D0 + timedelta(1), "", "", "Your data has been deleted.", "<1@b0>"))
        engine.run(conn, mail, ME, bs, engine.Schedule(), today=D0 + timedelta(1))
        rid = conn.execute("SELECT id FROM requests").fetchone()[0]
        db.update(conn, rid, status="replied", note="à revérifier", closed_at=None)
        mail.inbox.append(Incoming("dpo@b0.com", "Auto-reply", D0 + timedelta(2), "", "", "We have received your email.", "<2@b0>"))
        r = engine.run(conn, mail, ME, bs, engine.Schedule(), today=D0 + timedelta(2))
        self.assertEqual(r.auto_closed, [])
        self.assertEqual(conn.execute("SELECT status FROM requests WHERE id = ?", (rid,)).fetchone()[0], "replied")

    def test_mailing_list_removal_not_classified_as_full_erasure(self):
        self.assertNotEqual(classify.categorize("Your email has been removed from our mailing list."), "deleted")

    def test_bounced_first_round_does_not_produce_renewal_subject(self):
        subj, body = letters.erasure(ME, "fr", "GIT-222222",
                                     previous=[{"round": 1, "reference": "GIT-111111", "sent_at": "2026-01-05",
                                                "status": "bounced", "replied_at": "2026-01-05"}])
        self.assertFalse(subj.startswith("Renouvellement"))
        self.assertNotIn("renouvelle", body)

    def test_best_privacy_email_prefers_privacy_over_legal(self):
        self.assertEqual(contacts.best_privacy_email(["legal@exemple.fr", "privacy@exemple.fr"], "exemple.fr"),
                         "privacy@exemple.fr")
        self.assertEqual(contacts.best_privacy_email(["privacy@exemple.fr", "dpo@exemple.fr"], "exemple.fr"),
                         "dpo@exemple.fr")

    def test_privacy_links_restricts_to_same_domain(self):
        html = '<a href="https://evil.com/privacy">Privacy</a><a href="/privacy-policy">Confidentialité</a>'
        self.assertEqual(contacts.privacy_links("https://www.exemple.fr/", html),
                         ["https://www.exemple.fr/privacy-policy"])

    def test_mailbox_empty_contact_resets_to_suggested(self):
        conn = db.connect(":memory:")
        self.addCleanup(conn.close)
        found, ga = mailbox.analyse([{"from": "Shop <info@shop.fr>", "subject": "Bienvenue",
                                      "date": "Mon, 10 Nov 2025 10:00:00 +0100"}], set())
        mailbox.save_scan(conn, found, ga, 1)
        mailbox.update(conn, ["shop.fr"], {"contact": "custom@shop.fr"})
        self.assertEqual(mailbox.companies(conn)[0]["contact"], "custom@shop.fr")
        mailbox.update(conn, ["shop.fr"], {"contact": ""})
        c = mailbox.companies(conn)[0]
        self.assertEqual(c["contact"], "info@shop.fr")
        self.assertFalse(c["contact_edited"])

    def test_unique_slug_handles_long_colliding_names(self):
        long_name = "Entreprise Avec Un Nom Extrêmement Long Qui Dépasse Soixante Caractères"
        taken = {app.slugify(long_name)}
        s2 = web._unique_slug(long_name, "autre-domaine.fr", taken)
        self.assertNotIn(s2, taken)
        self.assertLessEqual(len(s2), 60)

    def test_clear_password_in_settings(self):
        cfg = app.load_config()
        cfg["mail"]["password"] = "secret123"
        web._apply_settings(cfg, {"mail": {"clear_password": True}})
        self.assertEqual(cfg["mail"]["password"], "")

    def test_brokers_snapshot_has_no_duplicate_emails(self):
        bs = brokers_mod.load_brokers()
        emails = [b.email.lower() for b in bs]
        self.assertEqual(len(emails), len(set(emails)))


class CliSmokeTest(unittest.TestCase):
    def test_init_status_bilan_brokers_and_mark(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"GHOST_HOME": tmp}):
            buf = io.StringIO()
            with redirect_stdout(buf):
                self.assertEqual(cli.main(["init"]), 0)
                self.assertEqual(cli.main(["status"]), 0)
                self.assertEqual(cli.main(["bilan", "2026-11"]), 0)
                self.assertEqual(cli.main(["brokers"]), 0)
            out = buf.getvalue()
            self.assertIn("config.toml créé", out)
            self.assertIn("0 entreprise(s) contactée(s)", out)
            self.assertIn("novembre 2026", out)
            self.assertIn("criteo", out)


if __name__ == "__main__":
    unittest.main()
