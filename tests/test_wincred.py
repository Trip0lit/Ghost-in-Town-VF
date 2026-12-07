import os
import tempfile
import unittest
from unittest import mock

from ghost_in_town import app, wincred


class WinCredTest(unittest.TestCase):
    def test_decode_blob_utf16_and_utf8(self):
        self.assertEqual(wincred.decode_blob("abcd efgh ijkl mnop".encode("utf-16-le")), "abcd efgh ijkl mnop")
        self.assertEqual(wincred.decode_blob(b"abcdefghijklmnop"), "abcdefghijklmnop")
        self.assertEqual(wincred.decode_blob(b""), "")

    def test_not_windows_returns_nothing(self):
        with mock.patch.object(wincred.os, "name", "posix"), mock.patch.object(wincred.sys, "platform", "linux"):
            self.assertIsNone(wincred.read_generic("Ghost-in-town"))

    def test_macos_keychain_reads_generic_password(self):
        fake = mock.Mock(returncode=0, stdout="abcd efgh ijkl mnop\n")
        with mock.patch.object(wincred.os, "name", "posix"), \
             mock.patch.object(wincred.sys, "platform", "darwin"), \
             mock.patch.object(wincred.subprocess, "run", return_value=fake) as run_mock:
            self.assertEqual(wincred.find_password(("Ghost-in-town",)), "abcdefghijklmnop")
            run_mock.assert_called_once()

    def test_find_password_tries_usual_names_and_strips_spaces(self):
        found = {"Ghost in town": "abcd efgh ijkl mnop"}
        with mock.patch.object(wincred, "read_generic", side_effect=lambda t: found.get(t)):
            self.assertEqual(wincred.find_password(), "abcdefghijklmnop")
        with mock.patch.object(wincred, "read_generic", return_value=None):
            self.assertEqual(wincred.find_password(), "")

    def test_password_source_order(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"GHOST_HOME": tmp}), \
             mock.patch.object(wincred, "find_password", return_value="fromwindows"):
            os.environ.pop("GHOST_MAIL_PASSWORD", None)
            cfg = app.load_config()
            self.assertEqual(app.password_source(cfg), ("fromwindows", "windows"))
            with mock.patch.dict(os.environ, {"GHOST_MAIL_PASSWORD": "fromenv"}):
                self.assertEqual(app.password_source(cfg), ("fromenv", "env"))
            cfg["mail"]["password"] = "fromconfig"
            self.assertEqual(app.password_source(cfg), ("fromconfig", "config"))
            # une configuration sans mot de passe dans le fichier est complète si Windows le fournit
            cfg["mail"]["password"] = ""
            cfg["identity"].update(full_name="J", email="j@x.fr")
            cfg["mail"]["username"] = "j@x.fr"
            self.assertTrue(app.is_configured(cfg))
            self.assertEqual(app.mail_settings_from(cfg).password, "fromwindows")


if __name__ == "__main__":
    unittest.main()
