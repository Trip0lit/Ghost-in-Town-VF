import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import date, timedelta
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from ghost_in_town import app, brokers as brokers_mod, db, engine, reports, web
from ghost_in_town.brokers import Broker
from ghost_in_town.mailer import Incoming

from test_engine import D0, ME, FakeMailer, brokers


class HistoryTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.mail = FakeMailer()
        self.sched = engine.Schedule(daily_limit=5)

    def run_on(self, day, bs):
        return engine.run(self.conn, self.mail, ME, bs, self.sched, today=day)

    def kinds(self):
        return [r["kind"] for r in self.conn.execute("SELECT kind FROM messages ORDER BY at, id")]

    def test_all_emails_are_recorded(self):
        bs = brokers(1)
        self.run_on(D0, bs)
        self.run_on(D0 + timedelta(35), bs)
        self.mail.inbox.append(Incoming("dpo@b0.com", "Re", D0 + timedelta(36), "", "", "Effacé", "<r1@b0>"))
        self.run_on(D0 + timedelta(37), bs)
        self.assertEqual(self.kinds(), ["request", "reminder", "reply"])

    def test_follow_up_replies_recorded_once(self):
        bs = brokers(1)
        self.run_on(D0, bs)
        self.mail.inbox.append(Incoming("dpo@b0.com", "Pièce d'identité ?", D0 + timedelta(2), "", "", "...", "<r1@b0>"))
        self.run_on(D0 + timedelta(2), bs)
        self.mail.inbox.append(Incoming("dpo@b0.com", "C'est fait", D0 + timedelta(9), "", "", "Supprimé", "<r2@b0>"))
        r = self.run_on(D0 + timedelta(9), bs)
        self.run_on(D0 + timedelta(10), bs)  # rien de neuf : pas de doublon
        self.assertEqual(self.kinds(), ["request", "reply", "reply"])
        self.assertEqual(len(r.replied), 1)

    def test_disabled_broker_gets_no_request_nor_reminder(self):
        bs = brokers(2)
        self.run_on(D0, bs)
        r = self.run_on(D0 + timedelta(35), bs[1:])  # b0 désactivé
        self.assertEqual(r.reminded, ["Broker 1"])

    def test_reply_counts_emails_vs_companies(self):
        bs = brokers(2)
        self.run_on(date(2026, 1, 5), bs)
        self.mail.inbox += [Incoming("dpo@b0.com", "Accusé", date(2026, 1, 6), "", "", "reçu", "<1@b0>"),
                            Incoming("dpo@b0.com", "Réponse", date(2026, 1, 9), "", "", "fait", "<2@b0>"),
                            Incoming("dpo@b1.com", "Réponse", date(2026, 1, 9), "", "", "fait", "<3@b1>")]
        self.run_on(date(2026, 1, 10), bs)
        r = reports.monthly(self.conn, "2026-01")
        self.assertEqual((r["replies_received"], r["brokers_replied"]), (3, 2))
        self.assertIn("Entreprises ayant répondu : 2 (3 email(s) reçu(s))", reports.as_text(r))

    def test_monthly_report(self):
        bs = brokers(2)
        self.run_on(date(2026, 1, 5), bs)
        self.mail.inbox.append(Incoming("dpo@b0.com", "Re", date(2026, 1, 20), "", "", "ok", "<x@b0>"))
        self.run_on(date(2026, 1, 21), bs)
        r = reports.monthly(self.conn, "2026-01")
        self.assertEqual((r["requests_sent"], r["replies_received"], r["brokers_replied"]), (2, 1, 1))
        self.assertEqual(len(r["todo_replies"]), 1)
        self.assertIn("janvier 2026", reports.as_text(r))
        self.assertIsNone(reports.due_monthly_report(self.conn, date(2026, 1, 31)))
        self.assertEqual(reports.due_monthly_report(self.conn, date(2026, 2, 1)), "2026-01")
        db.set_meta(self.conn, "last_monthly_report", "2026-01")
        self.assertIsNone(reports.due_monthly_report(self.conn, date(2026, 2, 15)))
        self.assertEqual(reports.previous_month(date(2026, 1, 3)), "2025-12")


class AppTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env = mock.patch.dict(os.environ, {"GHOST_HOME": self.tmp.name, "GHOST_MAIL_PASSWORD": ""})
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_config_roundtrip_with_special_characters(self):
        cfg = app.load_config()
        self.assertFalse(app.is_configured(cfg))
        cfg["identity"].update(full_name='Zoé "Z" L\\Hôpital', email="z@x.fr",
                               former_addresses=["1 rue A", "2 rue B"])
        cfg["mail"].update(username="z@x.fr", password="abcd efgh")
        app.save_config(cfg)
        again = app.load_config()
        self.assertEqual(again["identity"]["full_name"], 'Zoé "Z" L\\Hôpital')
        self.assertEqual(again["identity"]["former_addresses"], ["1 rue A", "2 rue B"])
        self.assertTrue(app.is_configured(again))

    def test_custom_brokers_and_enable(self):
        conn = db.connect(app.db_path())
        self.addCleanup(conn.close)
        cfg = app.load_config()
        n = len(app.all_brokers(conn, cfg))
        slug = app.add_custom_broker(conn, "Exemple SAS", "dpo@exemple.fr")
        self.assertEqual(len(app.all_brokers(conn, cfg)), n + 1)
        with self.assertRaises(ValueError):
            app.add_custom_broker(conn, "X", "pas-un-email")
        db.set_enabled(conn, [slug, "criteo"], False)
        slugs = {b.slug for b in app.enabled_brokers(conn, cfg)}
        self.assertNotIn(slug, slugs)
        self.assertNotIn("criteo", slugs)
        db.set_enabled(conn, ["criteo"], True)
        self.assertIn("criteo", {b.slug for b in app.enabled_brokers(conn, cfg)})

    def test_account_risk_brokers_disabled_by_default(self):
        conn = db.connect(app.db_path())
        self.addCleanup(conn.close)
        cfg = app.load_config()
        table = {b["slug"]: b for b in app.brokers_table(conn, cfg)}
        for slug in ("epicgames", "verizon-media", "miles-and-more", "sendinblue", "duckduckgo",
                     "united-internet-media", "trustpilot"):
            self.assertTrue(table[slug]["account_risk"], slug)
            self.assertFalse(table[slug]["enabled"], slug)
        for slug in ("criteo", "zoominfo", "amazinghiring"):
            self.assertFalse(table[slug]["account_risk"], slug)
            self.assertTrue(table[slug]["enabled"], slug)
        enabled = {b.slug for b in app.enabled_brokers(conn, cfg)}
        self.assertNotIn("epicgames", enabled)
        db.set_enabled(conn, ["epicgames"], True)  # choix explicite de l'utilisateur
        self.assertIn("epicgames", {b.slug for b in app.enabled_brokers(conn, cfg)})
        # une entreprise ajoutée par l'utilisateur n'est jamais signalée
        slug = app.add_custom_broker(conn, "Ma Boutique", "dpo@boutique.fr")
        self.assertIn(slug, {b.slug for b in app.enabled_brokers(conn, cfg)})

    def test_curated_french_brokers_are_included_and_enabled(self):
        conn = db.connect(app.db_path())
        self.addCleanup(conn.close)
        table = {b["slug"]: b for b in app.brokers_table(conn, app.load_config())}
        for slug, email in (("sirdata", "dpo@sirdata.fr"), ("mediapost-fr", "exercicedesdroits@mediaposte.fr"),
                            ("solocal", "dpo@solocal.com"), ("experian-fr", "dataprivacy@experian.com")):
            self.assertEqual(table[slug]["email"], email)
            self.assertEqual(table[slug]["source"], "curated")
            self.assertTrue(table[slug]["enabled"], slug)

    def test_dry_run_cycle_and_lock(self):
        cfg = app.load_config()
        cfg["identity"].update(full_name="Jeanne", email="j@x.fr")
        cfg["schedule"]["daily_limit"] = 3
        app.save_config(cfg)
        report, text = app.run_cycle(dry_run=True)
        self.assertEqual(len(report.sent), 3)
        self.assertEqual(len(list((Path(self.tmp.name) / "outbox").glob("*.eml"))), 3)
        with app.run_lock():
            with self.assertRaises(app.AlreadyRunning):
                app.run_cycle(dry_run=True)

    def test_real_run_refuses_without_config(self):
        with self.assertRaises(RuntimeError):
            app.run_cycle()


class InstallTest(unittest.TestCase):
    def test_install_windows_creates_launchers(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            (t / "Desktop").mkdir()
            env = {"GHOST_HOME": str(t / "app"), "APPDATA": str(t / "AppData"), "USERPROFILE": str(t)}
            ok = mock.Mock(returncode=0, stdout="", stderr="")
            with mock.patch.dict(os.environ, env), mock.patch.object(app, "_is_windows", return_value=True), \
                 mock.patch.object(app, "desktop_dir", return_value=t / "Desktop"), \
                 mock.patch.object(app.subprocess, "run", return_value=ok) as run:
                lines = app.install_windows("13:17")
            self.assertEqual(len(lines), 3)
            shortcut = (t / "Desktop" / "Ghost-in-town.bat").read_text(encoding="utf-8")
            self.assertIn("-m ghost_in_town ui", shortcut)
            self.assertIn("chcp 65001", shortcut)
            startup = t / "AppData/Microsoft/Windows/Start Menu/Programs/Startup/Ghost-in-town (cycle).bat"
            self.assertIn("run --log", startup.read_text(encoding="utf-8"))
            args = run.call_args[0][0]
            self.assertEqual(args[:2], ["schtasks", "/Create"])
            self.assertIn("13:17", args)


class DesktopTest(unittest.TestCase):
    def test_onedrive_desktop_is_found(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "OneDrive" / "Bureau").mkdir(parents=True)
            with mock.patch.dict(os.environ, {"USERPROFILE": tmp}), \
                 mock.patch.dict("sys.modules", {"winreg": None}):
                self.assertEqual(app.desktop_dir(), Path(tmp) / "OneDrive" / "Bureau")


class WebTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.env = mock.patch.dict(os.environ, {"GHOST_HOME": cls.tmp.name, "GHOST_MAIL_PASSWORD": ""})
        cls.env.start()
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
        cls.port = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.env.stop()
        cls.tmp.cleanup()

    def call(self, path, body=None, token=True, host=None):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}",
                                     data=None if body is None else json.dumps(body).encode())
        if token:
            req.add_header("X-Ghost-Token", web.TOKEN)
        if host:
            req.add_header("Host", host)
        if body is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def test_page_contains_token(self):
        code, html = self.call("/", token=False)
        self.assertEqual(code, 200)
        self.assertIn(web.TOKEN.encode(), html)

    def test_api_requires_token_and_local_host(self):
        self.assertEqual(self.call("/api/state", token=False)[0], 403)
        self.assertEqual(self.call("/api/state", host="evil.example:80")[0], 403)
        self.assertEqual(self.call("/", host=f"evil.example:{self.port}", token=False)[0], 403)

    def test_security_headers_and_invalid_body(self):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/")
        with urllib.request.urlopen(req) as resp:
            self.assertEqual(resp.headers.get("X-Frame-Options"), "DENY")
            self.assertIn("frame-ancestors 'none'", resp.headers.get("Content-Security-Policy") or "")
        # JSON non-objet refusé (400)
        req2 = urllib.request.Request(f"http://127.0.0.1:{self.port}/api/brokers/add",
                                      data=b"[]",
                                      headers={"X-Ghost-Token": web.TOKEN, "Content-Type": "application/json"})
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req2)
        self.assertEqual(ctx.exception.code, 400)
        ctx.exception.close()

    def test_endpoints(self):
        code, data = self.call("/api/state")
        state = json.loads(data)
        self.assertEqual(code, 200)
        self.assertFalse(state["configured"])
        code, data = self.call("/api/settings", {"identity": {"full_name": "Jeanne T", "email": "j@x.fr"},
                                                 "mail": {"username": "j@x.fr", "password": "abcd efgh ijkl"},
                                                 "schedule": {"daily_limit": "2"}})
        self.assertTrue(json.loads(data)["configured"])
        self.assertEqual(app.load_config()["mail"]["password"], "abcdefghijkl")
        settings = json.loads(self.call("/api/settings")[1])
        self.assertTrue(settings["mail"]["has_password"])
        self.assertNotIn("password", settings["mail"])
        self.assertEqual(self.call("/api/settings", {"schedule": {"renew_after_days": 5}})[0], 400)

        brokers_ = json.loads(self.call("/api/brokers")[1])["brokers"]
        self.assertGreater(len(brokers_), 100)
        self.call("/api/brokers/enable", {"slugs": ["criteo"], "enabled": False})
        b = {x["slug"]: x for x in json.loads(self.call("/api/brokers")[1])["brokers"]}
        self.assertFalse(b["criteo"]["enabled"])
        self.assertEqual(self.call("/api/brokers/add", {"name": "Moi SAS", "email": "dpo@moi.fr"})[0], 200)
        self.assertEqual(self.call("/api/brokers/add", {"name": "X", "email": "nope"})[0], 400)

        # un vrai passage avec un faux serveur mail
        with mock.patch.object(app, "SmtpImapMailer", lambda s: FakeMailer()):
            web._start_run(False)
            for _ in range(100):
                if not web.RUN.running:
                    break
                threading.Event().wait(0.05)
        self.assertTrue(web.RUN.ok, web.RUN.output)
        allreqs = json.loads(self.call("/api/requests")[1])["requests"]
        reqs = [r for r in allreqs if r["status"]]           # demandes email
        self.assertEqual(len(reqs), 2)
        self.assertEqual(len(allreqs) - 2, len(brokers_mod.load_manual()))  # + démarches manuelles actives
        self.assertEqual(reqs[0]["slug"] if reqs[0]["slug"] == "perso-moi-sas" else reqs[1]["slug"], "perso-moi-sas")
        thread = json.loads(self.call("/api/thread?slug=perso-moi-sas")[1])
        self.assertEqual(thread["messages"][0]["kind"], "request")
        ref = thread["rounds"][0]["reference"]
        self.assertEqual(self.call("/api/mark", {"reference": ref, "status": "done", "note": "ok"})[0], 200)
        months = json.loads(self.call("/api/reports")[1])["months"]
        rep = json.loads(self.call(f"/api/report?month={months[0]['key']}")[1])
        self.assertEqual(rep["requests_sent"], 2)
        self.assertEqual(len(rep["confirmed"]), 1)


if __name__ == "__main__":
    unittest.main()
