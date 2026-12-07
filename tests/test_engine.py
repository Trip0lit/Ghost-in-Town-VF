import unittest
from datetime import date, timedelta
from email.message import EmailMessage

from ghost_in_town import db, engine
from ghost_in_town.brokers import Broker, filter_records
from ghost_in_town.letters import Identity
from ghost_in_town.mailer import Incoming, parse_incoming

ME = Identity(full_name="Jeanne Test", email="jeanne@example.fr", address="1 rue X, Paris")
D0 = date(2026, 1, 5)


class FakeMailer:
    def __init__(self):
        self.sent = []
        self.inbox = []

    def send(self, to, subject, body, in_reply_to=None):
        mid = f"<m{len(self.sent)}@example.fr>"
        self.sent.append((to, subject, body, in_reply_to, mid))
        return mid

    def fetch_since(self, since, is_candidate=None):
        return [m for m in self.inbox if m.received >= since]

    filed = None

    def file_messages(self, items, label):
        self.filed = (self.filed or []) + [(f, u, label) for f, u in items]
        return len(items)


def brokers(n):
    return [Broker(slug=f"b{i}", name=f"Broker {i}", email=f"dpo@b{i}.com",
                   language="fr" if i % 2 else "en") for i in range(n)]


class EngineTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.mail = FakeMailer()
        self.sched = engine.Schedule(daily_limit=3)

    def run_on(self, day, bs):
        return engine.run(self.conn, self.mail, ME, bs, self.sched, today=day)

    def test_daily_limit_spreads_sends(self):
        bs = brokers(5)
        r1 = self.run_on(D0, bs)
        self.assertEqual(len(r1.sent), 3)
        self.assertEqual(r1.remaining, 2)
        r2 = self.run_on(D0 + timedelta(1), bs)
        self.assertEqual(len(r2.sent), 2)
        r3 = self.run_on(D0 + timedelta(2), bs)
        self.assertEqual(r3.sent, [])

    def test_letter_language_and_identity(self):
        self.run_on(D0, brokers(2))
        by_to = {to: (subj, body) for to, subj, body, *_ in self.mail.sent}
        subj_en, _ = by_to["dpo@b0.com"]
        subj_fr, body_fr = by_to["dpo@b1.com"]
        self.assertIn("Art. 17 GDPR", subj_en)
        self.assertIn("art. 17 RGPD", subj_fr)
        self.assertIn("Jeanne Test", body_fr)
        self.assertIn("1 rue X, Paris", body_fr)

    def test_reminder_then_escalation(self):
        bs = brokers(1)
        self.run_on(D0, bs)
        r = self.run_on(D0 + timedelta(34), bs)
        self.assertEqual(r.reminded, [])
        r = self.run_on(D0 + timedelta(35), bs)
        self.assertEqual(r.reminded, ["Broker 0"])
        self.assertEqual(self.mail.sent[-1][3], "<m0@example.fr>")  # relance dans le fil
        r = self.run_on(D0 + timedelta(50), bs)
        self.assertEqual(r.escalated, ["Broker 0"])

    def test_reply_from_domain_stops_reminder_and_renews_later(self):
        bs = brokers(1)
        self.run_on(D0, bs)
        self.mail.inbox.append(Incoming("privacy@support.b0.com", "Your request", D0 + timedelta(3),
                                        "", "", "We deleted your data."))
        r = self.run_on(D0 + timedelta(4), bs)
        self.assertEqual(r.auto_closed, [("Broker 0", "Suppression déclarée")])  # « We deleted your data. »
        r = self.run_on(D0 + timedelta(40), bs)
        self.assertEqual(r.reminded, [])
        r = self.run_on(D0 + timedelta(90), bs)
        self.assertEqual(r.sent, ["Broker 0"])
        rounds = [row["round"] for row in self.conn.execute("SELECT round FROM requests")]
        self.assertEqual(sorted(rounds), [1, 2])

    def test_reply_matched_by_reference_from_other_domain(self):
        bs = brokers(1)
        self.run_on(D0, bs)
        ref = self.conn.execute("SELECT reference FROM requests").fetchone()[0]
        self.mail.inbox.append(Incoming("ticket@helpdesk.io", f"Re: ... {ref}", D0 + timedelta(1),
                                        "", "", "Please verify your identity"))
        r = self.run_on(D0 + timedelta(1), bs)
        self.assertEqual(len(r.replied), 1)

    def test_unrelated_mail_ignored(self):
        bs = brokers(1)
        self.run_on(D0, bs)
        self.mail.inbox.append(Incoming("ami@gmail.com", "Salut", D0 + timedelta(1), "", "", "coucou"))
        r = self.run_on(D0 + timedelta(1), bs)
        self.assertEqual(r.replied, [])

    def test_bounce(self):
        bs = brokers(1)
        self.run_on(D0, bs)
        self.mail.inbox.append(Incoming("mailer-daemon@googlemail.com", "Delivery Status Notification",
                                        D0, "", "", "Address not found: dpo@b0.com"))
        r = self.run_on(D0 + timedelta(1), bs)
        self.assertEqual(r.bounced, ["Broker 0"])
        r = self.run_on(D0 + timedelta(200), bs)
        self.assertEqual(r.sent, [])  # pas de renvoi vers une adresse invalide

    def test_priority_order(self):
        bs = [Broker("a-ads", "Ads", "p@a.com", categories="ads"),
              Broker("b-addr", "Addr", "p@b.com", categories="addresses"),
              Broker("c-fr", "Fr", "p@c.fr", categories="ads", language="fr"),
              Broker("d-mine", "Mine", "p@d.fr", source="custom")]
        self.sched.daily_limit = 4
        r = self.run_on(D0, bs)
        self.assertEqual(r.sent, ["Mine", "Fr", "Addr", "Ads"])

    def test_first_request_asks_for_suppression_list(self):
        self.run_on(D0, brokers(2))
        bodies = {to: body for to, _, body, *_ in self.mail.sent}
        self.assertIn("liste d'opposition", bodies["dpo@b1.com"])
        self.assertIn("suppression list", bodies["dpo@b0.com"])
        self.assertNotIn("Renouvellement", self.mail.sent[0][1])

    def test_renewal_after_confirmation_cites_previous_request(self):
        bs = brokers(2)[1:]  # b1 : courrier en français
        self.run_on(D0, bs)
        ref1 = self.conn.execute("SELECT reference FROM requests").fetchone()[0]
        self.mail.inbox.append(Incoming("dpo@b1.com", "Fait", D0 + timedelta(4), "", "", "Supprimé", "<ok@b1>"))
        self.run_on(D0 + timedelta(5), bs)
        self.run_on(D0 + timedelta(90), bs)
        subject, body = self.mail.sent[-1][1], self.mail.sent[-1][2]
        self.assertTrue(subject.startswith("Renouvellement"))
        self.assertIn(ref1, body)
        self.assertIn("vous avez répondu le 09/01/2026", body)
        self.assertIn("article 14, paragraphe 2, point f)", body)
        self.assertIn("liste d'opposition", body)

    def test_renewal_after_silence_lists_unanswered_requests(self):
        bs = brokers(1)  # b0 : courrier en anglais
        day = D0
        for _ in range(2):  # deux cycles complets sans réponse
            self.run_on(day, bs)
            self.run_on(day + timedelta(35), bs)
            self.run_on(day + timedelta(50), bs)
            day += timedelta(90)
        self.run_on(day, bs)
        refs = [r[0] for r in self.conn.execute("SELECT reference FROM requests ORDER BY round")]
        self.assertEqual(len(refs), 3)
        body = self.mail.sent[-1][2]
        self.assertIn("request number 3", body)
        self.assertIn(refs[0], body)
        self.assertIn(refs[1], body)
        self.assertIn("without further notice", body)

    def test_send_error_is_reported_not_fatal(self):
        class Flaky(FakeMailer):
            def send(self, to, *a, **k):
                if to == "dpo@b0.com":
                    raise OSError("refusé")
                return super().send(to, *a, **k)
        self.mail = Flaky()
        r = self.run_on(D0, brokers(2))
        self.assertEqual(r.sent, ["Broker 1"])
        self.assertEqual(len(r.errors), 1)


class FilingTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.mail = FakeMailer()

    def run_on(self, day, label="Ghost-in-town"):
        return engine.run(self.conn, self.mail, ME, brokers(1), engine.Schedule(), today=day, file_label=label)

    def msg(self, sender, subject, day, uid, mid):
        m = Incoming(sender, subject, day, "", "", "texte", mid)
        m.folder, m.uid = "INBOX", uid
        return m

    def test_only_recognised_replies_are_filed(self):
        self.run_on(D0)
        self.mail.inbox += [self.msg("dpo@b0.com", "Re", D0 + timedelta(1), "7", "<a@b0>"),
                            self.msg("ami@gmail.com", "Salut", D0 + timedelta(1), "8", "<b@g>")]
        r = self.run_on(D0 + timedelta(1))
        self.assertEqual(self.mail.filed, [("INBOX", "7", "Ghost-in-town")])
        self.assertEqual(r.filed, 1)

    def test_known_reply_still_in_inbox_is_filed_on_next_run(self):
        self.run_on(D0)
        self.mail.inbox.append(self.msg("dpo@b0.com", "Re", D0 + timedelta(1), "7", "<a@b0>"))
        engine.run(self.conn, self.mail, ME, brokers(1), engine.Schedule(), today=D0 + timedelta(1))  # rangement désactivé
        self.assertIsNone(self.mail.filed)
        self.run_on(D0 + timedelta(2))
        self.assertEqual(self.mail.filed, [("INBOX", "7", "Ghost-in-town")])

    def test_filing_error_is_reported(self):
        def boom(items, label):
            raise OSError("refusé")
        self.mail.file_messages = boom
        self.run_on(D0)
        self.mail.inbox.append(self.msg("dpo@b0.com", "Re", D0 + timedelta(1), "7", "<a@b0>"))
        r = self.run_on(D0 + timedelta(1))
        self.assertTrue(any("Rangement" in e for e in r.errors))
        self.assertEqual(len(r.replied), 1)  # la réponse est quand même enregistrée


class ParsingTest(unittest.TestCase):
    def test_parse_incoming(self):
        m = EmailMessage()
        m["From"] = "DPO <DPO@Criteo.com>"
        m["Subject"] = "Re: Demande"
        m["Date"] = "Tue, 06 Jan 2026 10:00:00 +0100"
        m["In-Reply-To"] = "<abc@x>"
        m.set_content("Bonjour, c'est fait.")
        inc = parse_incoming(bytes(m))
        self.assertEqual(inc.sender, "dpo@criteo.com")
        self.assertEqual(inc.received, date(2026, 1, 6))
        self.assertIn("c'est fait", inc.text)

    def test_filter_records(self):
        recs = [
            {"slug": "a", "name": "A", "email": "p@a.fr", "categories": ["ads"], "relevant-countries": ["all"],
             "address": "Paris\nFrance"},
            {"slug": "b", "name": "B", "email": "p@b.de", "categories": ["ads"], "relevant-countries": ["de"]},
            {"slug": "c", "name": "C", "email": "p@c.com", "categories": ["ads"],
             "suggested-transport-medium": "webform"},
            {"slug": "d", "name": "D", "email": "p@d.com", "categories": ["commerce"]},
        ]
        out = filter_records(recs)
        self.assertEqual([b.slug for b in out], ["a"])
        self.assertEqual(out[0].language, "fr")


if __name__ == "__main__":
    unittest.main()
