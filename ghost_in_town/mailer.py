"""Envoi (SMTP) et lecture des réponses (IMAP)."""

from __future__ import annotations

import email
import email.policy
import imaplib
import random
import re
import smtplib
import ssl
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid, parseaddr
from pathlib import Path

from .textutil import readable

IMAP_TIMEOUT = 30
_IMAP_MONTHS = ("", "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
BOUNCE_SUBJECT_RE = re.compile(
    r"delivery status notification|undeliverable|undelivered mail|mail delivery failed|"
    r"returned mail|failure notice|address not found|échec de la remise|non remis|message not delivered",
    re.I,
)
DSN_RECIPIENT_RE = re.compile(r"(?:final|original)-recipient\s*:\s*[^;\r\n]*;\s*([^\s<>\"',;]+@[^\s<>\"',;]+)", re.I)


def _imap_quote(name: str) -> str:
    escaped = str(name).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


@dataclass
class Incoming:
    sender: str          # adresse email de l'expéditeur
    subject: str
    received: date
    in_reply_to: str
    references: str
    text: str
    message_id: str = ""
    folder: str = ""     # dossier IMAP où le message a été lu
    uid: str = ""        # identifiant IMAP du message dans ce dossier
    has_list_unsubscribe: bool = False
    is_dsn: bool = False
    failed_recipients: tuple[str, ...] = ()
    original_subject: str = ""
    original_message_id: str = ""


@dataclass
class MailSettings:
    from_addr: str
    from_name: str
    smtp_host: str
    smtp_port: int
    imap_host: str
    imap_port: int
    username: str
    password: str
    folders: tuple[str, ...] = ("INBOX",)


def build_message(s: MailSettings, to: str, subject: str, body: str,
                  in_reply_to: str | None = None) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = formataddr((s.from_name, s.from_addr))
    msg["To"] = to
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=s.from_addr.rsplit("@", 1)[-1])
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = in_reply_to
    msg.set_content(body)
    return msg


def _text_of(msg) -> str:
    part = msg.get_body(preferencelist=("plain", "html"))
    if part is None:
        return ""
    try:
        content = part.get_content()
    except (LookupError, UnicodeDecodeError):
        raw = part.get_payload(decode=True)
        content = (raw or b"").decode("utf-8", "replace")
    # certains emails n'ont qu'une version HTML (ou une « version texte » qui contient du HTML)
    return readable(content)


class SmtpImapMailer:
    def __init__(self, settings: MailSettings, send_delay: tuple[float, float] = (0.0, 0.0)):
        self.s = settings
        self.send_delay = send_delay
        self._smtp = None
        self._sent_in_session = 0

    def _open_smtp(self, timeout: int = 60):
        ctx = ssl.create_default_context()
        if self.s.smtp_port == 465:
            server = smtplib.SMTP_SSL(self.s.smtp_host, self.s.smtp_port, local_hostname="localhost",
                                      context=ctx, timeout=timeout)
        else:
            server = smtplib.SMTP(self.s.smtp_host, self.s.smtp_port, local_hostname="localhost",
                                  timeout=timeout)
            server.starttls(context=ctx)
        server.login(self.s.username, self.s.password)
        return server

    @contextmanager
    def smtp_session(self):
        """Réutilise une seule connexion SMTP pendant un cycle d'envoi."""
        self._sent_in_session = 0
        try:
            yield
        finally:
            if self._smtp is not None:
                try:
                    self._smtp.quit()
                except Exception:
                    pass
                self._smtp = None
                self._sent_in_session = 0

    def send(self, to, subject, body, in_reply_to=None) -> str:
        msg = build_message(self.s, to, subject, body, in_reply_to)
        lo, hi = self.send_delay
        if self._sent_in_session > 0 and hi > 0:
            time.sleep(random.uniform(lo, hi))
        if self._smtp is not None:
            try:
                self._smtp.send_message(msg)
                self._sent_in_session += 1
                return msg["Message-ID"]
            except smtplib.SMTPRecipientsRefused:
                try:
                    self._smtp.rset()
                except Exception:
                    try:
                        self._smtp.close()
                    except Exception:
                        pass
                    self._smtp = None
                raise
            except smtplib.SMTPException:
                try:
                    self._smtp.close()
                except Exception:
                    pass
                self._smtp = None
        server = self._open_smtp(timeout=60)
        try:
            server.send_message(msg)
            self._sent_in_session += 1
        except smtplib.SMTPRecipientsRefused:
            if self.send_delay[1] > 0:
                try:
                    server.rset()
                    self._smtp = server
                except Exception:
                    try:
                        server.close()
                    except Exception:
                        pass
            else:
                try:
                    server.quit()
                except Exception:
                    pass
            raise
        except Exception:
            try:
                server.close()
            except Exception:
                pass
            raise
        if self.send_delay[1] > 0:
            self._smtp = server
        else:
            try:
                server.quit()
            except Exception:
                pass
        return msg["Message-ID"]

    def test_connection(self) -> None:
        """Vérifie les identifiants SMTP et IMAP sans rien envoyer (lève une exception sinon)."""
        with self._open_smtp(timeout=30):
            pass
        with imaplib.IMAP4_SSL(self.s.imap_host, self.s.imap_port, timeout=IMAP_TIMEOUT) as imap:
            imap.login(self.s.username, self.s.password)

    def fetch_since(self, since: date, is_candidate=None) -> list[Incoming]:
        """Lit les en-têtes puis télécharge le contenu des seuls messages candidats."""
        out: list[Incoming] = []
        crit = f"{since.day:02d}-{_IMAP_MONTHS[since.month]}-{since.year:04d}"  # indépendant de la locale OS
        with imaplib.IMAP4_SSL(self.s.imap_host, self.s.imap_port, timeout=IMAP_TIMEOUT) as imap:
            imap.login(self.s.username, self.s.password)
            for folder in self.s.folders:
                if imap.select(_imap_quote(folder), readonly=True)[0] != "OK":
                    continue
                _, data = imap.uid("SEARCH", None, "SINCE", crit)
                uids = data[0].split() if data and data[0] else []
                for i in range(0, len(uids), 200):
                    chunk = b",".join(uids[i:i + 200])
                    _, parts = imap.uid("FETCH", chunk, "(UID BODY.PEEK[HEADER])")
                    for idx, p in enumerate(parts or []):
                        if not isinstance(p, tuple):
                            continue
                        head = parse_incoming(p[1])
                        if is_candidate and not is_candidate(head):
                            continue
                        found = re.search(rb"UID (\d+)", p[0])
                        if not found and idx + 1 < len(parts) and isinstance(parts[idx + 1], bytes):
                            found = re.search(rb"UID (\d+)", parts[idx + 1])
                        if not found:
                            continue
                        uid = found.group(1)
                        _, full = imap.uid("FETCH", uid, "(BODY.PEEK[])")
                        raw = next((f[1] for f in (full or []) if isinstance(f, tuple)), None)
                        if raw:
                            msg = parse_incoming(raw)
                            msg.folder, msg.uid = folder, uid.decode()
                            out.append(msg)
        return out

    def file_messages(self, items: list[tuple[str, str]], label: str) -> int:
        """Déplace des messages (dossier, uid) dans le dossier/libellé `label`.

        Avec Gmail, déplacer depuis la boîte de réception revient à archiver le message avec
        ce libellé : rien n'est supprimé. Renvoie le nombre de messages déplacés.
        """
        by_folder: dict[str, list[str]] = {}
        for folder, uid in items:
            if folder and uid and folder != label:
                by_folder.setdefault(folder, []).append(uid)
        if not by_folder:
            return 0
        moved = 0
        qlabel = _imap_quote(label)
        with imaplib.IMAP4_SSL(self.s.imap_host, self.s.imap_port, timeout=IMAP_TIMEOUT) as imap:
            imap.login(self.s.username, self.s.password)
            imap.create(qlabel)  # « NO » s'il existe déjà : sans importance
            can_move = "MOVE" in imap.capabilities  # Gmail le gère ; sinon copie + suppression
            for folder, uids in by_folder.items():
                if imap.select(_imap_quote(folder))[0] != "OK":
                    continue
                uid_set = ",".join(uids)
                if can_move:
                    ok = imap.uid("MOVE", uid_set, qlabel)[0] == "OK"
                else:
                    ok = imap.uid("COPY", uid_set, qlabel)[0] == "OK"
                    if ok:
                        imap.uid("STORE", uid_set, "+FLAGS", "(\\Deleted)")
                        imap.expunge()
                if ok:
                    moved += len(uids)
        return moved


def _extract_dsn(msg) -> tuple[bool, tuple[str, ...], str, str]:
    """Extrait les métadonnées d'un rapport de non-remise (DSN multipart/report, Gmail, Outlook…)."""
    is_dsn = (msg.get_content_type() == "multipart/report"
              and (msg.get_param("report-type") or "").lower() == "delivery-status")
    failed: list[str] = []
    orig_subject, orig_mid = "", ""
    for part in msg.walk():
        ctype = part.get_content_type()
        if ctype == "message/delivery-status":
            is_dsn = True
            payload = part.get_payload()
            raw_blocks = payload if isinstance(payload, list) else [payload]
            for blk in raw_blocks:
                blob = blk.as_string() if hasattr(blk, "as_string") else str(blk or "")
                for addr in DSN_RECIPIENT_RE.findall(blob):
                    a = addr.strip().lower()
                    if a and a not in failed:
                        failed.append(a)
        elif ctype in ("message/rfc822", "text/rfc822-headers"):
            inner = part.get_payload()
            if isinstance(inner, list) and inner:
                inner = inner[0]
            if isinstance(inner, str):
                inner = email.message_from_string(inner, policy=email.policy.default)
            elif isinstance(inner, bytes):
                inner = email.message_from_bytes(inner, policy=email.policy.default)
            if hasattr(inner, "get"):
                for hdr in ("To", "X-Failed-Recipients"):
                    _, addr = parseaddr(str(inner.get(hdr, "")))
                    if addr and addr.lower() not in failed:
                        failed.append(addr.lower())
                orig_subject = orig_subject or str(inner.get("Subject", ""))
                orig_mid = orig_mid or str(inner.get("Message-ID", "")).strip()
    x_failed = str(msg.get("X-Failed-Recipients", ""))
    for addr in re.findall(r"[^\s<>\"',;]+@[^\s<>\"',;]+", x_failed):
        if addr.lower() not in failed:
            failed.append(addr.lower())
    if x_failed or BOUNCE_SUBJECT_RE.search(str(msg.get("Subject", ""))):
        is_dsn = True
    return is_dsn, tuple(failed), orig_subject, orig_mid


def parse_incoming(raw: bytes) -> Incoming:
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    try:
        dt = email.utils.parsedate_to_datetime(msg["Date"])
        received = (dt.astimezone() if dt.tzinfo is not None else dt).date()
    except (TypeError, ValueError, IndexError, OverflowError):
        received = date.today()
    is_dsn, failed, orig_subject, orig_mid = _extract_dsn(msg)
    return Incoming(
        sender=parseaddr(str(msg.get("From", "")))[1].lower(),
        subject=str(msg.get("Subject", "")),
        received=received,
        in_reply_to=str(msg.get("In-Reply-To", "")),
        references=str(msg.get("References", "")),
        text=_text_of(msg),
        message_id=str(msg.get("Message-ID", "")).strip(),
        has_list_unsubscribe=bool(msg.get("List-Unsubscribe")),
        is_dsn=is_dsn,
        failed_recipients=failed,
        original_subject=orig_subject,
        original_message_id=orig_mid,
    )


class DryRunMailer:
    """N'envoie rien : écrit les emails dans un dossier pour relecture."""

    def __init__(self, settings: MailSettings, outbox: Path):
        self.s = settings
        self.outbox = outbox

    def send(self, to, subject, body, in_reply_to=None) -> str:
        msg = build_message(self.s, to, subject, body, in_reply_to)
        self.outbox.mkdir(parents=True, exist_ok=True)
        n = len(list(self.outbox.glob("*.eml"))) + 1
        (self.outbox / f"{n:04d}-{to.replace('@', '_at_')}.eml").write_bytes(bytes(msg))
        return msg["Message-ID"]

    def fetch_since(self, since: date, is_candidate=None) -> list[Incoming]:
        return []

    def file_messages(self, items, label) -> int:
        return 0
