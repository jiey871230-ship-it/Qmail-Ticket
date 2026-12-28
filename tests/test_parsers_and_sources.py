"""Qmail-Ticket 回归测试套件"""
from __future__ import annotations

import csv
import glob
import io
import os
import sys
import unittest
import zipfile
from datetime import datetime
from email.message import EmailMessage

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from qmail_ticket.email_utils import decode_mime_str, extract_email_attachments
from qmail_ticket.models import RawEmail, Ticket
from qmail_ticket.parsers import deduplicate_and_assign_names, get_parser
from qmail_ticket.parsers.ctrip import CtripParser
from qmail_ticket.parsers.train_12306 import Train12306Parser, parse_train_pdf
from qmail_ticket.parsers.universal import UniversalTicketParser
from qmail_ticket.sources.imap import _format_imap_date, _parse_header_fields, is_ticket_email


class TestRealSamples(unittest.TestCase):
    """基于仓库真实样本的端到端测试"""

    def test_ctrip_real_eml_with_image_pdf_and_ofd(self):
        eml_path = os.path.join(ROOT, "test_files", "email_1.eml")
        if not os.path.exists(eml_path):
            self.skipTest("test_files/email_1.eml 不存在")

        with open(eml_path, "rb") as f:
            raw_bytes = f.read()

        raw = RawEmail(
            source="test",
            uid=b"1",
            raw_bytes=raw_bytes,
            subject="携程: 电子报销凭证",
            sender="携程旅行网国内机票预订部 <a_rsv@ctrip.com>",
        )
        parser = get_parser(raw)
        self.assertIsInstance(parser, CtripParser)

        results = deduplicate_and_assign_names(parser.parse(raw))
        self.assertEqual(len(results), 3)

        tickets = [t for _, _, ts in results for t in ts]
        by_flight = {t.carrier: t for t in tickets}

        self.assertIn("G54516", by_flight)
        self.assertEqual(by_flight["G54516"].route, "西昌-重庆")
        self.assertEqual(by_flight["G54516"].amount, 580.0)
        self.assertEqual(by_flight["G54516"].parse_source, "xbrl_ofd")

        # 关键回归点：此前图片型 PDF (text_len=0) 丢失或金额为 0，现通过配对 OFD XBRL 100% 提取
        self.assertIn("CA4461", by_flight)
        self.assertEqual(by_flight["CA4461"].travel_date, "2026-09-16")
        self.assertEqual(by_flight["CA4461"].route, "成都-攀枝花")
        self.assertEqual(by_flight["CA4461"].amount, 460.0)
        self.assertEqual(by_flight["CA4461"].status, "ok")
        self.assertEqual(by_flight["CA4461"].parse_source, "xbrl_ofd")

        self.assertIn("3U8182", by_flight)
        self.assertEqual(by_flight["3U8182"].amount, 950.0)

    def test_12306_real_pdfs_xbrl_accuracy(self):
        sample_dir = os.path.join(ROOT, "local_output", "17bcc36d")
        csv_path = os.path.join(sample_dir, "ticket_summary.csv")
        if not os.path.exists(csv_path):
            self.skipTest("local_output/17bcc36d 样本不存在")

        expected_trains = {}
        with open(csv_path, "r", encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                if row["乘车日期"] == "合计" or row["交通工具"] == "飞机":
                    continue
                expected_trains[(row["乘车日期"], row["车次/航班"])] = (
                    row["发到站"],
                    float(row["票价"]),
                )

        parsed_trains = {}
        for pdf_path in sorted(glob.glob(os.path.join(sample_dir, "*.pdf"))):
            base = os.path.basename(pdf_path)
            if base == "print.pdf" or "机票" in base:
                continue
            with open(pdf_path, "rb") as f:
                data = f.read()
            tickets = parse_train_pdf(data, filename=base)
            self.assertEqual(len(tickets), 1, f"{base} 解析失败")
            t = tickets[0]
            self.assertEqual(t.parse_source, "xbrl_pdf", f"{base} 应命中 XBRL")
            self.assertTrue(bool(t.invoice_no), f"{base} 应提取发票号")
            parsed_trains[(t.travel_date, t.carrier)] = (t.route, t.amount)

        self.assertEqual(parsed_trains, expected_trains)


class TestEdgeCasesAndFallbacks(unittest.TestCase):
    """边界条件、降级保留、多附件与去重防覆盖测试"""

    def _make_fake_pdf_bytes(self) -> bytes:
        # 最小合法 PDF（空白页，无文本层）
        import fitz
        doc = fitz.open()
        doc.new_page()
        data = doc.tobytes()
        doc.close()
        return data

    def test_12306_multi_pdf_in_single_zip_and_direct_pdf(self):
        sample_dir = os.path.join(ROOT, "local_output", "17bcc36d")
        train_pdfs = [
            p for p in sorted(glob.glob(os.path.join(sample_dir, "*.pdf")))
            if os.path.basename(p) != "print.pdf" and "机票" not in os.path.basename(p)
        ]
        if len(train_pdfs) < 3:
            self.skipTest("需要至少 3 个 12306 PDF 样本")

        # 构造 ZIP 内含 2 张 PDF + 邮件直接附带 1 张 PDF
        zip_buf = io.BytesIO()
        with zipfile.ZipFile(zip_buf, "w") as zf:
            with open(train_pdfs[0], "rb") as f:
                zf.writestr("ticket_1.pdf", f.read())
            with open(train_pdfs[1], "rb") as f:
                zf.writestr("ticket_2.pdf", f.read())

        msg = EmailMessage()
        msg["Subject"] = "网上购票系统-电子发票"
        msg["From"] = "12306@rails.com.cn"
        msg.set_content("请查收电子发票")
        msg.add_attachment(zip_buf.getvalue(), maintype="application", subtype="zip", filename="invoices.zip")
        with open(train_pdfs[2], "rb") as f:
            msg.add_attachment(f.read(), maintype="application", subtype="pdf", filename="direct.pdf")

        raw = RawEmail(source="test", uid=b"2", raw_bytes=msg.as_bytes(), subject=msg["Subject"], sender=msg["From"])
        parser = get_parser(raw)
        self.assertIsInstance(parser, Train12306Parser)

        results = deduplicate_and_assign_names(parser.parse(raw))
        self.assertEqual(len(results), 3)

    def test_ctrip_image_pdf_without_ofd_falls_back_to_html_by_order_id(self):
        blank_pdf = self._make_fake_pdf_bytes()
        msg = EmailMessage()
        msg["Subject"] = "携程: 电子报销凭证"
        msg["From"] = "a_rsv@ctrip.com"
        html = (
            "<html><body>"
            "<p>订单号：1128000000000001，2026年08月10日 北京-上海</p>"
            "<p>订单号：1128000000000002，2026年08月12日 上海-深圳</p>"
            "</body></html>"
        )
        msg.add_alternative(html, subtype="html")
        # 故意只附带第二个订单的 PDF，测试按订单号精准对齐（旧下标对齐会错配成第一个订单！）
        msg.add_attachment(
            blank_pdf,
            maintype="application",
            subtype="pdf",
            filename="订单1128000000000002-电子行程单.pdf",
        )

        raw = RawEmail(source="test", uid=b"3", raw_bytes=msg.as_bytes(), subject=msg["Subject"], sender=msg["From"])
        results = CtripParser().parse(raw)
        self.assertEqual(len(results), 1)
        t = results[0][2][0]
        self.assertEqual(t.travel_date, "2026-08-12")
        self.assertEqual(t.route, "上海-深圳")
        self.assertEqual(t.status, "needs_review")
        self.assertEqual(t.parse_source, "html")

    def test_zero_silent_drop_for_unparseable_pdf(self):
        blank_pdf = self._make_fake_pdf_bytes()
        msg = EmailMessage()
        msg["Subject"] = "携程: 电子报销凭证"
        msg["From"] = "a_rsv@ctrip.com"
        msg.set_content("无结构化正文")
        msg.add_attachment(blank_pdf, maintype="application", subtype="pdf", filename="mystery_ticket.pdf")

        raw = RawEmail(source="test", uid=b"4", raw_bytes=msg.as_bytes(), subject=msg["Subject"], sender=msg["From"])
        results = CtripParser().parse(raw)
        self.assertEqual(len(results), 1)
        t = results[0][2][0]
        self.assertEqual(t.status, "needs_review")
        self.assertEqual(t.parse_source, "fallback")

    def test_universal_parser_for_third_party_airline(self):
        # 用真实 12306 或携程样本模拟第三方航司/平台邮件
        eml_path = os.path.join(ROOT, "test_files", "email_1.eml")
        if not os.path.exists(eml_path):
            self.skipTest("样本不存在")
        with open(eml_path, "rb") as f:
            raw_bytes = f.read()

        raw = RawEmail(
            source="test",
            uid=b"5",
            raw_bytes=raw_bytes,
            subject="中国国际航空电子客票行程单",
            sender="noreply@airchina.com",
        )
        parser = get_parser(raw)
        self.assertIsInstance(parser, UniversalTicketParser)
        results = parser.parse(raw)
        self.assertEqual(len(results), 3)

    def test_dedup_and_unique_naming(self):
        dummy = b"%PDF-1.4 dummy"
        t1 = Ticket("2026-04-21", "G8506", "重庆北-成都东", 161.0, "火车", "二等座", "票价", invoice_no="INV001")
        t1_dup = Ticket("2026-04-21", "G8506", "重庆北-成都东", 161.0, "火车", "二等座", "票价", invoice_no="INV001")
        t2_same_route = Ticket("2026-04-21", "G8508", "重庆北-成都东", 161.0, "火车", "二等座", "票价", invoice_no="INV002")

        res = deduplicate_and_assign_names([
            (dummy, "2026-04-21-重庆北-成都东.pdf", [t1]),
            (dummy, "2026-04-21-重庆北-成都东.pdf", [t1_dup]),
            (dummy, "2026-04-21-重庆北-成都东.pdf", [t2_same_route]),
        ])
        self.assertEqual(len(res), 2)
        names = [name for _, name, _ in res]
        self.assertEqual(len(set(names)), 2)
        self.assertEqual(names[0], "2026-04-21-重庆北-成都东.pdf")
        self.assertEqual(names[1], "2026-04-21-重庆北-成都东-G8508.pdf")

    def test_imap_helpers(self):
        self.assertEqual(_format_imap_date(datetime(2026, 4, 9)), "09-Apr-2026")
        hdr = b"subject: =?UTF-8?B?5pC656iLOiDnlLXlrZDmiqXplIDlh63or4E=?=\r\nFrom: =?UTF-8?B?5pC656iL?= <a_rsv@ctrip.com>\r\n"
        subj, sender = _parse_header_fields(hdr)
        self.assertIn("携程", subj)
        self.assertIn("ctrip.com", sender)
        self.assertTrue(is_ticket_email("电子发票通知", "invoice@airchina.com"))
        self.assertFalse(is_ticket_email("每周新闻推送", "news@example.com"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
