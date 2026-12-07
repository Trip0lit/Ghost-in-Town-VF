"""Contrôle anti-fuite (leak check) : empêche de commiter des chemins locaux, emails personnels ou clés API."""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

TEXT_GLOBS = (
    "README.md",
    "pyproject.toml",
    "config.example.toml",
    "ghost_in_town/*.py",
    "ghost_in_town/web/*",
    "tests/*.py",
    ".github/workflows/*.yml",
)

LOCAL_PATH_RE = re.compile(
    r"(?:[A-Za-z]:\\Users\\[^\s\"'<>`]+|/Users/[A-Za-z0-9._-]+/|/home/[A-Za-z0-9._-]+/)",
)
PERSONAL_EMAIL_RE = re.compile(
    r"\b[A-Za-z0-9._%+-]+@(?:gmail|googlemail|outlook|hotmail|live|yahoo|icloud|me|orange|wanadoo|free|sfr|laposte|proton|protonmail)\.[a-z]{2,}\b",
    re.I,
)
ALLOWED_PLACEHOLDER_EMAILS = {
    "votre@gmail.com",
    "votre.adresse@gmail.com",
    "vous@gmail.com",
    "adresse@gmail.com",
    "prenom.nom@gmail.com",
    "alice@gmail.com",
    "bob@gmail.com",
    "test@gmail.com",
    "me@gmail.com",
    "moi@gmail.com",
    "ami@gmail.com",
    "lea@gmail.com",
    "other-thread@gmail.com",
    "mailer-daemon@googlemail.com",
    "dsn-1@googlemail.com",
    "dsn-late@googlemail.com",
    "u@gmail.com",
}
SECRET_TOKEN_RE = re.compile(
    r"\b(?:AIza[0-9A-Za-z_-]{30,}|sk-[A-Za-z0-9]{20,}|ghp_[A-Za-z0-9]{30,}|gho_[A-Za-z0-9]{30,}|xox[baprs]-[A-Za-z0-9-]{20,})\b"
)


class LeakCheckTest(unittest.TestCase):
    def _files(self) -> list[Path]:
        out: list[Path] = []
        for pattern in TEXT_GLOBS:
            out.extend(sorted(ROOT.glob(pattern)))
        return [p for p in out if p.is_file() and p.name != "test_leak_check.py"]

    def test_no_personal_paths_emails_or_secrets_in_source(self):
        leaks: list[str] = []
        for path in self._files():
            rel = path.relative_to(ROOT).as_posix()
            text = path.read_text(encoding="utf-8", errors="replace")
            for m in LOCAL_PATH_RE.finditer(text):
                val = m.group(0)
                if any(ok in val.lower() for ok in ("votre", "example", "user", "runner", "alice")):
                    continue
                leaks.append(f"{rel}: chemin local suspect '{val}'")
            for m in PERSONAL_EMAIL_RE.finditer(text):
                addr = m.group(0).lower()
                if addr not in ALLOWED_PLACEHOLDER_EMAILS:
                    leaks.append(f"{rel}: email personnel suspect '{addr}'")
            for m in SECRET_TOKEN_RE.finditer(text):
                leaks.append(f"{rel}: secret/clé API suspecte '{m.group(0)[:10]}...'")
        self.assertEqual(leaks, [], "\n".join(leaks))

    def test_sensitive_runtime_files_are_gitignored(self):
        gi = (ROOT / ".gitignore").read_text(encoding="utf-8")
        for expected in ("config.toml", "*.db", "mes_preferences_boite.json"):
            self.assertIn(expected, gi)


if __name__ == "__main__":
    unittest.main()
