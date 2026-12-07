import tempfile
import unittest
from pathlib import Path

from ghost_in_town import contacts

HOME = """<html><body><a href="/aide">Aide</a> <a href="/legal/confidentialite">Politique de confidentialité</a>
<a href="https://exemple.fr/cookies">Cookies</a> contact : bonjour@exemple.fr <img src="logo@2x.png"></body></html>"""
PRIVACY = """<p>Pour exercer vos droits, écrivez à notre DPO : dpo [at] exemple.fr ou à privacy@groupe-exemple.com.</p>"""
RECORDS = [{"slug": "sonora", "name": "Sonora SA", "email": "privacy@sonora.com", "web": "https://www.sonora.com"},
           {"slug": "mdx", "name": "Modix SE", "email": "datenschutz@modix.de", "web": "modix.fr"},
           {"slug": "noemail", "name": "Sans email", "web": "https://x.fr"}]


def fake_get(pages):
    def get(url, timeout=10):
        if url not in pages:
            raise OSError("introuvable")
        return url, pages[url]
    return get


class ContactsTest(unittest.TestCase):
    def test_emails_and_links(self):
        self.assertEqual(contacts.emails_in(HOME), ["bonjour@exemple.fr"])
        self.assertEqual(contacts.emails_in(PRIVACY), ["dpo@exemple.fr", "privacy@groupe-exemple.com"])
        links = contacts.privacy_links("https://www.exemple.fr/", HOME)
        self.assertEqual(links[0], "https://www.exemple.fr/legal/confidentialite")
        self.assertEqual(links[-1], "https://exemple.fr/cookies")   # les cookies en dernier

    def test_best_email_prefers_company_domain_and_privacy_address(self):
        self.assertEqual(contacts.best_privacy_email(["bonjour@exemple.fr", "privacy@groupe-exemple.com",
                                                      "dpo@exemple.fr"], "exemple.fr"), "dpo@exemple.fr")
        self.assertIsNone(contacts.best_privacy_email(["bonjour@exemple.fr", "jobs@exemple.fr"], "exemple.fr"))

    def test_from_website_follows_privacy_page(self):
        get = fake_get({"https://www.exemple.fr/": HOME, "https://www.exemple.fr/legal/confidentialite": PRIVACY})
        self.assertEqual(contacts.from_website("exemple.fr", get), "dpo@exemple.fr")
        self.assertIsNone(contacts.from_website("absent.fr", get))

    def test_find_uses_datarequests_then_website(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "cache.json"
            get = fake_get({"https://www.exemple.fr/": HOME, "https://www.exemple.fr/legal/confidentialite": PRIVACY})
            found = contacts.find(["sonora.com", "modix.fr", "exemple.fr", "absent.fr"], cache,
                                  download=lambda: RECORDS, get=get)
            self.assertEqual(found["sonora.com"], ("privacy@sonora.com", "datarequests.org"))
            self.assertEqual(found["modix.fr"], ("datenschutz@modix.de", "datarequests.org"))
            self.assertEqual(found["exemple.fr"], ("dpo@exemple.fr", "site de l'entreprise"))
            self.assertNotIn("absent.fr", found)
            self.assertTrue(cache.exists())
            # deuxième passage : le cache évite de retélécharger la base
            again = contacts.find(["sonora.com"], cache, download=lambda: 1 / 0, get=get)
            self.assertEqual(again["sonora.com"][0], "privacy@sonora.com")


if __name__ == "__main__":
    unittest.main()
