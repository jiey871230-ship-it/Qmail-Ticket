"""Foxmail 本地邮件源（修复未解码 Subject 与硬编码 Base64 漏检问题）"""
from __future__ import annotations

import email
import glob
import os
import re
from datetime import datetime
from email.utils import parsedate_to_datetime

from qmail_ticket.email_utils import decode_mime_str
from qmail_ticket.models import RawEmail
from qmail_ticket.sources.base import MailSource
from qmail_ticket.sources.imap import is_ticket_email

FOXMAIL_PROFILES = os.path.expanduser(
    "~/Library/Containers/com.tencent.Foxmail/Data/Library/Foxmail/Profiles"
)


def _parse_email_date(head_bytes: bytes) -> datetime | None:
    """从邮件文件头部解析 Date 字段。"""
    try:
        msg = email.message_from_bytes(head_bytes)
        date_hdr = msg.get("Date")
        if date_hdr:
            dt = parsedate_to_datetime(date_hdr)
            return dt.replace(tzinfo=None) if dt else None
    except Exception:
        pass

    head = head_bytes.decode('utf-8', errors='replace')
    m = re.search(r'^Date:\s*(.+)$', head, re.MULTILINE | re.IGNORECASE)
    if not m:
        return None
    s = re.sub(r'\s*\([^)]*\)\s*$', '', m.group(1).strip().rstrip('\r'))
    for fmt in ('%a, %d %b %Y %H:%M:%S %z', '%d %b %Y %H:%M:%S %z',
                '%a, %d %b %Y %H:%M:%S', '%d %b %Y %H:%M:%S'):
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=None)
        except ValueError:
            continue
    return None


class FoxmailSource(MailSource):
    """Foxmail 本地邮件源"""

    def __init__(self):
        self.last_stats: dict[str, int] = {
            "scanned_emails": 0,
            "matched_emails": 0,
        }

    def connect(self, **kwargs) -> None:
        pass

    def search(self, start_date=None, end_date=None) -> list[RawEmail]:
        results: list[RawEmail] = []
        scanned = 0

        for profile_dir in glob.glob(os.path.join(FOXMAIL_PROFILES, "*")):
            mail_root = os.path.join(profile_dir, "Mail")
            if not os.path.isdir(mail_root):
                continue

            for dirpath, _, filenames in os.walk(mail_root):
                for fn in filenames:
                    if not fn.lower().endswith('.mail'):
                        continue
                    scanned += 1
                    filepath = os.path.join(dirpath, fn)
                    try:
                        with open(filepath, 'rb') as f:
                            head_bytes = f.read(8192)
                        if start_date or end_date:
                            dt = _parse_email_date(head_bytes)
                            if dt is not None:
                                if start_date and dt < start_date:
                                    continue
                                if end_date and dt > end_date:
                                    continue

                        hdr_msg = email.message_from_bytes(head_bytes)
                        subject = decode_mime_str(hdr_msg.get("Subject"))
                        sender = decode_mime_str(hdr_msg.get("From"))

                        if not is_ticket_email(subject, sender):
                            continue

                        with open(filepath, 'rb') as f:
                            raw_bytes = f.read()
                        results.append(RawEmail(
                            source='foxmail',
                            uid=None,
                            raw_bytes=raw_bytes,
                            subject=subject,
                            sender=sender,
                        ))
                    except Exception:
                        continue

        self.last_stats = {
            "scanned_emails": scanned,
            "matched_emails": len(results),
        }
        return results

    def disconnect(self) -> None:
        pass
