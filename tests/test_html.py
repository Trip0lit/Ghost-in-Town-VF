import os
import tempfile
import unittest
from contextlib import closing
from email.message import EmailMessage
from unittest import mock

from ghost_in_town import app, db, manual
from ghost_in_town.mailer import parse_incoming
from ghost_in_town.textutil import html_to_text, readable

KASPR = ('<div dir="ltr"><p style="margin:0in"><font face="arial"><font style="vertical-align:inherit"> Hi,'
         '</font></font></p><br><br><font>Thank you for reaching out to Kaspr.<br>We received your email.</font>'
         '<br><br>Please fill out <a href="https://kaspr.io/privacy-request">this form</a>.'
         '<ul><li>Access</li><li>Deletion &amp; opposition</li></ul><style>.x{color:red}</style>Best,<br>Kaspr</div>')


class HtmlTest(unittest.TestCase):
    def test_html_to_text(self):
        text = html_to_text(KASPR)
        self.assertNotIn("<", text)
        self.assertNotIn("color:red", text)
        self.assertIn("Hi,\n\nThank you for reaching out to Kaspr.\nWe received your email.", text)
        self.assertIn("this form (https://kaspr.io/privacy-request)", text)
        self.assertIn("- Deletion & opposition\n", text)

    def test_plain_text_untouched(self):
        self.assertEqual(readable("Bonjour,\n\nC'est fait. 3 < 5"), "Bonjour,\n\nC'est fait. 3 < 5")

    def test_html_only_email_is_parsed_as_text(self):
        m = EmailMessage()
        m["From"], m["Subject"], m["Date"] = "privacy@kaspr.io", "Re: demande", "Wed, 25 Nov 2026 10:00:00 +0100"
        m.set_content(KASPR, subtype="html")
        inc = parse_incoming(bytes(m))
        self.assertNotIn("<div", inc.text)
        self.assertIn("Thank you for reaching out to Kaspr.", inc.text)


class UpgradeTest(unittest.TestCase):
    def test_existing_html_replies_are_converted_once(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"GHOST_HOME": tmp}):
            with closing(db.connect(app.db_path())) as conn:
                cur = conn.execute("INSERT INTO requests (slug, broker_name, email, language, reference, round, status,"
                                   " sent_at, message_id, body, reply_excerpt) VALUES ('kaspr','KASPR SAS','privacy@kaspr.io',"
                                   "'fr','GIT-1',1,'replied','2026-11-25','<a@x>','...',?)", (KASPR.strip()[:2000],))
                db.add_message(conn, cur.lastrowid, "kaspr", "in", "reply", "2026-11-25", "privacy@kaspr.io", "",
                               "Re: demande", KASPR, "<k1@kaspr>")
                app.upgrade_data(conn)
                body = conn.execute("SELECT body FROM messages").fetchone()[0]
                self.assertTrue(body.startswith("Hi,"))
                excerpt = conn.execute("SELECT reply_excerpt FROM requests").fetchone()[0]
                self.assertTrue(excerpt.startswith("Hi,"))
                task = {t["slug"]: t for t in manual.table(conn, 90)}.get("kaspr")
                self.assertIsNotNone(task)  # « please fill out this form » : démarche créée
                self.assertEqual(task["url"], "https://kaspr.io/privacy-request")
                self.assertEqual(db.get_meta(conn, "upgrade_html_bodies"), "1")


if __name__ == "__main__":
    unittest.main()
