"""解析器工厂与统一后处理（去重 + 防重名文件命名）"""
from __future__ import annotations

import os
import re

from qmail_ticket.models import RawEmail, Ticket
from qmail_ticket.parsers.base import TicketParser
from qmail_ticket.parsers.ctrip import CtripParser
from qmail_ticket.parsers.train_12306 import Train12306Parser
from qmail_ticket.parsers.universal import UniversalTicketParser

PARSERS: list[TicketParser] = [
    Train12306Parser(),
    CtripParser(),
    UniversalTicketParser(),
]


def get_parser(raw_email: RawEmail) -> TicketParser | None:
    """根据邮件主题和发件人匹配解析器。"""
    for p in PARSERS:
        if p.can_parse(raw_email):
            return p
    return None


def _sanitize_filename(name: str) -> str:
    return re.sub(r'[\\/:*?"<>|\r\n]+', '-', name).strip(' .')


def deduplicate_and_assign_names(
    items: list[tuple[bytes, str, list[Ticket]]],
) -> list[tuple[bytes, str, list[Ticket]]]:
    """对解析结果进行去重，并分配不重复的 pdf_name 与 ticket.file_stem。

    去重优先级：
    1. 非空 invoice_no（发票号码 / 电子客票号）
    2. 完整票据指纹 (ticket_type, travel_date, carrier, route, amount, item)
    """
    seen_invoices: set[str] = set()
    seen_fingerprints: set[tuple] = set()
    used_stems: set[str] = set()
    deduped: list[tuple[bytes, str, list[Ticket]]] = []

    for pdf_bytes, pdf_name, tickets in items:
        kept_tickets: list[Ticket] = []
        for t in tickets:
            if t.invoice_no:
                if t.invoice_no in seen_invoices:
                    continue
                seen_invoices.add(t.invoice_no)
            elif t.status == "ok" and t.travel_date and t.route:
                fp = (t.ticket_type, t.travel_date, t.carrier, t.route, round(t.amount, 2), t.item)
                if fp in seen_fingerprints:
                    continue
                seen_fingerprints.add(fp)
            kept_tickets.append(t)

        if not kept_tickets:
            continue

        t0 = kept_tickets[0]
        base_stem = _sanitize_filename(os.path.splitext(pdf_name)[0]) or "ticket"
        stem = base_stem
        if stem in used_stems and t0.carrier and t0.carrier not in ("航班", "待核对"):
            cand = _sanitize_filename(f"{base_stem}-{t0.carrier}")
            if cand not in used_stems:
                stem = cand
        counter = 2
        while stem in used_stems:
            stem = f"{base_stem}-{counter}"
            counter += 1
        used_stems.add(stem)

        for t in kept_tickets:
            t.file_stem = stem
        deduped.append((pdf_bytes, f"{stem}.pdf", kept_tickets))

    return deduped
