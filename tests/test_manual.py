import unittest
from datetime import date, timedelta

from ghost_in_town import db, engine, manual, reports
from ghost_in_town.mailer import Incoming

from test_engine import D0, ME, FakeMailer, brokers


class ManualTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")
        self.addCleanup(self.conn.close)

    def test_list_brokers_synced_and_risky_ignored_by_default(self):
        tasks = {t["slug"]: t for t in manual.table(self.conn, 90, D0)}
        self.assertEqual(tasks["quantcast"]["status"], "todo")
        self.assertEqual(tasks["quantcast"]["medium"], "webform")
        self.assertTrue(tasks["quantcast"]["url"].startswith("https://"))
        self.assertEqual(tasks["appnexus"]["medium"], "letter")
        for slug in ("google", "oculuscom", "informationgroup"):     # retirés de la liste
            self.assertNotIn(slug, tasks)

    def test_done_then_reminder_after_renewal_period(self):
        manual.table(self.conn, 90, D0)
        manual.mark_done(self.conn, "quantcast", "envoyé", today=D0)
        t = {x["slug"]: x for x in manual.table(self.conn, 90, D0 + timedelta(89))}["quantcast"]
        self.assertEqual((t["status"], t["next_due"]), ("done", (D0 + timedelta(90)).isoformat()))
        t = {x["slug"]: x for x in manual.table(self.conn, 90, D0 + timedelta(90))}["quantcast"]
        self.assertEqual(t["status"], "todo")
        kinds = [e["kind"] for e in manual.events(self.conn, "quantcast")]
        self.assertEqual(kinds, ["added", "done"])

    def test_removed_list_entries_are_deleted_from_existing_database(self):
        # base créée avec une ancienne version qui contenait Google
        self.conn.execute("INSERT INTO manual_tasks (slug, name, medium, origin, created_at)"
                          " VALUES ('google', 'Google LLC', 'webform', 'list', '2026-01-01')")
        self.conn.execute("INSERT INTO manual_events (slug, at, kind) VALUES ('google', '2026-01-01', 'added')")
        self.assertNotIn("google", {t["slug"] for t in manual.table(self.conn, 90, D0)})
        self.assertEqual(manual.events(self.conn, "google"), [])

    def test_ignore_and_custom_task(self):
        manual.table(self.conn, 90, D0)
        manual.set_enabled(self.conn, "tapjoy", False)
        tasks = {t["slug"]: t for t in manual.table(self.conn, 90, D0)}
        self.assertEqual(tasks["tapjoy"]["status"], "ignored")
        slug = manual.add_custom(self.conn, "Ma Banque", "https://banque.fr/rgpd", today=D0)
        self.assertIn(slug, {t["slug"] for t in manual.due(self.conn, 90, D0)})
        with self.assertRaises(ValueError):
            manual.add_custom(self.conn, "Sans lien", "pas-une-url")
        manual.delete_custom(self.conn, slug)
        self.assertNotIn(slug, {t["slug"] for t in manual.table(self.conn, 90, D0)})

    def test_letter_contains_address_and_suppression_list(self):
        manual.table(self.conn, 90, D0)
        letter = manual.letter_for(self.conn, "appnexus", ME)
        self.assertIn("New York", letter["text"])
        self.assertIn("Jeanne Test", letter["text"])
        self.assertIn("suppression list", letter["text"])

    def test_form_detection(self):
        self.assertEqual(manual.form_request_in(
            "The fastest way: Submit the Removal form https://www.apollo.io/privacy/remove. Thanks"),
            (True, "https://www.apollo.io/privacy/remove"))
        self.assertEqual(manual.form_request_in("Merci d'utiliser notre formulaire en ligne."), (True, ""))
        self.assertFalse(manual.form_request_in("We deleted your data. Submit a new ticket if needed.")[0])


class ReplyToTaskTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.mail = FakeMailer()

    def run_on(self, day):
        return engine.run(self.conn, self.mail, ME, brokers(1), engine.Schedule(), today=day)

    def test_reply_asking_for_form_creates_task_then_done_closes_request(self):
        self.run_on(D0)
        self.mail.inbox.append(Incoming("privacy@b0.com", "We received your email", D0 + timedelta(1), "", "",
                                        "Please use our privacy portal request form: https://b0.com/privacy/form",
                                        "<f1@b0>"))
        r = self.run_on(D0 + timedelta(1))
        self.assertEqual(r.manual_new, ["Broker 0"])
        self.assertTrue(r.has_news())
        task = {t["slug"]: t for t in manual.table(self.conn, 90, D0 + timedelta(1))}["b0"]
        self.assertEqual((task["origin"], task["url"], task["status"]), ("reply", "https://b0.com/privacy/form", "todo"))
        manual.mark_done(self.conn, "b0", "formulaire rempli", today=D0 + timedelta(2))
        status = self.conn.execute("SELECT status FROM requests WHERE slug = 'b0'").fetchone()[0]
        self.assertEqual(status, "done")
        # un nouveau message identique ne recrée pas de démarche ; un autre cycle peut la rouvrir
        rep = reports.monthly(self.conn, "2026-01", 90, D0 + timedelta(3))
        self.assertEqual([d["slug"] for d in rep["manual_done"]], ["b0"])
        self.assertIn("Broker 0", [n["name"] for n in rep["manual_new"]])
        self.assertIn("Démarches faites vous-même", reports.as_text(rep))
        self.assertTrue(all(t["status"] == "todo" for t in rep["todo_manual"]))  # bouton « Fait » affichable
        self.assertTrue(manual.add_from_reply(self.conn, "b0", "Broker 0", "", D0 + timedelta(95), "Use our form"))
        self.assertEqual([e["kind"] for e in manual.events(self.conn, "b0")], ["added", "done", "reopened"])


if __name__ == "__main__":
    unittest.main()
