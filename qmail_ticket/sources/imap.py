"""IMAP 通用邮件源（批量拉取邮件头 + 多渠道匹配 + 稳健解码）"""
from __future__ import annotations

import email
import imaplib
import re
from datetime import timedelta

from qmail_ticket.email_utils import decode_mime_str
from qmail_ticket.models import RawEmail
from qmail_ticket.sources.base import MailSource

_IMAP_MONTHS = (
    "Jan", "Feb", "Mar", "Apr", "May", "Jun",
    "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
)

# 覆盖 12306、携程、航司直发、同程、飞猪、航旅纵横、去哪儿等渠道
SUBJECT_KEYWORDS = (
    "网上购票系统",
    "铁路电子客票",
    "12306",
    "携程",
    "电子发票",
    "行程单",
    "电子客票",
    "报销凭证",
    "机票",
    "火车票",
)

SENDER_KEYWORDS = (
    "12306.cn",
    "ctrip.com",
    "trip.com",
    "qunar.com",
    "fliggy",
    "ly.com",
    "umetrip",
    "airchina",
    "csair",
    "ceair",
    "hnair",
    "sichuanair",
    "shenzhenair",
    "xiamenair",
    "juneyaoair",
    "ch.com",
)


def _format_imap_date(dt) -> str:
    """不依赖系统 locale 的 IMAP 日期格式化 (DD-Mon-YYYY)。"""
    return f"{dt.day:02d}-{_IMAP_MONTHS[dt.month - 1]}-{dt.year}"


def _parse_header_fields(raw_bytes: bytes) -> tuple[str, str]:
    """从 IMAP HEADER.FIELDS 字节中安全解码 (subject, sender)。"""
    try:
        msg = email.message_from_bytes(raw_bytes)
        subject = decode_mime_str(msg.get("Subject"))
        sender = decode_mime_str(msg.get("From"))
        return subject, sender
    except Exception:
        text = raw_bytes.decode("utf-8", errors="replace")
        m = re.search(r'^Subject:\s*(.+?)(?:\r?\n[^\t ]|\r?\n\r?\n|$)', text, re.DOTALL | re.IGNORECASE | re.MULTILINE)
        subj = decode_mime_str(m.group(1)) if m else ""
        return subj, ""


def _decode_subject(raw_bytes: bytes) -> str:
    """兼容旧函数名。"""
    subj, _ = _parse_header_fields(raw_bytes)
    return subj


def is_ticket_email(subject: str, sender: str = "") -> bool:
    """判断邮件主题或发件人是否命中电子票据候选规则。"""
    subj = subject or ""
    snd = (sender or "").lower()
    if any(k in subj for k in SUBJECT_KEYWORDS):
        return True
    if any(k in snd for k in SENDER_KEYWORDS):
        return True
    return False


def _extract_uid_from_fetch_meta(meta: bytes) -> bytes | None:
    m = re.search(rb'UID\s+(\d+)', meta)
    return m.group(1) if m else None


class ImapSource(MailSource):
    """IMAP 通用邮件源"""

    BATCH_SIZE = 50

    def __init__(self, email: str, code: str,
                 server: str = "imap.qq.com", port: int = 993,
                 timeout: int = 30):
        self._email = email
        self._code = code
        self._server = server
        self._port = port
        self._timeout = timeout
        self._conn = None
        self.last_stats: dict[str, int] = {
            "scanned_emails": 0,
            "matched_emails": 0,
        }

    def connect(self, **kwargs) -> None:
        self._conn = imaplib.IMAP4_SSL(self._server, self._port, timeout=self._timeout)
        self._conn.login(self._email, self._code)
        print(f"  登录成功: {self._email}")

    def search(self, start_date=None, end_date=None) -> list[RawEmail]:
        self._conn.select('INBOX', readonly=True)

        # 按邮件收件日期筛选
        criteria_parts = []
        if start_date:
            criteria_parts.append(f'SINCE {_format_imap_date(start_date)}')
        if end_date:
            criteria_parts.append(f'BEFORE {_format_imap_date(end_date + timedelta(days=1))}')
        criteria = ' '.join(criteria_parts) if criteria_parts else 'ALL'

        _, data = self._conn.uid('SEARCH', criteria)
        all_uids = data[0].split() if data and data[0] else []

        self.last_stats = {
            "scanned_emails": len(all_uids),
            "matched_emails": 0,
        }

        if not all_uids:
            return []

        print(f"  扫描 {len(all_uids)} 封邮件的主题与发件人...")
        matching: list[tuple[bytes, str, str]] = []

        # 批量拉取邮件头（每批 50 封），大幅提速并降低超时概率
        for i in range(0, len(all_uids), self.BATCH_SIZE):
            batch = all_uids[i:i + self.BATCH_SIZE]
            batch_headers = self._fetch_headers_batch(batch)
            for uid, subject, sender in batch_headers:
                if is_ticket_email(subject, sender):
                    matching.append((uid, subject, sender))

        # 只对匹配的邮件拉取完整正文
        results: list[RawEmail] = []
        for raw_uid, subject, sender in matching:
            full_bytes = self._fetch_rfc822(raw_uid)
            if full_bytes:
                results.append(RawEmail(
                    source='imap',
                    uid=raw_uid,
                    raw_bytes=full_bytes,
                    subject=subject,
                    sender=sender,
                ))

        self.last_stats["matched_emails"] = len(results)
        return results

    def _fetch_headers_batch(self, uids: list[bytes]) -> list[tuple[bytes, str, str]]:
        """批量拉取一组 UID 的 SUBJECT 和 FROM 头；失败时降级为逐封拉取。"""
        out: list[tuple[bytes, str, str]] = []
        uid_set = b','.join(uids)
        try:
            typ, hdr_data = self._conn.uid(
                'FETCH', uid_set, '(UID BODY.PEEK[HEADER.FIELDS (SUBJECT FROM)])'
            )
            if typ == 'OK' and hdr_data:
                for part in hdr_data:
                    if isinstance(part, tuple) and len(part) >= 2:
                        meta, raw_hdr = part[0], part[1]
                        uid = _extract_uid_from_fetch_meta(meta)
                        if uid and isinstance(raw_hdr, (bytes, bytearray)):
                            subj, snd = _parse_header_fields(bytes(raw_hdr))
                            out.append((uid, subj, snd))
                if out:
                    return out
        except Exception:
            pass

        # 降级：逐封拉取
        for raw_uid in uids:
            try:
                _, hdr_data = self._conn.uid(
                    'FETCH', raw_uid, '(BODY.PEEK[HEADER.FIELDS (SUBJECT FROM)])'
                )
                if not hdr_data:
                    continue
                for part in hdr_data:
                    if isinstance(part, tuple) and len(part) >= 2 and isinstance(part[1], (bytes, bytearray)):
                        subj, snd = _parse_header_fields(bytes(part[1]))
                        out.append((raw_uid, subj, snd))
                        break
            except Exception:
                continue
        return out

    def _fetch_rfc822(self, raw_uid: bytes) -> bytes | None:
        """安全拉取单封邮件完整 RFC822 内容。"""
        for _ in range(2):
            try:
                typ, fetch_data = self._conn.uid('FETCH', raw_uid, '(RFC822)')
                if typ == 'OK' and fetch_data:
                    for part in fetch_data:
                        if isinstance(part, tuple) and len(part) >= 2 and isinstance(part[1], (bytes, bytearray)):
                            return bytes(part[1])
            except Exception:
                continue
        return None

    def disconnect(self) -> None:
        if self._conn:
            try:
                self._conn.logout()
            except Exception:
                pass
            self._conn = None
