"""12306 火车票解析器（XBRL 优先 + PDF/OFD 文本增强 + OCR 兜底 + 零静默丢弃）"""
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
    extract_from_ofd,
    extract_xbrl_from_pdf,
    parse_xbrl_xml,
)
from qmail_ticket.pdf_utils import pdf_to_text

_SUBJECT_KEYWORDS = ("网上购票系统", "铁路电子客票", "12306")
_SENDER_KEYWORDS = ("12306.cn",)


class Train12306Parser(TicketParser):
    """12306 火车票解析器"""

    def can_parse(self, raw_email: RawEmail) -> bool:
        subj = raw_email.subject or ""
        sender = (raw_email.sender or "").lower()
        return any(k in subj for k in _SUBJECT_KEYWORDS) or any(k in sender for k in _SENDER_KEYWORDS)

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
            tickets = parse_train_pdf(
                pdf_data,
                ofd_bytes=ofd_by_stem.get(stem),
                xml_bytes=xml_by_stem.get(stem),
                filename=pdf_fn,
            )

            if not tickets:
                # 零静默丢弃：保留原始 PDF 并标记待核对
                tickets = [Ticket(
                    travel_date="",
                    carrier="待核对",
                    route=os.path.splitext(os.path.basename(pdf_fn))[0][:30] or f"火车票{idx + 1}",
                    amount=0.0,
                    ticket_type="火车",
                    vehicle="火车",
                    item="票价",
                    parse_source="fallback",
                    status="needs_review",
                    note="12306 PDF 未能自动提取完整票面信息",
                )]

            for t in tickets:
                pdf_name = _build_pdf_name(t, idx)
                results.append((pdf_data, pdf_name, [t]))

        return results


def _build_pdf_name(t: Ticket, idx: int = 0) -> str:
    safe_date = (t.travel_date or "待核对日期").replace('/', '-')
    safe_station = (t.route or f"火车票{idx + 1}").replace('/', '-').replace('\\', '-')
    return f"{safe_date}-{safe_station}.pdf"


def parse_train_pdf(
    pdf_data: bytes,
    ofd_bytes: bytes | None = None,
    xml_bytes: bytes | None = None,
    filename: str = "",
) -> list[Ticket]:
    """分层解析单张铁路电子客票 PDF。"""
    # L1a: PDF 原生内嵌 XBRL XML（12306 电子发票最权威数据源）
    tickets = extract_xbrl_from_pdf(pdf_data)
    if tickets:
        return tickets

    # L1b: 独立配对 XML
    if xml_bytes:
        tickets = parse_xbrl_xml(xml_bytes, source="xbrl_xml")
        if tickets:
            return tickets

    # L1c: 配对 OFD（XBRL 或 OFD 页面文本）
    ofd_text = ""
    if ofd_bytes:
        tickets, ofd_text = extract_from_ofd(ofd_bytes)
        if tickets:
            return tickets

    # L2a: PDF 文本 + 坐标解析
    text = pdf_to_text(pdf_data)
    if text.strip():
        tickets = _parse_12306_text(text, pdf_data, source="pdf_text")
        if tickets:
            return tickets

    # L2b: OFD 页面文本解析
    if ofd_text.strip():
        tickets = _parse_12306_text(ofd_text, None, source="ofd_text")
        if tickets:
            return tickets

    # L3: 可选 OCR 兜底
    ocr_text = ocr_pdf_to_text(pdf_data)
    if ocr_text.strip():
        tickets = _parse_12306_text(ocr_text, None, source="ocr")
        if tickets:
            return tickets

    return []


def _parse_12306_text(
    text: str,
    pdf_bytes: bytes | None = None,
    source: str = "pdf_text",
) -> list[Ticket]:
    """从 12306 PDF/OFD/OCR 文本提取车票信息。"""
    lines = [l.strip() for l in text.strip().split('\n') if l.strip()]
    stations_cn = [l for l in lines if re.match(r'^[\u4e00-\u9fff]{1,10}站$', l)]

    from_station, to_station = '', ''

    # 方法1: PDF span 坐标定位（同时支持“站”字独立 span 与“xx站”合并 span）
    if pdf_bytes:
        from_station, to_station = _match_by_span_positions(pdf_bytes)

    # 方法2: 纯文本拼音行定位
    if not from_station and len(stations_cn) >= 2:
        from_station, to_station = _match_by_pinyin_lines(lines, stations_cn)

    # 方法3: PDF 块级拼音 x 坐标定位
    if not from_station and pdf_bytes and len(stations_cn) >= 2:
        from_station, to_station = _match_by_pinyin_blocks(pdf_bytes, stations_cn)

    # 方法4: 同行箭头/横杠提取（如 "成都东站 -> 重庆北站" 或 OCR 输出）
    if not from_station:
        m_route = re.search(r'([\u4e00-\u9fff]{1,8}站)\s*(?:[-—>→至到]+)\s*([\u4e00-\u9fff]{1,8}站)', text)
        if m_route:
            from_station, to_station = m_route.group(1), m_route.group(2)

    # 方法5: 纯文本顺序回退
    if not from_station and len(stations_cn) >= 2:
        from_station, to_station = stations_cn[0], stations_cn[1]

    # 车次（兼容 G/C/D/K/Z/T/S/Y/L 开头 1~5 位数字，以及纯 4 位普快车次）
    trains = re.findall(r'\b([GCDKZTSYL]\d{1,5})\b', text, re.IGNORECASE)
    if not trains:
        trains = re.findall(r'(?<!\d)(\d{4})(?=次)', text)
    train = trains[0].upper() if trains else ''

    # 乘车日期
    travel_date = _extract_travel_date(text)

    # 座次
    seat_class_m = re.search(
        r'(二等座|一等座|商务座|特等座|优选一等座|软卧|硬卧|硬座|无座|动卧|高级软卧|软座)',
        text,
    )
    seat_class = seat_class_m.group(1) if seat_class_m else ''
    seat_dm = re.search(r'(\d{1,2}车[A-F\d]{1,3}[号位]?)', text)
    seat_detail = seat_dm.group(1) if seat_dm else ''
    vehicle = seat_class or seat_detail or '火车'

    # 票价
    amount = _extract_amount(text)

    # 发票号码 / 电子客票号（去重用）
    inv_m = re.search(r'发票号码[:：\s]*(\d{18,22})', text)
    if not inv_m:
        inv_m = re.search(r'电子客票号[:：\s]*([A-Z0-9]{15,30})', text)
    invoice_no = inv_m.group(1) if inv_m else ''

    # 发票项目
    item = '票价'
    if '退票' in text:
        item = '退票费'
    elif '改签' in text:
        item = '改签费'

    if from_station and to_station:
        from_short = from_station.rstrip('站')
        to_short = to_station.rstrip('站')
        needs_review = not travel_date or amount <= 0
        return [Ticket(
            travel_date=travel_date,
            carrier=train,
            route=f"{from_short}-{to_short}",
            amount=amount,
            ticket_type='火车',
            vehicle=vehicle,
            item=item,
            invoice_no=invoice_no,
            parse_source=source,
            status='needs_review' if needs_review else 'ok',
            note='日期或金额未完整识别' if needs_review else '',
        )]

    return []


def _match_by_span_positions(pdf_bytes: bytes) -> tuple[str, str]:
    """通过 PDF span 坐标定位发站和到站（左发右到）。

    兼容两种常见排版：
    - 拆分型：span1="成都东", span2="站"
    - 合并型：span="成都东站"
    """
    try:
        import fitz
        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
        d = doc[0].get_text("dict")
        doc.close()

        all_spans: list[tuple[float, float, str]] = []
        for block in d["blocks"]:
            if block["type"] != 0:
                continue
            for line in block["lines"]:
                for span in line["spans"]:
                    text = span["text"].strip()
                    if text:
                        x, y = span["origin"]
                        all_spans.append((x, y, text))

        station_spans: list[tuple[float, float, str]] = []
        seen_names: set[str] = set()

        for x, y, text in all_spans:
            # 情况A: 合并 span，如 "成都东站"
            if re.match(r'^[\u4e00-\u9fff]{1,10}站$', text) and text != "站":
                name = text
                if name not in seen_names:
                    station_spans.append((x, y, name))
                    seen_names.add(name)
                continue

            # 情况B: 独立 "站" 字 span，向左同行找最近中文站名
            if text == "站":
                best: tuple[float, float, str] | None = None
                best_dx = 999.0
                for x2, y2, text2 in all_spans:
                    if abs(y2 - y) < 4 and x2 < x and re.match(r'^[\u4e00-\u9fff]{1,10}$', text2):
                        dx = x - x2
                        if dx < best_dx:
                            best_dx = dx
                            best = (x2, y2, text2 + "站")
                if best and best[2] not in seen_names:
                    station_spans.append(best)
                    seen_names.add(best[2])

        if len(station_spans) < 2:
            return '', ''

        # 如果超过 2 个“xx站”，优先取同一水平行（y 接近）的一对
        if len(station_spans) > 2:
            best_pair = None
            best_dy = 999.0
            for i in range(len(station_spans)):
                for j in range(i + 1, len(station_spans)):
                    dy = abs(station_spans[i][1] - station_spans[j][1])
                    if dy < best_dy:
                        best_dy = dy
                        best_pair = [station_spans[i], station_spans[j]]
            if best_pair and best_dy < 15:
                station_spans = best_pair

        station_spans.sort(key=lambda s: s[0])
        return station_spans[0][2], station_spans[-1][2]
    except Exception:
        return '', ''


def _match_by_pinyin_blocks(pdf_bytes: bytes, stations_cn: list[str]) -> tuple[str, str]:
    """通过 PDF 块级坐标直接定位中文站名（按 x 坐标左发右到）。"""
    try:
        import fitz
        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
        blocks = doc[0].get_text("blocks")
        doc.close()

        cn_blocks: list[tuple[float, str]] = []
        for b in blocks:
            x0, y0, x1, y1, bt, _, _ = b
            for line in bt.strip().split('\n'):
                s = line.strip()
                if s in stations_cn:
                    cn_blocks.append((x0, s))

        if len(cn_blocks) >= 2:
            cn_blocks.sort(key=lambda item: item[0])
            return cn_blocks[0][1], cn_blocks[-1][1]
        return '', ''
    except Exception:
        return '', ''


def _match_by_pinyin_lines(lines: list[str], stations_cn: list[str]) -> tuple[str, str]:
    """通过纯文本拼音行定位发站和到站。"""
    for i, line in enumerate(lines):
        sline = line.strip()
        if re.match(r'^[A-Z][a-z]+$', sline) and i + 1 < len(lines):
            next_line = lines[i + 1].strip()
            if re.match(r'^[\u4e00-\u9fff]+站$', next_line):
                from_station = next_line
                to_station = ''
                for j in range(i + 2, len(lines)):
                    cand = lines[j].strip()
                    if re.match(r'^[\u4e00-\u9fff]+站$', cand):
                        to_station = cand
                        break
                if to_station:
                    return from_station, to_station
    return '', ''


def _extract_travel_date(text: str) -> str:
    """从 PDF 文本提取乘车日期（排除开票/填开日期）。"""
    for m in re.finditer(r'(\d{4})[年\-/](\d{1,2})[月\-/](\d{1,2})日?', text):
        pos = m.start()
        prefix = text[max(0, pos - 10):pos]
        if '开票' not in prefix and '填开' not in prefix:
            return f"{m.group(1)}-{m.group(2).zfill(2)}-{m.group(3).zfill(2)}"

    m_any = re.search(r'(\d{4})[年\-/](\d{1,2})[月\-/](\d{1,2})日?', text)
    if m_any:
        return f"{m_any.group(1)}-{m_any.group(2).zfill(2)}-{m_any.group(3).zfill(2)}"
    return ''


def _extract_amount(text: str) -> float:
    """从 PDF 文本提取票价/退改签费。"""
    am1 = re.search(r'(?:票价|退票费|改签费|合计|金额)[:：\s]*[￥¥]?\s*(\d+(?:\.\d{1,2})?)', text)
    if am1:
        return float(am1.group(1))
    am2 = re.search(r'[￥¥]\s*(\d+(?:\.\d{1,2})?)', text)
    if am2:
        return float(am2.group(1))
    return 0.0
