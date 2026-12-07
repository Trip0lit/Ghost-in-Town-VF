import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

from ghost_in_town import app, db, mailbox, sectors, web
from ghost_in_town.mailer import MailSettings

from test_engine import FakeMailer


def H(frm, subject, day="Mon, 10 Nov 2025 10:00:00 +0100", **extra):
    h = {"from": frm, "subject": subject, "date": day}
    h.update({k.replace("_", "-"): v for k, v in extra.items()})
    return h


HEADERS = [
    H("Rouli <noreply@rouli.com>", "Bienvenue sur Rouli"),
    H("Modix <info@service.modix.fr>", "Votre commande est confirmée", reply_to="service@modix.fr"),
    H("Modix <newsletter@news.modix.fr>", "-50 % ce week-end",
      list_unsubscribe="<https://z.example/u>, <mailto:unsub@modix.fr?subject=stop>",
      list_unsubscribe_post="List-Unsubscribe=One-Click"),
    H("=?UTF-8?B?TMOpYQ==?= <lea@gmail.com>", "Salut"),
    H("Sonora <no-reply@sonora.com>", "=?UTF-8?Q?R=C3=A9initialisez_votre_mot_de_passe?="),
    H("Le Bulletin <hello@lebulletin.com>", "Édition 42", list_unsubscribe="<https://lebulletin.com/unsub>"),
    H("Google <no-reply@accounts.google.com>", "Visio a désormais accès à votre compte Google"),
    H("Visio <no-reply@visio.us>", "Réunion"),
    H("Electro <service@electro-exemple.com>", "Votre facture"),
    H("Moi <moi@gmail.com>", "envoyé"),
]
PREFS = {"keep_domains": ["rouli.com"], "deletion_links": {"sonora.com": "https://sonora.com/fr/close-account/"}, "already_contacted": {"electro-exemple.com": "2025-01-15"},
         "known_contacts": {"electro-exemple.com": "cil@electro-exemple.com"}}


class AnalyseTest(unittest.TestCase):
    def setUp(self):
        self.found, self.google = mailbox.analyse(HEADERS, {"moi@gmail.com"}, PREFS)

    def test_groups_by_company_and_skips_personal_addresses(self):
        self.assertEqual(set(self.found), {"rouli.com", "modix.fr", "sonora.com", "lebulletin.com", "google.com",
                                           "visio.us", "electro-exemple.com"})
        self.assertEqual(self.found["modix.fr"]["count"], 2)

    def test_account_probability(self):
        self.assertEqual(self.found["sonora.com"]["proba"], "forte")     # mot de passe (objet encodé)
        self.assertEqual(self.found["modix.fr"]["proba"], "moyenne")    # commande
        self.assertEqual(self.found["lebulletin.com"]["proba"], "faible")
        self.assertEqual(self.found["lebulletin.com"]["category"], "newsletter")
        self.assertEqual(self.found["visio.us"]["proba"], "forte")         # accès Google
        self.assertEqual(self.google, [{"name": "Visio", "date": "2025-11-10"}])

    def test_contact_address(self):
        self.assertEqual(self.found["modix.fr"]["contact_suggested"], "service@modix.fr")
        self.assertEqual(self.found["sonora.com"]["contact_suggested"], "dpo@sonora.com")   # noreply : devinée
        self.assertEqual(self.found["sonora.com"]["contact_source"], "devinée")
        self.assertEqual(self.found["electro-exemple.com"]["contact_suggested"], "cil@electro-exemple.com")
        self.assertEqual(self.found["electro-exemple.com"]["contact_source"], "connue")

    def test_preferences_and_unsubscribe(self):
        self.assertTrue(self.found["rouli.com"]["keep_default"])
        self.assertTrue(self.found["google.com"]["keep_default"])   # compte Google : jamais par défaut
        self.assertEqual(self.found["electro-exemple.com"]["already_contacted"], "2025-01-15")
        self.assertEqual(self.found["modix.fr"]["unsub"]["method"], "one-click")
        self.assertEqual(self.found["lebulletin.com"]["unsub"]["method"], "lien")
        self.assertIn("sonora.com/fr/close-account", self.found["sonora.com"]["deletion_link"])

    def test_registrable_domain(self):
        self.assertEqual(mailbox.registrable_domain("e.mail.modix.fr"), "modix.fr")
        self.assertEqual(mailbox.registrable_domain("news.exemple.co.uk"), "exemple.co.uk")
        self.assertEqual(mailbox.registrable_domain("dgfip.impots.gouv.fr"), "impots.gouv.fr")
        self.assertFalse(mailbox.domain_matches("abcx.com", "x.com"))
        self.assertTrue(mailbox.domain_matches("mail.exemplebus.com", "bus"))


class SectorTest(unittest.TestCase):
    def test_generic_domain_words(self):
        self.assertEqual(sectors.classify("mabanque-exemple.fr")[0], "Banque et assurance")
        self.assertEqual(sectors.classify("exemple-assurances.fr")[0], "Banque et assurance")
        self.assertEqual(sectors.classify("ticketshop.fr")[0], "Billetterie et sorties")   # le mot-clé le plus long gagne
        self.assertEqual(sectors.classify("ville-exemple.fr")[0], "Administration")
        self.assertEqual(sectors.classify("dgfip.impots.gouv.fr")[0], "Administration")
        self.assertEqual(sectors.classify("modix.fr"), ("Autre", None))           # aucune marque intégrée

    def test_no_builtin_brand_list(self):
        brands = [k for k in sectors.DOMAIN_SECTORS if sectors.DOMAIN_SECTORS[k] != "Grandes plateformes" and "." in k
                  and k != "gouv.fr"]
        self.assertEqual(brands, [])

    def test_sensitive(self):
        for domain in ("google.com", "facebookmail.com", "microsoft.com", "mabanque-exemple.fr", "cryptoexemple.com",
                       "sante-exemple.fr", "exemple.gouv.fr"):
            self.assertIsNotNone(sectors.classify(domain)[1], domain)
        self.assertIsNone(sectors.classify("modix.fr")[1])

    def test_fallback_on_words(self):
        self.assertEqual(sectors.classify("inconnu.fr", "Banque Exemple")[0], "Banque et assurance")
        self.assertEqual(sectors.classify("inconnu.fr", "X", ["Votre facture d'expédition à Paris"])[0], "Autre")
        self.assertEqual(sectors.classify("inconnu.fr", category="newsletter")[0], "Presse et newsletters")


class FakeImap:
    def __init__(self, *a, **kw):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def login(self, *a):
        return "OK", []

    def list(self):
        return "OK", [b'(\\HasNoChildren) "/" "INBOX"', b'(\\All \\HasNoChildren) "/" "[Gmail]/Tous les messages"']

    def select(self, name, readonly=False):
        self.selected = name
        return ("OK", [b"2"]) if name == '"[Gmail]/Tous les messages"' else ("NO", [])

    def uid(self, cmd, *args):
        if cmd == "SEARCH":
            return "OK", [b"1 2"]
        raws = [b"From: Rouli <noreply@rouli.com>\r\nSubject: Bienvenue\r\n\r\n",
                b"From: Modix <info@modix.fr>\r\nSubject: Commande\r\n\r\n"]
        return "OK", [(b"1 (UID 1 BODY[HEADER.FIELDS (FROM)] {40}", raws[0]), b")",
                      (b"2 (UID 2 BODY[HEADER.FIELDS (FROM)] {40}", raws[1]), b")"]


class ImapTest(unittest.TestCase):
    def test_reads_gmail_all_mail_folder(self):
        s = MailSettings("a@x.fr", "A", "smtp", 465, "imap", 993, "a@x.fr", "pw")
        with mock.patch.object(mailbox.imaplib, "IMAP4_SSL", FakeImap):
            heads = mailbox.fetch_headers(s)
        self.assertEqual([h["subject"] for h in heads], ["Bienvenue", "Commande"])


class UnsubscribeTest(unittest.TestCase):
    def test_mailto_sends_email_and_link_is_left_to_user(self):
        sent = []
        r = mailbox.unsubscribe({"method": "mailto", "mailto": "mailto:unsub@z.fr?subject=stop", "https": None},
                                lambda to, s, b: sent.append((to, s)))
        self.assertTrue(r["ok"])
        self.assertEqual(sent, [("unsub@z.fr", "stop")])
        r = mailbox.unsubscribe({"method": "lien", "https": "https://z.fr/u", "mailto": None}, None)
        self.assertFalse(r["ok"])


class MailboxWebTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ, {"GHOST_HOME": self.tmp.name, "GHOST_MAIL_PASSWORD": "pw"})
        self.env.start()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.cleanup)

    def cleanup(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.env.stop()
        self.tmp.cleanup()

    def call(self, path, body=None):
        req = urllib.request.Request(f"http://127.0.0.1:{self.httpd.server_address[1]}{path}",
                                     data=None if body is None else json.dumps(body).encode())
        req.add_header("X-Ghost-Token", web.TOKEN)
        req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def wait_job(self):
        for _ in range(200):
            if not mailbox.JOB.running:
                return
            threading.Event().wait(0.02)

    def test_scan_choose_add_and_send(self):
        self.assertEqual(self.call("/api/mailbox/scan", {})[0], 400)  # pas encore configuré
        self.call("/api/settings", {"identity": {"full_name": "Moi", "email": "moi@gmail.com"},
                                    "mail": {"username": "moi@gmail.com"}})
        with open(os.path.join(self.tmp.name, "mes_preferences_boite.json"), "w", encoding="utf-8") as f:
            json.dump(PREFS, f)
        with mock.patch.object(mailbox, "fetch_headers", lambda *a, **k: HEADERS):
            self.assertEqual(self.call("/api/mailbox/scan", {})[0], 200)
            self.wait_job()
        state = self.call("/api/mailbox")[1]
        self.assertIsNone(mailbox.JOB.error)
        self.assertTrue(state["prefs_file"])
        c = {x["domain"]: x for x in state["companies"]}
        self.assertTrue(c["rouli.com"]["keep"])
        self.assertFalse(c["rouli.com"]["can_add"])
        self.assertTrue(c["sonora.com"]["selected"])
        self.assertTrue(c["modix.fr"]["selected"])
        self.assertFalse(c["electro-exemple.com"]["selected"])       # déjà contactée à la main
        self.assertFalse(c["lebulletin.com"]["selected"])        # simple newsletter
        self.assertEqual(c["modix.fr"]["sector"], "Shopping")
        self.assertIsNotNone(c["google.com"]["sensitive"])
        self.assertIn("Article 17", state["letter"]["body"].replace("l'article 17", "Article 17"))

        self.call("/api/mailbox/update", {"domains": ["modix.fr"], "fields": {"contact": "dpo@modix.fr"}})
        self.call("/api/mailbox/update", {"domains": ["visio.us"], "fields": {"keep": True}})
        self.assertEqual(self.call("/api/mailbox/add", {"domains": ["sonora.com"], "confirm": "non"})[0], 400)
        code, r = self.call("/api/mailbox/add", {"domains": ["sonora.com", "modix.fr", "rouli.com", "visio.us"],
                                                 "confirm": "valider"})
        self.assertEqual(code, 200)
        self.assertEqual(sorted(r["added"]), ["Modix", "Sonora"])

        brokers_ = {b["slug"]: b for b in self.call("/api/brokers")[1]["brokers"]}
        self.assertEqual(brokers_["perso-modix"]["email"], "dpo@modix.fr")
        self.assertTrue(brokers_["perso-modix"]["enabled"])
        c = {x["domain"]: x for x in self.call("/api/mailbox")[1]["companies"]}
        self.assertEqual(c["modix.fr"]["ghost_status"], "queued")
        self.assertFalse(c["modix.fr"]["can_add"])

        # le moteur habituel envoie la demande aux entreprises ajoutées, en priorité
        mail = FakeMailer()
        with mock.patch.object(app, "SmtpImapMailer", lambda s: mail):
            app.run_cycle()
        self.assertIn("dpo@modix.fr", [m[0] for m in mail.sent])
        c = {x["domain"]: x for x in self.call("/api/mailbox")[1]["companies"]}
        self.assertEqual(c["modix.fr"]["ghost_status"], "sent")
        self.assertEqual(c["modix.fr"]["thread_slug"], "perso-modix")

        # recherche des vraies adresses pour celles qui sont devinées
        self.call("/api/mailbox/update", {"domains": ["visio.us"], "fields": {"keep": False}})
        c = {x["domain"]: x for x in self.call("/api/mailbox")[1]["companies"]}
        self.assertEqual(c["visio.us"]["contact_source"], "devinée")
        with mock.patch.object(web.contacts, "find", lambda doms, cache, progress=None: {"visio.us": ("privacy@visio.us", "datarequests.org")}):
            self.assertEqual(self.call("/api/mailbox/find-contacts", {})[0], 200)
            self.wait_job()
        self.assertIsNone(mailbox.JOB.error)
        c = {x["domain"]: x for x in self.call("/api/mailbox")[1]["companies"]}
        self.assertEqual((c["visio.us"]["contact"], c["visio.us"]["contact_source"]), ("privacy@visio.us", "datarequests.org"))

        exp = self.call("/api/mailbox/export")[1]
        self.assertIn("Sonora;sonora.com;Autre;;forte", exp["csv"])
        self.assertIn("### Shopping", exp["md"])
        self.assertIn("- [ ] Visio (alerte du 2025-11-10)", exp["md"])
        self.assertNotIn("Rouli", exp["md"])                    # gardée


if __name__ == "__main__":
    unittest.main()
