import unittest
from datetime import date
from email.message import EmailMessage
from unittest import mock

from ghost_in_town import mailer

SETTINGS = mailer.MailSettings(
    from_addr="jeanne@example.fr", from_name="Jeanne Test", smtp_host="smtp.x", smtp_port=465,
    imap_host="imap.x", imap_port=993, username="jeanne@example.fr", password="pw")


def raw(sender, subject, body="texte"):
    m = EmailMessage()
    m["From"], m["Subject"], m["Date"] = sender, subject, "Tue, 06 Jan 2026 10:00:00 +0100"
    m.set_content(body)
    return bytes(m)


class FakeImap:
    """Imite les réponses d'imaplib (UID tantôt avant, tantôt après le littéral)."""
    msgs = {b"41": raw("dpo@criteo.com", "Re: demande", "Effacé."),
            b"42": raw("newsletter@shop.com", "Promo")}

    def __init__(self, *a, **kw): pass
    def __enter__(self): return self
    def __exit__(self, *a): pass
    def login(self, *a): return ("OK", [])
    def select(self, *a, **k): return ("OK", [b"2"])

    def uid(self, cmd, *args):
        if cmd == "SEARCH":
            return ("OK", [b"41 42"])
        uids, what = args
        out = []
        for u in uids.split(b","):
            data = self.msgs[u]
            if "HEADER" in what:
                data = data.split(b"\n\n")[0] + b"\n\n"
                out += [(b"1 (BODY[HEADER] {%d}" % len(data), data), b" UID " + u + b")"]
            else:
                out += [(b"1 (UID " + u + b" BODY[] {%d}" % len(data), data), b")"]
        return ("OK", out)


class FilingImap:
    """Faux serveur pour le rangement : enregistre les commandes reçues."""
    capabilities = ("IMAP4REV1", "MOVE")
    log = []

    def __init__(self, *a, **kw): pass
    def __enter__(self): return self
    def __exit__(self, *a): pass
    def login(self, *a): return ("OK", [])
    def create(self, name): self.log.append(("CREATE", name)); return ("NO", [b"exists"])
    def select(self, folder, readonly=False): self.log.append(("SELECT", folder)); return ("OK", [b"1"])
    def uid(self, cmd, *args): self.log.append((cmd,) + args); return ("OK", [])
    def expunge(self): self.log.append(("EXPUNGE",)); return ("OK", [])


class MailerTest(unittest.TestCase):
    def test_file_messages_uses_move(self):
        FilingImap.log = []
        with mock.patch.object(mailer.imaplib, "IMAP4_SSL", FilingImap):
            n = mailer.SmtpImapMailer(SETTINGS).file_messages(
                [("INBOX", "7"), ("INBOX", "9"), ("Ghost-in-town", "3"), ("", "")], "Ghost-in-town")
        self.assertEqual(n, 2)
        self.assertIn(("MOVE", "7,9", '"Ghost-in-town"'), FilingImap.log)
        self.assertNotIn(("SELECT", '"Ghost-in-town"'), FilingImap.log)  # déjà rangé : ignoré

    def test_file_messages_without_move_copies_then_deletes(self):
        FilingImap.log = []
        with mock.patch.object(mailer.imaplib, "IMAP4_SSL", FilingImap), \
             mock.patch.object(FilingImap, "capabilities", ("IMAP4REV1",)):
            mailer.SmtpImapMailer(SETTINGS).file_messages([("INBOX", "7")], "Ghost-in-town")
        cmds = [c[0] for c in FilingImap.log]
        self.assertEqual(cmds[-3:], ["COPY", "STORE", "EXPUNGE"])

    def test_fetch_records_folder_and_uid(self):
        with mock.patch.object(mailer.imaplib, "IMAP4_SSL", FakeImap):
            msgs = mailer.SmtpImapMailer(SETTINGS).fetch_since(date(2026, 1, 1),
                                                               lambda m: m.sender.endswith("criteo.com"))
        self.assertEqual((msgs[0].folder, msgs[0].uid), ("INBOX", "41"))

    def test_imap_fetch_only_candidates(self):
        fetched = []
        orig = FakeImap.uid

        def spy(self, cmd, *args):
            if cmd == "FETCH" and "HEADER" not in args[1]:
                fetched.append(args[0])
            return orig(self, cmd, *args)

        with mock.patch.object(mailer.imaplib, "IMAP4_SSL", FakeImap), \
             mock.patch.object(FakeImap, "uid", spy):
            msgs = mailer.SmtpImapMailer(SETTINGS).fetch_since(
                date(2026, 1, 1), lambda m: m.sender.endswith("criteo.com"))
        self.assertEqual([m.sender for m in msgs], ["dpo@criteo.com"])
        self.assertIn("Effacé", msgs[0].text)
        self.assertEqual(fetched, [b"41"])

    def test_smtp_send(self):
        server = mock.MagicMock()
        with mock.patch.object(mailer.smtplib, "SMTP_SSL", return_value=server):
            mid = mailer.SmtpImapMailer(SETTINGS).send("dpo@x.com", "Sujet é", "Corps", "<a@b>")
        sent = server.__enter__.return_value.send_message.call_args[0][0] \
            if server.__enter__.return_value.send_message.called else server.send_message.call_args[0][0]
        self.assertEqual(sent["To"], "dpo@x.com")
        self.assertEqual(sent["In-Reply-To"], "<a@b>")
        self.assertEqual(sent["Message-ID"], mid)


if __name__ == "__main__":
    unittest.main()
