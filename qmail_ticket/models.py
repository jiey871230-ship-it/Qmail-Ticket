"""数据模型"""
from __future__ import annotations
from dataclasses import dataclass, field


@dataclass
class Ticket:
    """一张票据"""
    travel_date: str       # "2026-04-28"
    carrier: str           # 车次 "G8888" 或航班号 "ZH8848"
    route: str             # "成都东-重庆北"
    amount: float          # 票价
    ticket_type: str       # "火车" / "飞机"
    vehicle: str           # "二等座" / "飞机" / "硬卧"
    item: str              # "票价" / "机票" / "退票费" / "改签费"
    invoice_no: str = ""   # 发票号码 / 电子客票号（用于去重）
    parse_source: str = "" # 解析来源: xbrl_pdf / xbrl_ofd / ofd_text / pdf_text / html / ocr / fallback
    status: str = "ok"     # "ok" / "needs_review"
    note: str = ""         # 待核对说明或错误信息
    file_stem: str = ""    # 唯一输出文件名基座（不含扩展名）


@dataclass
class RawEmail:
    """一封原始邮件"""
    source: str            # "foxmail" / "imap" / "test"
    uid: bytes | None      # IMAP UID，本地为 None
    raw_bytes: bytes       # 原始邮件 bytes
    subject: str           # 解码后的主题
    sender: str = ""       # 解码后的发件人


@dataclass
class AttachmentBundle:
    """邮件中提取的附件和正文集合"""
    pdfs: list[tuple[str, bytes]] = field(default_factory=list)
    ofds: list[tuple[str, bytes]] = field(default_factory=list)
    xmls: list[tuple[str, bytes]] = field(default_factory=list)
    html_text: str | None = None
    plain_text: str | None = None
