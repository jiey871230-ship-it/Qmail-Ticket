"""财政部标准电子发票 XBRL / OFD 结构化解析器

支持：
1. 铁路电子客票（rai 命名空间，内嵌于 12306 PDF 附件或 OFD/XML 中）
2. 航空运输电子客票行程单（atr 命名空间，内嵌于航司/携程/OTA OFD 或 PDF/XML 中）
3. OFD 页面文本兜底提取（当 OFD 无 XBRL 附件时读取 Content.xml 中的 TextCode）
"""
from __future__ import annotations

import io
import re
import xml.etree.ElementTree as ET
import zipfile

import fitz

from qmail_ticket.models import Ticket


def clean_city_name(city: str) -> str:
    """清理城市/机场名，例如 '成都 双流' -> '成都'，'南昌 昌北 T2' -> '南昌'。"""
    if not city:
        return ""
    s = re.sub(r'\s*T\d+\s*$', '', city.strip())
    parts = s.split()
    if parts and re.search(r'[\u4e00-\u9fff]', parts[0]):
        return parts[0]
    return s.strip()


def _local_name(tag: str) -> str:
    """去掉 XML 命名空间前缀，返回本地标签名。"""
    if '}' in tag:
        return tag.rsplit('}', 1)[1]
    return tag


def _find_first_text(root: ET.Element, *names: str) -> str:
    target = set(names)
    for elem in root.iter():
        if _local_name(elem.tag) in target:
            txt = (elem.text or "").strip()
            if txt:
                return txt
    return ""


def _parse_float(val: str) -> float:
    if not val:
        return 0.0
    m = re.search(r'-?\d+(?:\.\d+)?', val.replace(',', ''))
    return float(m.group(0)) if m else 0.0


def _normalize_date(val: str) -> str:
    if not val:
        return ""
    m = re.search(r'(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})', val)
    if m:
        return f"{m.group(1)}-{m.group(2).zfill(2)}-{m.group(3).zfill(2)}"
    m2 = re.match(r'^(\d{4})(\d{2})(\d{2})$', val.strip())
    if m2:
        return f"{m2.group(1)}-{m2.group(2)}-{m2.group(3)}"
    return val.strip()


def parse_xbrl_xml(xml_bytes: bytes, source: str = "xbrl") -> list[Ticket]:
    """解析财政部标准 XBRL XML（自动识别铁路电子客票 / 航空行程单）。"""
    try:
        root = ET.fromstring(xml_bytes)
    except Exception:
        return []

    raw_str = xml_bytes[:1500].decode('utf-8', errors='ignore').lower()
    all_tags = {_local_name(e.tag) for e in root.iter()}

    # 1. 铁路电子客票（rai）
    if (
        'taxonomy/2021-11-30/rai' in raw_str
        or 'ElectronicInvoiceRailwayETicketNumber' in all_tags
        or ('TrainNumber' in all_tags and 'DepartureStation' in all_tags)
    ):
        return _parse_railway_xbrl(root, source)

    # 2. 航空运输电子客票行程单（atr）
    if (
        'taxonomy/2021-11-30/atr' in raw_str
        or 'ElectronicInvoiceAirTransportReceiptNumber' in all_tags
        or 'DetailInformationOfAirTicketTuple' in all_tags
    ):
        return _parse_air_xbrl(root, source)

    return []


def _parse_railway_xbrl(root: ET.Element, source: str) -> list[Ticket]:
    dep = _find_first_text(root, "DepartureStation", "DepartureStationOfOriginalRailwayTicket")
    dst = _find_first_text(root, "DestinationStation", "DestinationStationOfOriginalRailwayTicket")
    dep = dep.rstrip('站')
    dst = dst.rstrip('站')

    train_no = _find_first_text(root, "TrainNumber").upper()
    travel_date = _normalize_date(_find_first_text(root, "TravelDate"))
    seat_level = _find_first_text(root, "SeatLevel")
    carriage = _find_first_text(root, "Carriage")
    seat = _find_first_text(root, "Seat")
    vehicle = seat_level or (f"{carriage}{seat}".strip() if (carriage or seat) else "火车")

    biz_type = _find_first_text(root, "TypeOfBusiness")
    item = "票价"
    if "退" in biz_type:
        item = "退票费"
    elif "改" in biz_type:
        item = "改签费"

    fare = _parse_float(_find_first_text(root, "Fare"))
    refunded = _parse_float(_find_first_text(root, "AmountRefunded"))
    orig_fare = _parse_float(_find_first_text(root, "FareOfOriginalRailwayTicket"))
    if item == "退票费":
        # 退票凭证上 Fare 通常为退票费，若为空则尝试用原票价减退还金额
        if fare > 0:
            amount = fare
        elif orig_fare > 0 and refunded >= 0:
            amount = round(max(orig_fare - refunded, 0.0), 2)
        else:
            amount = refunded
    else:
        amount = fare if fare > 0 else orig_fare

    invoice_no = _find_first_text(
        root,
        "ElectronicInvoiceRailwayETicketNumber",
        "ETicketNumber",
    )

    if not dep or not dst:
        return []

    return [Ticket(
        travel_date=travel_date,
        carrier=train_no,
        route=f"{dep}-{dst}",
        amount=round(amount, 2),
        ticket_type="火车",
        vehicle=vehicle,
        item=item,
        invoice_no=invoice_no,
        parse_source=source,
        status="ok" if travel_date else "needs_review",
        note="" if travel_date else "缺少乘车日期",
    )]


def _parse_air_xbrl(root: ET.Element, source: str) -> list[Ticket]:
    tuples = [e for e in root.iter() if _local_name(e.tag) == "DetailInformationOfAirTicketTuple"]

    segments: list[tuple[str, str, str, str]] = []
    for tup in tuples:
        dep = clean_city_name(_find_first_text(tup, "DepartureStation"))
        dst = clean_city_name(_find_first_text(tup, "DestinationStation"))
        flight = _find_first_text(tup, "Flight").upper().replace(" ", "")
        cdate = _normalize_date(_find_first_text(tup, "CarrierDate"))
        if dep or dst or flight or cdate:
            segments.append((dep, dst, flight, cdate))

    if not segments:
        dep = clean_city_name(_find_first_text(root, "DepartureStation"))
        dst = clean_city_name(_find_first_text(root, "DestinationStation"))
        flight = _find_first_text(root, "Flight").upper().replace(" ", "")
        cdate = _normalize_date(_find_first_text(root, "CarrierDate"))
        if dep or dst:
            segments.append((dep, dst, flight, cdate))

    if not segments:
        return []

    # 组合多航段（常见单航段直接取首尾）
    from_city = segments[0][0]
    to_city = segments[-1][1] or segments[0][1]
    flights = [s[2] for s in segments if s[2]]
    carrier = "/".join(dict.fromkeys(flights)) if flights else _find_first_text(root, "Carrier") or "航班"
    travel_date = next((s[3] for s in segments if s[3]), "")

    total = _parse_float(_find_first_text(root, "TotalAmount"))
    if total <= 0:
        parts_sum = sum(
            _parse_float(_find_first_text(root, tag))
            for tag in (
                "Fare", "FuelSurcharge", "VatTaxAmount",
                "CivilAviationDevelopmentFund", "OtherTaxes",
            )
        )
        total = round(parts_sum, 2)

    invoice_no = _find_first_text(
        root,
        "ElectronicInvoiceAirTransportReceiptNumber",
        "ETicketNumber",
    )

    issuing_status = _find_first_text(root, "IssuingStatus")
    item = "退票费" if "退" in issuing_status else "机票"

    route = f"{from_city}-{to_city}" if (from_city and to_city) else (from_city or to_city)
    if not route:
        return []

    return [Ticket(
        travel_date=travel_date,
        carrier=carrier,
        route=route,
        amount=round(total, 2),
        ticket_type="飞机",
        vehicle="飞机",
        item=item,
        invoice_no=invoice_no,
        parse_source=source,
        status="ok" if travel_date else "needs_review",
        note="" if travel_date else "缺少乘机日期",
    )]


def extract_xbrl_from_pdf(pdf_bytes: bytes) -> list[Ticket]:
    """从 PDF 内嵌附件中提取并解析 XBRL XML。"""
    try:
        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    except Exception:
        return []

    try:
        names = doc.embfile_names()
        for name in names:
            try:
                info = doc.embfile_info(name) or {}
                fname = (info.get("filename") or info.get("ufilename") or str(name)).lower()
                raw = doc.embfile_get(name)
                if not raw:
                    continue
                if fname.endswith('.xml') or b'<xbrl' in raw[:500].lower() or b':xbrl' in raw[:500].lower():
                    tickets = parse_xbrl_xml(raw, source="xbrl_pdf")
                    if tickets:
                        return tickets
            except Exception:
                continue
    finally:
        doc.close()

    return []


def extract_from_ofd(ofd_bytes: bytes) -> tuple[list[Ticket], str]:
    """从 OFD 文件提取结构化票据（优先 XBRL XML，同时提取页面文本供兜底）。

    返回: (tickets, page_text)
    """
    tickets: list[Ticket] = []
    text_chunks: list[str] = []

    try:
        with zipfile.ZipFile(io.BytesIO(ofd_bytes)) as zf:
            names = zf.namelist()
            # 1. 优先找 Attachs/*.xml 或 XBRL XML
            xml_candidates = [
                n for n in names
                if n.lower().endswith('.xml') and (
                    'attachs/' in n.lower()
                    or 'atr_' in n.lower()
                    or 'rai_' in n.lower()
                    or 'xbrl' in n.lower()
                )
            ]
            for name in xml_candidates:
                if name.lower().endswith('attachments.xml'):
                    continue
                try:
                    raw = zf.read(name)
                    parsed = parse_xbrl_xml(raw, source="xbrl_ofd")
                    if parsed:
                        tickets.extend(parsed)
                except Exception:
                    continue

            if tickets:
                return tickets, ""

            # 2. 若无 XBRL，提取页面 Content.xml 中的 TextCode 文本
            content_xmls = sorted(
                n for n in names
                if n.lower().endswith('content.xml') and 'pages/' in n.lower()
            )
            for name in content_xmls:
                try:
                    root = ET.fromstring(zf.read(name))
                    for elem in root.iter():
                        if _local_name(elem.tag) == 'TextCode':
                            t = (elem.text or '').strip()
                            if t:
                                text_chunks.append(t)
                except Exception:
                    continue
    except Exception:
        return [], ""

    return tickets, "\n".join(text_chunks)
