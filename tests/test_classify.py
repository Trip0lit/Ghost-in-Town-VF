import os
import tempfile
import unittest
from contextlib import closing
from datetime import timedelta
from unittest import mock

from ghost_in_town import app, classify, complaint, db, engine
from ghost_in_town.mailer import Incoming

from test_engine import D0, ME, FakeMailer, brokers

APOLLO_BOT = ("Thanks for contacting Apollo Privacy Support. We've received your email. The fastest way to make a "
              "request: - Remove your profile: Submit the Removal form")
APOLLO_TEAM = ("We could not find any data linked to the following identifier(s) in our database. Regardless, we have "
               "added them to our suppression list to prevent them from being added to our database in the future. "
               "We were unable to process the following phone number(s) because the country code was missing.")


class CategorizeTest(unittest.TestCase):
    def test_real_and_typical_replies(self):
        cases = {
            APOLLO_BOT: "form",
            APOLLO_TEAM: "no_data",
            "Thank you for reaching out to Kaspr. We have received your email and appreciate you contacting us.": "ack",
            "Your personal data has been permanently deleted from our systems.": "deleted",
            "Bonjour, vos données ont bien été supprimées.": "deleted",
            "Nous n'avons trouvé aucune donnée vous concernant.": "no_data",
            "To proceed, please send a copy of your passport to verify your identity.": "id",
            "Merci de nous transmettre un justificatif d'identité.": "id",
            "We are unable to comply with your request as we must retain your data for legal reasons.": "refused",
            "Nous ne pouvons pas donner suite à votre demande.": "refused",
            "Here is our newsletter.": "other",
        }
        for text, expected in cases.items():
            self.assertEqual(classify.categorize(text), expected, text)

    def test_outcome(self):
        self.assertEqual(classify.outcome(["ack"]), (None, None))
        self.assertEqual(classify.outcome(["ack", "no_data"])[0], "done")
        self.assertEqual(classify.outcome(["form", "deleted"])[0], "done")
        self.assertEqual(classify.outcome(["ack", "id"])[0], "replied")
        self.assertIn("CNIL", classify.outcome(["refused"])[1])


class AutoStatusTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.mail = FakeMailer()

    def run_on(self, day):
        return engine.run(self.conn, self.mail, ME, brokers(1), engine.Schedule(), today=day)

    def status(self):
        return self.conn.execute("SELECT status, note FROM requests ORDER BY round DESC").fetchone()

    def reply(self, day, text, mid):
        self.mail.inbox.append(Incoming("dpo@b0.com", "Re: demande", day, "", "", text, mid))

    def test_ack_keeps_request_open_and_reminder_goes_out(self):
        self.run_on(D0)
        self.reply(D0 + timedelta(1), "Nous avons bien reçu votre demande, nous reviendrons vers vous.", "<1@b0>")
        r = self.run_on(D0 + timedelta(1))
        self.assertEqual(self.status()["status"], "sent")
        self.assertEqual(r.replied, [])
        r = self.run_on(D0 + timedelta(35))
        self.assertEqual(r.reminded, ["Broker 0"])

    def test_id_request_needs_action_then_confirmation_closes(self):
        self.run_on(D0)
        self.reply(D0 + timedelta(2), "Please verify your identity by sending a copy of your ID.", "<1@b0>")
        r = self.run_on(D0 + timedelta(2))
        st = self.status()
        self.assertEqual(st["status"], "replied")
        self.assertIn("identité", st["note"])
        self.assertEqual(len(r.replied), 1)
        self.reply(D0 + timedelta(9), "Your data has been deleted.", "<2@b0>")
        r = self.run_on(D0 + timedelta(9))
        self.assertEqual(self.status()["status"], "done")
        self.assertEqual(r.auto_closed, [("Broker 0", "Suppression déclarée")])

    def test_user_closed_request_is_not_reopened(self):
        self.run_on(D0)
        rid = self.conn.execute("SELECT id FROM requests").fetchone()[0]
        db.update(self.conn, rid, status="done", note="vu par moi")
        self.reply(D0 + timedelta(3), "Thanks for your message, ticket #123 created.", "<1@b0>")
        self.run_on(D0 + timedelta(3))
        self.assertEqual(tuple(self.status()), ("done", "vu par moi"))


class UpgradeAndComplaintTest(unittest.TestCase):
    def test_existing_replies_are_classified_and_statuses_updated(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"GHOST_HOME": tmp}):
            with closing(db.connect(app.db_path())) as conn:
                for i, (slug, text) in enumerate((("apollo", APOLLO_TEAM), ("kaspr", "We have received your email."))):
                    cur = conn.execute("INSERT INTO requests (slug, broker_name, email, language, reference, round, status,"
                                       " sent_at, message_id, body, replied_at) VALUES (?,?,?,'en',?,1,'replied',"
                                       "'2026-11-20','<s@x>','...','2026-11-21')", (slug, slug.title(), f"p@{slug}.io", f"GIT-{i}"))
                    db.add_message(conn, cur.lastrowid, slug, "in", "reply", "2026-11-21", f"p@{slug}.io", "", "Re", text, f"<{slug}>")
                db.set_meta(conn, "upgrade_html_bodies", "1")
                app.upgrade_data(conn)
                st = dict(conn.execute("SELECT slug, status FROM requests").fetchall())
                self.assertEqual(st, {"apollo": "done", "kaspr": "sent"})
                cats = dict(conn.execute("SELECT slug, category FROM messages").fetchall())
                self.assertEqual(cats, {"apollo": "no_data", "kaspr": "ack"})

    def test_complaint_for_unanswered_broker(self):
        conn = db.connect(":memory:")
        self.addCleanup(conn.close)
        mail = FakeMailer()
        for day in (D0, D0 + timedelta(35), D0 + timedelta(50)):
            engine.run(conn, mail, ME, brokers(1), engine.Schedule(), today=day)
        ref = conn.execute("SELECT reference FROM requests").fetchone()[0]
        c = complaint.build(conn, "b0", ME, "https://b0.com")
        self.assertIn("Absence de réponse", c["subject"])
        self.assertIn(f"le 05/01/2026, j'ai adressé à Broker 0 (dpo@b0.com)", c["text"].replace("Le ", "le ", 1))
        self.assertIn("je l'ai relancé", c["text"])
        self.assertIn("a expiré le 04/02/2026", c["text"])
        self.assertIn("ANNEXE", c["text"])
        self.assertIn(ref, c["text"])
        self.assertEqual(c["filename"], "plainte-cnil-broker-0.txt")
        with self.assertRaises(ValueError):
            complaint.build(conn, "inconnu", ME)
        conn.execute("UPDATE requests SET broker_name = 'Exemple Inc.'")
        self.assertNotIn("Inc..", complaint.build(conn, "b0", ME)["text"])


class ComprehensionOverhaulTest(unittest.TestCase):
    def test_strip_quoted_prevents_false_ack_from_original_gdpr_letter(self):
        quoted = (
            "Hello,\n"
            "Could you clarify which product you used?\n\n"
            "On 2026-11-26, Alice Martin wrote:\n"
            "> Dear Sir or Madam,\n"
            "> Pursuant to Article 17 GDPR, you must confirm erasure within one month.\n"
            "> Please add me to your suppression list.\n"
        )
        clean = classify.strip_quoted(quoted)
        self.assertIn("Could you clarify", clean)
        self.assertNotIn("within one month", clean)
        self.assertEqual(classify.categorize(quoted), "other")

    def test_strip_quoted_inline_french_gdpr_letter(self):
        quoted = (
            "Bonjour,\n"
            "Merci de préciser votre numéro client pour retrouver votre dossier.\n\n"
            "Madame, Monsieur,\n\n"
            "Conformément à l'article 17 du Règlement général sur la protection des données (RGPD), "
            "je vous demande l'effacement et mon inscription sur votre liste d'opposition.\n"
        )
        res = classify.analyze_rules(quoted, "Re: Demande d'effacement")
        self.assertEqual(res["category"], "more_info")
        self.assertIn("numéro client", res["summary"])

    def test_confirm_link_extracts_exact_url_and_beats_generic_verify_identity(self):
        body = (
            "Hello,\n"
            "Please verify your identity by clicking the link below within 24 hours to confirm your request:\n"
            "https://privacyportal.onetrust.com/request/confirm?token=xyz987\n\n"
            "Follow us on https://twitter.com/example\n"
            "Privacy policy: https://example.com/privacy-policy\n"
            "Unsubscribe: https://example.com/unsubscribe\n"
        )
        res = classify.analyze_rules(body, "Confirm your privacy request")
        self.assertEqual(res["category"], "confirm_link")
        self.assertEqual(res["action_url"], "https://privacyportal.onetrust.com/request/confirm?token=xyz987")
        self.assertEqual(classify.outcome(["confirm_link"])[0], "replied")

    def test_more_info_distinct_from_id_card(self):
        body = (
            "Hello,\n"
            "To locate your records in our ad platform, please provide your Cookie ID or Mobile Advertising ID (MAID).\n"
        )
        res = classify.analyze_rules(body, "Re: GDPR erasure")
        self.assertEqual(res["category"], "more_info")

    def test_conditional_deletion_not_marked_deleted(self):
        body = (
            "Bonjour,\n"
            "Avant de pouvoir supprimer vos données, merci de nous fournir votre adresse postale.\n"
        )
        self.assertEqual(classify.categorize(body), "more_info")
        body2 = "Before we can delete your data, please confirm your request via this link: https://ex.co/verify?t=1"
        self.assertEqual(classify.categorize(body2), "confirm_link")

    def test_ai_ollama_and_gemini_json_and_url_guard_and_fallback(self):
        body = "Please click https://real.example/confirm?tok=42 to validate your deletion request."
        # 1. Mock Ollama returning valid JSON + hallucinated URL -> hallucinated URL must be rejected
        fake_ollama = {"message": {"content": (
            '{"category":"confirm_link","summary":"Cliquer pour valider.","action_hint":"Cliquez vite.",'
            '"action_url":"https://evil.invalid/phish"}'
        )}}
        with mock.patch.object(classify, "_http_post_json", return_value=fake_ollama):
            res = classify.analyze(body, "Confirm", "Example", {"provider": "ollama", "model": "llama3.2"})
        self.assertEqual(res["category"], "confirm_link")
        self.assertEqual(res["analyzed_by"], "ollama")
        self.assertEqual(res["summary"], "Cliquer pour valider.")
        # Fallback URL from real email instead of hallucinated evil URL
        self.assertEqual(res["action_url"], "https://real.example/confirm?tok=42")

        # 2. Mock Gemini Interactions API response
        fake_gemini = {"steps": [{"type": "model_output", "content": [{"type": "text", "text": (
            '{"category":"deleted","summary":"Vos données sont effacées.","action_hint":"Rien à faire.","action_url":""}'
        )}]}]}
        with mock.patch.object(classify, "_http_post_json", return_value=fake_gemini):
            res2 = classify.analyze("Done, erased.", "Re", "Example",
                                    {"provider": "gemini", "api_key": "secret-key"})
        self.assertEqual(res2["category"], "deleted")
        self.assertEqual(res2["analyzed_by"], "gemini")

        # 3. Network error falls back silently to local rules
        with mock.patch.object(classify, "_http_post_json", side_effect=OSError("connection refused")):
            res3 = classify.analyze(body, "Confirm", "Example", {"provider": "ollama"})
        self.assertEqual(res3["category"], "confirm_link")
        self.assertEqual(res3["analyzed_by"], "rules")

    def test_reanalyze_fixes_misclassified_mediapost_and_removes_false_manual_task(self):
        from ghost_in_town import manual
        conn = db.connect(":memory:")
        self.addCleanup(conn.close)
        cur = conn.execute(
            "INSERT INTO requests (slug, broker_name, email, language, reference, round, status, "
            "sent_at, message_id, body, replied_at, note) VALUES "
            "('mediapost-fr', 'Mediapost', 'exercicedesdroits@mediaposte.fr', 'fr', 'GIT-MP1', 1, 'replied', "
            "'2026-11-26', '<m0@x>', '...', '2026-11-26', 'Formulaire demandé')"
        )
        rid = cur.lastrowid
        mp_body = (
            "Demande n° S261125_0077\n\nBonjour,\n"
            "Nous vous confirmons la réception de votre message adressé le 26/11/2026.\n"
            "Votre demande va être prise en charge dans les meilleurs délais.\n"
            "Pour toute autre demande, utilisez notre formulaire de contact."
        )
        db.add_message(conn, rid, "mediapost-fr", "in", "reply", "2026-11-26",
                       "exercicedesdroits@mediaposte.fr", "", "Votre demande vient être prise en compte",
                       mp_body, "<mp1@x>", category="form")
        manual.add_from_reply(conn, "mediapost-fr", "Mediapost", "", D0, "Votre demande vient être prise en compte")

        res = app.reanalyze_messages(conn, {"ai": {"provider": "none"}}, slug="mediapost-fr")
        self.assertEqual(res["analyzed"], 1)
        self.assertEqual(res["changed"], 1)
        msg = conn.execute("SELECT category, summary, analyzed_by FROM messages WHERE slug = 'mediapost-fr'").fetchone()
        self.assertEqual(msg["category"], "ack")
        self.assertTrue(msg["summary"])
        self.assertEqual(msg["analyzed_by"], "rules")
        req = conn.execute("SELECT status FROM requests WHERE id = ?", (rid,)).fetchone()
        self.assertEqual(req["status"], "sent")
        mt = conn.execute("SELECT * FROM manual_tasks WHERE slug = 'mediapost-fr'").fetchone()
        self.assertIsNone(mt)

    def test_zendesk_reply_above_banner_and_french_ack(self):
        body = (
            "## Reply above this line / Répondre au dessus de cette ligne ##\n\n"
            "Merci pour votre message.\n\n"
            "Votre demande a été reçue et sera examinée par notre équipe dès que possible.\n\n"
            "Nous ne manquerons pas de vous informer dès qu'une mise-à-jour sera disponible.\n\n"
            "Vous pouvez vérifier le status de votre demande à tout moment en utilisant le lien ci-dessous.\n"
            "(#4670610)\n"
        )
        res = classify.analyze_rules(body, "Demande d'effacement de données personnelles (art. 17 RGPD) – réf. GIT-4853B8")
        self.assertEqual(res["category"], "ack")
        self.assertNotIn("Reply above", res["summary"])
        # Même sur un message 'other' commençant par ce bandeau + 'Merci pour votre message', l'extrait doit sauter le bandeau
        body_other = (
            "## Reply above this line / Répondre au dessus de cette ligne ##\n\n"
            "Merci pour votre message.\n\n"
            "Pouvez-vous nous indiquer si vous souhaitez fermer votre chaîne vidéo ?\n"
        )
        clean = classify.strip_quoted(body_other)
        self.assertNotIn("Reply above", clean)
        excerpt = classify._key_excerpt(clean)
        self.assertIn("chaîne vidéo", excerpt)


if __name__ == "__main__":
    unittest.main()
