"""通用电子票据解析器（兼容航司直发、同程、飞猪、航旅纵横、去哪儿等渠道）"""
from __future__ import annotations

import email.policy
import os
import re
from email import message_from_bytes

from qmail_ticket.email_utils import extract_email_attachments
from qmail_ticket.models import RawEmail, Ticket
from qmail_ticket.parsers.base import TicketParser
from qmail_ticket.parsers.ctrip import parse_air_pdf
from qmail_ticket.parsers.train_12306 import parse_train_pdf
from qmail_ticket.parsers.xbrl import (
    extract_from_ofd,
    extract_xbrl_from_pdf,
    parse_xbrl_xml,
)
from qmail_ticket.pdf_utils import pdf_to_text

_TICKET_HINTS = (
    "电子发票", "行程单", "电子客票", "报销凭证", "机票", "火车票", "铁路", "航空", "客票",
)


class UniversalTicketParser(TicketParser):
    """通用电子票据兜底解析器"""

    def can_parse(self, raw_email: RawEmail) -> bool:
        subj = raw_email.subject or ""
        return any(k in subj for k in _TICKET_HINTS)

    def parse(self, raw_email: RawEmail) -> list[tuple[bytes, str, list[Ticket]]]:
        msg = message_from_bytes(raw_email.raw_bytes, policy=email.policy.default)
        bundle = extract_email_attachments(msg)
        if not bundle.pdfs:
            return []

        ofd_by_stem = {
            os.path.splitext(os.path.basename(fn))[0].lower(): data
            for fn, data in bundle.ofds
        }
        xml_by_stem = {
            os.path.splitext(os.path.basename(fn))[0].lower(): data
            for fn, data in bundle.xmls
        }

        results: list[tuple[bytes, str, list[Ticket]]] = []
        for idx, (pdf_fn, pdf_data) in enumerate(bundle.pdfs):
            stem = os.path.splitext(os.path.basename(pdf_fn))[0].lower()
            paired_ofd = ofd_by_stem.get(stem)
            paired_xml = xml_by_stem.get(stem)

            # 1. 先尝试 XBRL（自动区分铁路/航空，100% 准确）
            tickets = extract_xbrl_from_pdf(pdf_data)
            if not tickets and paired_ofd:
                tickets, _ = extract_from_ofd(paired_ofd)
            if not tickets and paired_xml:
                tickets = parse_xbrl_xml(paired_xml, source="xbrl_xml")

            # 2. 根据文本特征分流到铁路或航空解析器
            if not tickets:
                text = pdf_to_text(pdf_data)
                if any(k in text for k in ("铁路电子客票", "12306", "二等座", "一等座", "商务座")):
                    tickets = parse_train_pdf(pdf_data, paired_ofd, paired_xml, pdf_fn)
                elif any(k in text for k in ("航空运输电子客票", "行程单", "航班号", "民航发展基金")):
                    tickets = parse_air_pdf(pdf_data, paired_ofd, paired_xml, pdf_fn)
                else:
                    # 文本为空时，按文件名或主题线索尝试对应解析器（含 OCR）
                    hint_text = f"{raw_email.subject} {pdf_fn}"
                    if any(k in hint_text for k in ("火车", "铁路", "12306", "车票")):
                        tickets = parse_train_pdf(pdf_data, paired_ofd, paired_xml, pdf_fn)
                    elif any(k in hint_text for k in ("机票", "行程单", "航空", "航班")):
                        tickets = parse_air_pdf(pdf_data, paired_ofd, paired_xml, pdf_fn)

            # 3. 仍未识别但文件名/主题明确像电子票据，保留为待核对
            if not tickets:
                if any(k in pdf_fn for k in _TICKET_HINTS) or any(k in (raw_email.subject or "") for k in ("行程单", "电子客票")):
                    is_train = any(k in f"{raw_email.subject} {pdf_fn}" for k in ("火车", "铁路", "12306"))
                    tickets = [Ticket(
                        travel_date="",
                        carrier="待核对",
                        route=os.path.splitext(os.path.basename(pdf_fn))[0][:30] or f"票据{idx + 1}",
                        amount=0.0,
                        ticket_type="火车" if is_train else "飞机",
                        vehicle="火车" if is_train else "飞机",
                        item="票价" if is_train else "机票",
                        parse_source="fallback",
                        status="needs_review",
                        note="未能自动提取完整票面信息，请核对原件",
                    )]

            for t in tickets:
                safe_date = (t.travel_date or "待核对日期").replace('/', '-')
                safe_route = (t.route or f"票据{idx + 1}").replace('/', '-').replace('\\', '-')
                suffix = "-机票" if t.ticket_type == "飞机" else ""
                pdf_name = f"{safe_date}-{safe_route}{suffix}.pdf"
                results.append((pdf_data, pdf_name, [t]))

        return results
