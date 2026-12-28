"""携程机票解析器（OFD/PDF XBRL 优先 + 文本增强 + OCR + 修复版 HTML 回退 + 零静默丢弃）"""
from __future__ import annotations

import email.policy
import os
import re
from email import message_from_bytes

from qmail_ticket.email_utils import extract_email_attachments
from qmail_ticket.models import RawEmail, Ticket
from qmail_ticket.parsers.base import TicketParser
from qmail_ticket.parsers.ocr import ocr_pdf_to_text
from qmail_ticket.parsers.xbrl import (
    clean_city_name,
    extract_from_ofd,
    extract_xbrl_from_pdf,
    parse_xbrl_xml,
)
from qmail_ticket.pdf_utils import pdf_to_text

_SUBJECT_KEYWORDS = ("携程",)
_SENDER_KEYWORDS = ("ctrip.com", "trip.com")


class CtripParser(TicketParser):
    """携程机票解析器"""

    def can_parse(self, raw_email: RawEmail) -> bool:
        subj = raw_email.subject or ""
        sender = (raw_email.sender or "").lower()
        return any(k in subj for k in _SUBJECT_KEYWORDS) or any(k in sender for k in _SENDER_KEYWORDS)

    def parse(self, raw_email: RawEmail) -> list[tuple[bytes, str, list[Ticket]]]:
        msg = message_from_bytes(raw_email.raw_bytes, policy=email.policy.default)
        bundle = extract_email_attachments(msg)
        if not bundle.pdfs:
            return []

        # 建立 OFD / XML 索引（按文件名基座 & 订单号双索引，确保精准配对）
        ofd_by_stem: dict[str, bytes] = {}
        ofd_by_order: dict[str, bytes] = {}
        for fn, data in bundle.ofds:
            stem = os.path.splitext(os.path.basename(fn))[0].lower()
            ofd_by_stem[stem] = data
            oid = _extract_order_id(fn)
            if oid:
                ofd_by_order[oid] = data

        xml_by_stem = {
            os.path.splitext(os.path.basename(fn))[0].lower(): data
            for fn, data in bundle.xmls
        }

        html_tickets: list[Ticket] | None = None
        html_by_order: dict[str, Ticket] = {}

        results: list[tuple[bytes, str, list[Ticket]]] = []
        unresolved: list[tuple[int, str, bytes]] = []

        for idx, (pdf_fn, pdf_data) in enumerate(bundle.pdfs):
            stem = os.path.splitext(os.path.basename(pdf_fn))[0].lower()
            oid = _extract_order_id(pdf_fn)
            paired_ofd = ofd_by_stem.get(stem) or (ofd_by_order.get(oid) if oid else None)
            paired_xml = xml_by_stem.get(stem)

            tickets = parse_air_pdf(
                pdf_data,
                ofd_bytes=paired_ofd,
                xml_bytes=paired_xml,
                filename=pdf_fn,
            )
            if tickets:
                for t in tickets:
                    results.append((pdf_data, _build_air_pdf_name(t, idx), [t]))
            else:
                unresolved.append((idx, pdf_fn, pdf_data))

        # 对仍未解析的（如无配对 OFD 的纯图片 PDF），使用修复后的 HTML 回退
        if unresolved:
            if bundle.html_text:
                html_tickets, html_by_order = _parse_ctrip_html_with_orders(bundle.html_text)
            else:
                html_tickets, html_by_order = [], {}

            for orig_idx, pdf_fn, pdf_data in unresolved:
                oid = _extract_order_id(pdf_fn)
                matched: Ticket | None = None
                if oid and oid in html_by_order:
                    matched = html_by_order[oid]
                elif orig_idx < len(html_tickets):
                    matched = html_tickets[orig_idx]

                if matched:
                    results.append((pdf_data, _build_air_pdf_name(matched, orig_idx), [matched]))
                else:
                    # 零静默丢弃：保留原始 PDF 并标记为待核对
                    fallback = Ticket(
                        travel_date="",
                        carrier=f"订单{oid[-6:]}" if oid else "待核对",
                        route=os.path.splitext(os.path.basename(pdf_fn))[0][:30] or f"机票{orig_idx + 1}",
                        amount=0.0,
                        ticket_type="飞机",
                        vehicle="飞机",
                        item="机票",
                        parse_source="fallback",
                        status="needs_review",
                        note="纯图片 PDF 且缺少配对 OFD/HTML 信息，请手动核对",
                    )
                    results.append((pdf_data, _build_air_pdf_name(fallback, orig_idx), [fallback]))

        return results


def _extract_order_id(filename: str) -> str:
    m = re.search(r'(\d{10,20})', filename or '')
    return m.group(1) if m else ''


def _build_air_pdf_name(t: Ticket, idx: int = 0) -> str:
    safe_date = (t.travel_date or "待核对日期").replace('/', '-')
    safe_station = (t.route or f"机票{idx + 1}").replace('/', '-').replace('\\', '-')
    return f"{safe_date}-{safe_station}-机票.pdf"


def parse_air_pdf(
    pdf_data: bytes,
    ofd_bytes: bytes | None = None,
    xml_bytes: bytes | None = None,
    filename: str = "",
) -> list[Ticket]:
    """分层解析单张航空电子客票行程单 PDF。"""
    # L1a: 配对 OFD 中的 XBRL XML（最准确，连纯图片型 PDF 也能 100% 提取金额和航班号）
    ofd_text = ""
    if ofd_bytes:
        tickets, ofd_text = extract_from_ofd(ofd_bytes)
        if tickets:
            return tickets

    # L1b: PDF 内嵌 XBRL XML
    tickets = extract_xbrl_from_pdf(pdf_data)
    if tickets:
        return tickets

    # L1c: 独立配对 XML
    if xml_bytes:
        tickets = parse_xbrl_xml(xml_bytes, source="xbrl_xml")
        if tickets:
            return tickets

    # L2a: PDF 文本解析
    text = pdf_to_text(pdf_data)
    if text.strip():
        tickets = _parse_ctrip_pdf_text(text, source="pdf_text")
        if tickets:
            return tickets

    # L2b: OFD 页面文本解析
    if ofd_text.strip():
        tickets = _parse_ctrip_pdf_text(ofd_text, source="ofd_text")
        if tickets:
            return tickets

    # L3: 可选 OCR 兜底
    ocr_text = ocr_pdf_to_text(pdf_data)
    if ocr_text.strip():
        tickets = _parse_ctrip_pdf_text(ocr_text, source="ocr")
        if tickets:
            return tickets

    return []


def _parse_ctrip_pdf_text(text: str, source: str = "pdf_text") -> list[Ticket]:
    """从航空电子客票行程单 PDF/OFD/OCR 文本提取机票信息。"""
    total = _extract_air_total(text)
    invoice_no = _extract_air_invoice_no(text)

    lines = [l.strip() for l in text.split('\n') if l.strip()]

    from_city = ''
    to_city = ''
    flight_no = ''
    travel_date = ''

    # 策略1: 定位 “自:” / “自：” 区块
    zi_idx = None
    for i, line in enumerate(lines):
        if re.match(r'^自[:：]?\s*$', line):
            zi_idx = i
            break
        m_inline = re.match(r'^自[:：]\s*(.+)$', line)
        if m_inline:
            from_city = clean_city_name(m_inline.group(1))
            zi_idx = i
            break

    if zi_idx is not None:
        label_count = 1
        for j in range(zi_idx + 1, len(lines)):
            if re.match(r'^至[:：]?\s*$', lines[j]):
                label_count += 1
            else:
                break

        value_start = zi_idx + label_count
        values = []
        for j in range(value_start, min(value_start + 16, len(lines))):
            v = lines[j]
            if re.match(r'^[\u4e00-\u9fff]{1,5}[:：]$', v):
                break
            values.append(v)

        if values:
            if not from_city:
                from_city = clean_city_name(values[0])
            # 找最后一个含中文的城市（过滤掉航空公司简称与纯数字）
            for v in reversed(values[1:] if len(values) > 1 else values):
                if re.search(r'[\u4e00-\u9fff]', v) and not re.search(r'\d{4}年', v):
                    to_city = clean_city_name(v)
                    break

            for v in values:
                vc = re.sub(r'\s+', '', v)
                if re.match(r'^(?=.*[A-Z])(?=.*\d)[A-Z0-9]{4,7}$', vc) and not re.match(r'^\d{2}K$', vc):
                    flight_no = vc
                    break

            for v in values:
                dm = re.search(r'(\d{4})[年\-/](\d{1,2})[月\-/](\d{1,2})日?', v)
                if dm:
                    travel_date = f"{dm.group(1)}-{dm.group(2).zfill(2)}-{dm.group(3).zfill(2)}"
                    break

    # 策略2: 若上面未提取到日期，扫描全文排除填开日期
    if not travel_date:
        for m in re.finditer(r'(\d{4})[年\-/](\d{1,2})[月\-/](\d{1,2})日?', text):
            prefix = text[max(0, m.start() - 10):m.start()]
            if '填开' not in prefix and '开票' not in prefix:
                travel_date = f"{m.group(1)}-{m.group(2).zfill(2)}-{m.group(3).zfill(2)}"
                break

    if not flight_no:
        flight_no = _find_ctrip_flight(text)

    if not from_city or not to_city or from_city == to_city:
        return []

    route = f"{from_city}-{to_city}"
    needs_review = not travel_date or total <= 0

    return [Ticket(
        travel_date=travel_date,
        carrier=flight_no,
        route=route,
        amount=total,
        ticket_type='飞机',
        vehicle='飞机',
        item='机票',
        invoice_no=invoice_no,
        parse_source=source,
        status='needs_review' if needs_review else 'ok',
        note='日期或金额未完整识别' if needs_review else '',
    )]


def _extract_air_total(text: str) -> float:
    # 优先匹配 “合计” 后紧跟的金额，或 CN¥/CNY/￥ 金额列表最后一个（行程单表头后依次是 票价/燃油/税额/民航基金/其他税费/合计）
    m = re.search(r'合计[^\d]{0,20}(?:CNY|RMB|[￥¥])?\s*(\d+(?:\.\d{1,2})?)', text, re.IGNORECASE)
    if m:
        val = float(m.group(1))
        if val > 0:
            return val

    # 在电子行程单中，金额列通常连续出现多个 "CNY xxx.xx"，最后一个就是“合计”
    cny_vals = re.findall(r'(?:CNY|RMB|[￥¥])\s*(\d+\.\d{2})', text, re.IGNORECASE)
    if cny_vals:
        return float(cny_vals[-1])
    return 0.0


def _extract_air_invoice_no(text: str) -> str:
    m = re.search(r'发票号码[:：\s]*(\d{18,22})', text)
    if m:
        return m.group(1)
    # 电子行程单正文常见独立 20 位发票号码行
    m2 = re.search(r'(?m)^(\d{20})$', text)
    if m2:
        return m2.group(1)
    m3 = re.search(r'电子客票号码[:：\s]*(\d{13})', text)
    return m3.group(1) if m3 else ''


def _clean_city(city: str) -> str:
    """兼容旧函数名。"""
    return clean_city_name(city)


def _find_ctrip_flight(text: str) -> str:
    """从文本中找航班号。"""
    for v in text.split('\n'):
        vc = v.strip()
        if re.match(r'^(?=.*[A-Z])(?=.*\d)[A-Z0-9]{4,7}$', vc) and not re.match(r'^\d+K$', vc):
            return vc
    m = re.search(r'承运人[:：\s]*(.+?)(?:\n|$)', text)
    return m.group(1).strip() if m else '航班'


def _parse_ctrip_html_with_orders(html_text: str) -> tuple[list[Ticket], dict[str, Ticket]]:
    """从携程 HTML 正文回退解析机票信息（已修复二次 quopri 解码 Bug，并建立订单号索引）。"""
    # 注意：extract_email_attachments 已经解码过 quoted-printable，切勿再二次 quopri 解码
    plain = re.sub(r'<[^>]+>', ' ', html_text)
    plain = re.sub(r'&nbsp;', ' ', plain)
    plain = re.sub(r'\s+', ' ', plain)

    tickets: list[Ticket] = []
    by_order: dict[str, Ticket] = {}

    pattern1 = r'订单号[：:\s]*(\d{6,20})[，,\s]+(\d{4})年(\d{1,2})月(\d{1,2})日\s*([\u4e00-\u9fff]+-[\u4e00-\u9fff]+)'
    matches1 = list(re.finditer(pattern1, plain))

    if matches1:
        for m in matches1:
            oid = m.group(1)
            travel_date = f"{m.group(2)}-{m.group(3).zfill(2)}-{m.group(4).zfill(2)}"
            route = m.group(5)
            t = Ticket(
                travel_date=travel_date,
                carrier=f'订单{oid[-6:]}',
                route=route,
                amount=0.0,
                ticket_type='飞机',
                vehicle='飞机',
                item='机票',
                parse_source='html',
                status='needs_review',
                note='来自邮件正文回退，缺少票价与航班号，请核对原件',
            )
            tickets.append(t)
            by_order[oid] = t
        return tickets, by_order

    pattern2 = r'(\d{4})年(\d{1,2})月(\d{1,2})日\s*([\u4e00-\u9fff]+-[\u4e00-\u9fff]+)'
    for m in re.finditer(pattern2, plain):
        travel_date = f"{m.group(1)}-{m.group(2).zfill(2)}-{m.group(3).zfill(2)}"
        route = m.group(4)
        tickets.append(Ticket(
            travel_date=travel_date,
            carrier='航班',
            route=route,
            amount=0.0,
            ticket_type='飞机',
            vehicle='飞机',
            item='机票',
            parse_source='html',
            status='needs_review',
            note='来自邮件正文回退，缺少票价与航班号，请核对原件',
        ))

    return tickets, by_order


def _parse_ctrip_html(html_text: str) -> list[Ticket]:
    """兼容旧函数名。"""
    tickets, _ = _parse_ctrip_html_with_orders(html_text)
    return tickets
