"""
Minimal IMAP client for reading NVIDIA's login verification emails.

Written for Gmail: it finds the Trash and Spam folders by their IMAP
attributes (\\Trash, \\Junk). IMAP handles one command at a time, so don't
run several calls on one client concurrently.
"""

import email
import email.utils
from email.header import decode_header
from email.message import Message
from typing import TypedDict

import aioimaplib

from errors import PortalError
from logger import get_logger

_logger = get_logger(__name__)


class MailData(TypedDict):
    eid: str
    mailbox: str
    subject: str
    sender: str
    recipients: list[str]
    time: float  # Unix timestamp from the Date header; 0.0 if missing
    body: str  # the text/plain parts


class GmailClient:
    def __init__(self, host: str, port: int, username: str, password: str) -> None:
        self._host = host
        self._port = port
        self._username = username
        self._password = password

        self._imap_client: aioimaplib.IMAP4 | None = None
        self._trash_mailbox: str | None = None
        self._junk_mailbox: str | None = None

    async def connect(self) -> None:
        """Connect and log in unless already connected. Every other method calls this."""
        if self._imap_client is not None and await self._is_connected():
            return
        if self._port == 993:
            self._imap_client = aioimaplib.IMAP4_SSL(self._host)
        else:
            self._imap_client = aioimaplib.IMAP4(self._host, self._port)
        await self._imap_client.wait_hello_from_server()
        await self._imap_client.login(self._username, self._password)

        if self._trash_mailbox is None:
            await self._find_special_mailboxes()
        _logger.info(f"Logged in to IMAP server '{self._host}:{self._port}'")

    async def _find_special_mailboxes(self) -> None:
        """Find the Trash and Junk folders from LIST lines like `(\\HasNoChildren \\Trash) "/" "[Gmail]/Trash"`."""
        _, lines = await self._imap_client.list('""', "*")
        attributes_by_mailbox = {}
        for line in (raw.decode("utf-8") for raw in lines):
            name = line.split(" ")[-1].strip('"')
            flags = line.split('"/"')[0].strip(" ").lstrip("(").rstrip(")").split(" ")
            attributes_by_mailbox[name] = {flag.lstrip("\\").lower() for flag in flags}

        self._trash_mailbox = next(
            n for n, a in attributes_by_mailbox.items() if "trash" in a
        )
        self._junk_mailbox = next(
            n for n, a in attributes_by_mailbox.items() if "junk" in a
        )

    async def _is_connected(self) -> bool:
        try:
            await self._imap_client.select("inbox")
            return True
        except Exception:
            return False

    async def search_for(
        self, sender: str, unseen: bool = True
    ) -> list[tuple[str, bytes]]:
        """(mailbox, message id) of mails from `sender` in the inbox and spam folder."""
        await self.connect()
        criteria = ("FROM", sender, "UNSEEN") if unseen else ("FROM", sender)
        found = []
        for mailbox in ["INBOX", self._junk_mailbox]:
            await self._imap_client.select(mailbox)
            _, data = await self._imap_client.search(*criteria)
            found += [(mailbox, eid) for eid in data[0].split()]
        return found

    async def delete_mail(self, eid: str | bytes, mailbox: str = "INBOX") -> None:
        """Move a mail to the Trash."""
        await self.connect()
        await self._imap_client.select(mailbox)
        await self._imap_client.copy(eid, self._trash_mailbox)
        await self._imap_client.store(eid, "+FLAGS", "\\Deleted")
        await self._imap_client.expunge()
        _logger.info(f"Email {eid} trashed from {mailbox}.")

    async def get_mail(self, eid: str | bytes, mailbox: str = "INBOX") -> MailData:
        await self.connect()
        await self._imap_client.select(mailbox)

        eid = eid.decode() if isinstance(eid, bytes) else eid
        status, msg_data = await self._imap_client.fetch(eid, "(RFC822)")
        if status != "OK":
            raise PortalError(f"Cannot fetch email {eid} from {mailbox}")

        msg = email.message_from_bytes(msg_data[1])
        return {
            "eid": eid,
            "mailbox": mailbox,
            "subject": _decode(msg.get("Subject", "")),
            "sender": _decode(msg.get("From", "")),
            "recipients": [
                addr for _, addr in email.utils.getaddresses(msg.get_all("To", []))
            ],
            "time": _timestamp(msg.get("Date")),
            "body": _plain_text_body(msg).strip(),
        }


def _decode(header_value: str) -> str:
    """The first part of an encoded header (=?utf-8?...?=) as text."""
    raw, encoding = decode_header(header_value)[0]
    if isinstance(raw, bytes):
        return raw.decode(encoding or "utf-8", errors="replace")
    return raw or ""


def _timestamp(date_header: str | None) -> float:
    if not date_header:
        return 0.0
    try:
        return email.utils.parsedate_to_datetime(date_header).timestamp()
    except (TypeError, ValueError):
        return 0.0


def _plain_text_body(msg: Message) -> str:
    """The message's text/plain parts (skipping attachments) joined together."""
    if msg.is_multipart():
        parts = [
            part
            for part in msg.walk()
            if part.get_content_type() == "text/plain"
            and "attachment" not in str(part.get("Content-Disposition"))
        ]
    else:
        parts = [msg]

    body = ""
    for part in parts:
        try:
            body += part.get_payload(decode=True).decode(
                part.get_content_charset() or "utf-8", errors="replace"
            )
        except (AttributeError, LookupError):  # no payload, or unknown charset
            continue
    return body
