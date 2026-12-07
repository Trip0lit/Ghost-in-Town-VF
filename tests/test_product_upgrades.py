import email.message
import os
import tempfile
import unittest
from contextlib import closing
from datetime import date, timedelta
from email.mime.message import MIMEMessage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from unittest import mock

from ghost_in_town import app, brokers as brokers_mod, classify, contacts, db, engine, letters, mailbox, mailer, reports
from ghost_in_town.brokers import Broker
from ghost_in_town.letters import Identity
from ghost_in_town.mailer import parse_incoming

from test_engine import D0, FakeMailer


FULL_ME = Identity(
    full_name="Jeanne Test",
    email="jeanne@example.fr",
    address="12 rue Exemple, 75011 Paris",
    phone="+33 6 12 34 56 78",
    birth_date="1990-01-01",
    other_emails=("ancienne@example.fr",),
    former_addresses=("1 rue Ancienne, Lyon",),
)


def make_gmail_dsn(failed_addr: str, ref: str, orig_mid: str) -> bytes:
    """Construit un vrai DSN multipart/report (RFC 3464) comme celui de Gmail (Address not found)."""
    return (
        "From: Mail Delivery Subsystem <mailer-daemon@googlemail.com>\r\n"
        "Subject: Delivery Status Notification (Failure)\r\n"
        "Date: Tue, 06 Jan 2026 10:00:00 +0100\r\n"
        "Message-ID: <dsn-1@googlemail.com>\r\n"
        "MIME-Version: 1.0\r\n"
        'Content-Type: multipart/report; report-type=delivery-status; boundary="DSNBOUND"\r\n'
        "\r\n"
        "--DSNBOUND\r\n"
        "Content-Type: text/plain; charset=utf-8\r\n"
        "\r\n"
        f"Address not found\r\nYour message wasn't delivered to {failed_addr}.\r\n"
        "--DSNBOUND\r\n"
        "Content-Type: message/delivery-status\r\n"
        "\r\n"
        "Reporting-MTA: dns; googlemail.com\r\n"
        "\r\n"
        f"Final-Recipient: rfc822; {failed_addr}\r\n"
        "Action: failed\r\n"
        "Status: 5.1.1\r\n"
        "--DSNBOUND\r\n"
        "Content-Type: message/rfc822\r\n"
        "\r\n"
        f"To: {failed_addr}\r\n"
        f"Subject: Request for erasure of personal data (Art. 17 GDPR) - ref. {ref}\r\n"
        f"Message-ID: {orig_mid}\r\n"
        "\r\n"
        "Original request body\r\n"
        "--DSNBOUND--\r\n"
    ).encode("utf-8")


class BounceDetectionAndRecoveryTest(unittest.TestCase):
    def test_gmail_multipart_dsn_detected_and_matched(self):
        conn = db.connect(":memory:")
        self.addCleanup(conn.close)
        mail = FakeMailer()
        bs = [Broker("alphonso", "Alphonso Inc.", "infoEU@alphonso.tv", web="https://alphonso.tv", categories="ads")]
        engine.run(conn, mail, FULL_ME, bs, engine.Schedule(), today=D0)
        row = conn.execute("SELECT reference, message_id FROM requests WHERE slug = 'alphonso'").fetchone()

        raw_dsn = make_gmail_dsn("infoEU@alphonso.tv", row["reference"], row["message_id"])
        inc = parse_incoming(raw_dsn)
        self.assertTrue(inc.is_dsn)
        self.assertIn("infoeu@alphonso.tv", inc.failed_recipients)
        self.assertIn(row["reference"], inc.original_subject)

        mail.inbox.append(inc)
        r = engine.run(conn, mail, FULL_ME, bs, engine.Schedule(), today=D0 + timedelta(1))
        self.assertEqual(r.bounced, ["Alphonso Inc."])
        self.assertEqual(r.bounced_slugs, ["alphonso"])
        st = conn.execute("SELECT status FROM requests WHERE slug = 'alphonso'").fetchone()[0]
        self.assertEqual(st, "bounced")

    def test_find_replacement_follows_rebrand_redirect_and_excludes_bounced(self):
        # Simule alphonso.tv -> redirection vers lgads.tv, et infoeu@alphonso.tv exclu
        pages = {
            "https://alphonso.tv": ("https://www.lgads.tv/", '<html><a href="/privacy-policy">Privacy Policy</a></html>'),
            "https://www.lgads.tv/privacy-policy": (
                "https://www.lgads.tv/privacy-policy",
                "Old contact: infoeu@alphonso.tv. New DPO: privacy@lgads.tv "
                '<a href="https://privacy.lgads.tv/dsar">Privacy Portal</a>',
            ),
        }

        def fake_get(url, timeout=10):
            if url not in pages:
                raise OSError("404")
            return pages[url]

        with tempfile.TemporaryDirectory() as tmp:
            res = contacts.find_replacement(
                "alphonso.tv",
                failed_emails={"infoeu@alphonso.tv"},
                web="https://alphonso.tv",
                cache=Path(tmp) / "cache.json",
                download=lambda: [],
                get=fake_get,
            )
        self.assertEqual(res["email"], "privacy@lgads.tv")
        self.assertIn("lgads.tv", res["source"])
        self.assertEqual(res["form_url"], "https://privacy.lgads.tv/dsar")

    def test_apply_broker_email_override_requeues_bounced_broker(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"GHOST_HOME": tmp}):
            with closing(db.connect(app.db_path())) as conn:
                cfg = app.load_config()
                mail = FakeMailer()
                bs = [b for b in app.all_brokers(conn, cfg) if b.slug == "criteo"]
                engine.run(conn, mail, FULL_ME, bs, engine.Schedule(), today=D0)
                rid = conn.execute("SELECT id FROM requests WHERE slug = 'criteo'").fetchone()[0]
                db.update(conn, rid, status="bounced")

                app.apply_broker_email(conn, cfg, "criteo", "new-dpo@criteo.com", source="site de l'entreprise")
                updated = [b for b in app.all_brokers(conn, cfg) if b.slug == "criteo"]
                self.assertEqual(updated[0].email, "new-dpo@criteo.com")

                due = engine.due_brokers(conn, updated, engine.Schedule(), today=D0 + timedelta(1))
                self.assertEqual([(b.slug, rnd) for b, rnd in due], [("criteo", 2)])


class ProductUpgradesTest(unittest.TestCase):
    def test_data_minimization_for_ads_vs_full_for_addresses(self):
        conn = db.connect(":memory:")
        self.addCleanup(conn.close)
        mail = FakeMailer()
        bs = [
            Broker("pub-only", "Pub Only", "dpo@pub.com", categories="ads", language="fr"),
            Broker("addr-co", "Addr Co", "dpo@addr.fr", categories="addresses", language="fr"),
            Broker("cur-co", "Cur Co", "dpo@cur.fr", categories="ads", language="fr", source="curated"),
        ]
        engine.run(conn, mail, FULL_ME, bs, engine.Schedule(daily_limit=5, minimize_for_ads=True), today=D0)
        by_to = {to: body for to, _, body, *_ in mail.sent}

        # Régie pub : nom + emails uniquement, pas d'adresse postale ni téléphone ni date de naissance
        self.assertIn("Jeanne Test", by_to["dpo@pub.com"])
        self.assertIn("jeanne@example.fr", by_to["dpo@pub.com"])
        self.assertNotIn("75011 Paris", by_to["dpo@pub.com"])
        self.assertNotIn("+33 6 12", by_to["dpo@pub.com"])
        self.assertNotIn("1990-01-01", by_to["dpo@pub.com"])

        # Fichier d'adresses et broker curated : identité complète
        self.assertIn("75011 Paris", by_to["dpo@addr.fr"])
        self.assertIn("+33 6 12", by_to["dpo@addr.fr"])
        self.assertIn("75011 Paris", by_to["dpo@cur.fr"])

        # Source des données demandée dès la 1re demande (art. 14.2.f / 15.1.g)
        self.assertIn("15, paragraphe 1, point g)", by_to["dpo@addr.fr"])

    def test_reply_in_thread_and_legal_templates(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"GHOST_HOME": tmp}):
            with closing(db.connect(app.db_path())) as conn:
                cfg = app.load_config()
                cfg["identity"].update(full_name="Jeanne Test", email="jeanne@example.fr")
                cfg["mail"].update(username="jeanne@example.fr", password="pw")
                mail = FakeMailer()
                bs = [Broker("b0", "Broker 0", "dpo@b0.com", language="fr")]
                engine.run(conn, mail, FULL_ME, bs, engine.Schedule(), today=D0)
                ref = conn.execute("SELECT reference FROM requests WHERE slug = 'b0'").fetchone()[0]

                tpls = letters.reply_templates(FULL_ME, "fr", ref)
                self.assertEqual([t["id"] for t in tpls], ["id_pushback", "form_pushback", "confirm", "no_extra_info", "final_notice"])
                self.assertIn("article 12, paragraphe 6", tpls[0]["body"])
                self.assertIn("article 12, paragraphe 2", tpls[1]["body"])

                mid = app.reply_in_thread(conn, cfg, "b0", "", tpls[0]["body"], mailer=mail)
                self.assertTrue(mid)
                self.assertEqual(mail.sent[-1][0], "dpo@b0.com")
                self.assertIn(ref, mail.sent[-1][1])
                msgs = conn.execute("SELECT direction, kind FROM messages WHERE slug = 'b0' ORDER BY id").fetchall()
                self.assertEqual([(m[0], m[1]) for m in msgs], [("out", "request"), ("out", "reply")])

    def test_multilingual_and_partial_retention_classification(self):
        self.assertEqual(classify.categorize("Ihre personenbezogenen Daten wurden vollständig gelöscht."), "deleted")
        self.assertEqual(classify.categorize("Wir haben keine personenbezogenen Daten zu Ihrer Person gespeichert."), "no_data")
        self.assertEqual(classify.categorize("Bitte senden Sie uns eine Ausweiskopie zur Bestätigung Ihrer Identität."), "id")
        self.assertEqual(classify.categorize("Sus datos han sido eliminados de nuestros sistemas."), "deleted")
        # Suppression effective + obligation légale de conservation comptable != refus total
        partial = ("We have deleted your personal data from our marketing systems. "
                   "However, we must retain your invoice data under our legal obligation to retain accounting records.")
        self.assertEqual(classify.categorize(partial), "deleted")

    def test_curated_fr_b2b_and_french_manual_essentials_loaded(self):
        bs = {b.slug for b in brokers_mod.load_brokers()}
        for slug in ("cognism", "dropcontact", "kompass-fr", "altares", "bilendi", "hunter-io"):
            self.assertIn(slug, bs)
        ms = {m.slug for m in brokers_mod.load_manual()}
        for slug in ("bloctel", "liste-robinson", "pagesjaunes-liste-rouge", "google-retrait-resultats"):
            self.assertIn(slug, ms)

    def test_mailbox_followup_and_report_effectiveness(self):
        conn = db.connect(":memory:")
        self.addCleanup(conn.close)
        mail = FakeMailer()
        found, ga = mailbox.analyse([{"from": "Shop <info@shop.fr>", "subject": "Bienvenue",
                                      "date": "Mon, 10 Nov 2025 10:00:00 +0100"}], set())
        mailbox.save_scan(conn, found, ga, 1)
        slug = app.add_custom_broker(conn, "Shop", "dpo@shop.fr", "https://shop.fr", "fr")
        mailbox.mark_added(conn, "shop.fr", slug)
        fu_q = mailbox.followup(conn)
        self.assertEqual((fu_q[0]["status"], fu_q[0]["group"]), ("queued", "waiting"))

        engine.run(conn, mail, FULL_ME, [Broker(slug, "Shop", "dpo@shop.fr", language="fr", source="custom")],
                   engine.Schedule(), today=D0)
        fu_sent = mailbox.followup(conn)
        self.assertEqual((fu_sent[0]["status"], fu_sent[0]["group"]), ("sent", "waiting"))

        rep = reports.monthly(conn, "2026-01")
        self.assertTrue(rep["effectiveness"])
        self.assertEqual(rep["effectiveness"][0]["total"], 1)

    def test_avast_sibling_subdomain_timezone_and_portal_replies_are_filed(self):
        conn = db.connect(":memory:")
        self.addCleanup(conn.close)
        mail = FakeMailer()
        bs = [Broker("avast", "AVAST Software s.r.o", "privacy@mail.avast.com", categories="ads", language="en")]
        engine.run(conn, mail, FULL_ME, bs, engine.Schedule(), today=D0)

        # 1. Réponse depuis sous-domaine frère (help2.avast.com), date US veille (D0 - 1), et List-Unsubscribe présent
        m1 = mailer.Incoming(
            sender="support@help2.avast.com",
            subject="Avast request confirmation",
            received=D0 - timedelta(1),
            in_reply_to="",
            references="",
            text="Hello, We confirm the receipt of your request. We will respond within one month.",
            message_id="<avast1@help2.avast.com>",
            folder="INBOX",
            uid="101",
            has_list_unsubscribe=True,
        )
        # 2. Réponse depuis un portail tiers (OneTrust) sans référence GIT-XXXXXX mais citant Avast
        m2 = mailer.Incoming(
            sender="noreply@email.onetrust.com",
            subject="Avast privacy request update",
            received=D0,
            in_reply_to="",
            references="",
            text="Your Avast privacy request has been completed and your personal data has been deleted.",
            message_id="<ot1@onetrust.com>",
            folder="INBOX",
            uid="102",
        )
        mail.inbox.extend([m1, m2])
        r = engine.run(conn, mail, FULL_ME, bs, engine.Schedule(), today=D0, file_label="Ghost in town", send_new=False)
        self.assertEqual(r.sent, [])
        self.assertEqual(r.filed, 2)
        self.assertEqual(mail.filed, [("INBOX", "101", "Ghost in town"), ("INBOX", "102", "Ghost in town")])
        self.assertEqual(r.auto_closed, [("AVAST Software s.r.o", "Suppression déclarée")])

    def test_late_duplicate_bounce_is_still_filed_without_duplicate_alert(self):
        conn = db.connect(":memory:")
        self.addCleanup(conn.close)
        mail = FakeMailer()
        bs = [Broker("alphonso", "Alphonso Inc.", "infoEU@alphonso.tv", categories="ads")]
        engine.run(conn, mail, FULL_ME, bs, engine.Schedule(), today=D0)
        rid = conn.execute("SELECT id FROM requests WHERE slug = 'alphonso'").fetchone()[0]
        db.update(conn, rid, status="bounced")

        late = mailer.Incoming(
            sender="mailer-daemon@googlemail.com",
            subject="Delivery Status Notification (Failure)",
            received=D0 + timedelta(1),
            in_reply_to="",
            references="",
            text="Address not found: infoEU@alphonso.tv",
            message_id="<dsn-late@googlemail.com>",
            folder="INBOX",
            uid="202",
            is_dsn=True,
            failed_recipients=("infoeu@alphonso.tv",),
        )
        mail.inbox.append(late)
        r = engine.run(conn, mail, FULL_ME, bs, engine.Schedule(), today=D0 + timedelta(1),
                       file_label="Ghost in town", send_new=False)
        self.assertEqual(r.bounced, [])
        self.assertEqual(r.filed, 1)
        self.assertEqual(mail.filed, [("INBOX", "202", "Ghost in town")])

    def test_scoped_reports_separate_brokers_and_mailbox(self):
        conn = db.connect(":memory:")
        self.addCleanup(conn.close)
        mail = FakeMailer()
        # 1 entreprise de Ma boîte mail + 1 broker classique
        found, ga = mailbox.analyse([
            {"from": "Shop <info@shop.fr>", "subject": "Bienvenue sur Shop", "date": "Mon, 10 Nov 2025 10:00:00 +0100"},
            {"from": "Rouli <noreply@rouli.com>", "subject": "Votre course", "date": "Mon, 10 Nov 2025 10:00:00 +0100"},
        ], set(), {"keep_domains": ["rouli.com"]})
        mailbox.save_scan(conn, found, ga, 2)
        slug_mb = app.add_custom_broker(conn, "Shop", "dpo@shop.fr", "https://shop.fr", "fr")
        mailbox.mark_added(conn, "shop.fr", slug_mb)
        engine.run(conn, mail, FULL_ME, [
            Broker(slug_mb, "Shop", "dpo@shop.fr", language="fr", source="custom"),
            Broker("criteo", "Criteo", "dpo@criteo.com", categories="ads", language="fr"),
        ], engine.Schedule(daily_limit=5), today=D0)

        rep_b = reports.monthly(conn, "2026-01", scope="brokers")
        rep_m = reports.monthly(conn, "2026-01", scope="mailbox")
        rep_a = reports.monthly(conn, "2026-01", scope="all")
        self.assertEqual(rep_b["requests_sent"], 1)
        self.assertEqual(rep_m["requests_sent"], 1)
        self.assertEqual(rep_a["requests_sent"], 2)
        self.assertEqual(rep_m["mailbox_stats"]["detected"], 2)
        self.assertEqual(rep_m["mailbox_stats"]["kept"], 1)
        self.assertEqual(rep_m["mailbox_stats"]["validated"], 1)
        self.assertIn("(Ma boîte mail)", reports.as_text(rep_m))
        self.assertIn("(Data brokers)", reports.as_text(rep_b))

    def test_mediapost_ack_not_flagged_as_form_and_dismiss_works(self):
        from ghost_in_town import manual
        mediapost = (
            "Bonjour,\nNous vous confirmons la réception de votre message adressé le 26/11/2026 à "
            "exercicedesdroits@mediapost.fr.\nVotre demande va être prise en charge dans les meilleurs délais.\n"
            "Attention, seules les demandes d'exercice des droits sont prises en compte sur cette boîte. "
            "Pour toute autre demande, veuillez utiliser le formulaire de contact."
        )
        self.assertEqual(manual.form_request_in(mediapost), (False, ""))
        self.assertEqual(classify.categorize(mediapost, "Votre demande vient être prise en compte S261125_0077"), "ack")

        # Vérifie aussi la correction 1-clic d'un ancien faux positif déjà présent en base
        conn = db.connect(":memory:")
        self.addCleanup(conn.close)
        mail = FakeMailer()
        bs = [Broker("mediapost-fr", "Mediapost", "exercicedesdroits@mediaposte.fr", language="fr", source="curated")]
        engine.run(conn, mail, FULL_ME, bs, engine.Schedule(), today=D0)
        rid = conn.execute("SELECT id FROM requests WHERE slug = 'mediapost-fr'").fetchone()[0]
        db.add_message(conn, rid, "mediapost-fr", "in", "reply", D0.isoformat(),
                       "exercicedesdroits@mediaposte.fr", "", "Prise en compte", mediapost, "<mp1@x>", "form")
        db.update(conn, rid, status="replied", note="Formulaire demandé")
        manual.add_from_reply(conn, "mediapost-fr", "Mediapost", "", D0, "Prise en compte")

        manual.dismiss_reply_task(conn, "mediapost-fr")
        self.assertIsNone(conn.execute("SELECT 1 FROM manual_tasks WHERE slug = 'mediapost-fr'").fetchone())
        self.assertEqual(conn.execute("SELECT status FROM requests WHERE id = ?", (rid,)).fetchone()[0], "sent")
        self.assertEqual(conn.execute("SELECT category FROM messages WHERE message_id = '<mp1@x>'").fetchone()[0], "ack")


if __name__ == "__main__":
    unittest.main()
