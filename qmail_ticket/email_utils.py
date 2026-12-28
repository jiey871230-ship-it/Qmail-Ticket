"""邮件附件与正文提取工具"""
from __future__ import annotations

import base64
import email.header
import io
import os
import re
import zipfile
from email.message import EmailMessage

from qmail_ticket.models import AttachmentBundle


def decode_mime_str(value: str | None) -> str:
    """安全解码 RFC 2047 编码的邮件头/文件名字符串。"""
    if not value:
        return ""
    # 处理 RFC 2822 折叠换行（CRLF + 空白）
    cleaned = re.sub(r'\r?\n[\t ]+', ' ', str(value)).strip()
    try:
        parts = email.header.decode_header(cleaned)
    except Exception:
        return cleaned

    decoded_parts: list[str] = []
    for content, charset in parts:
        if isinstance(content, bytes):
            cs = (charset or 'utf-8').lower()
            if cs in ('gb2312', 'gbk', 'gb18030'):
                cs = 'gb18030'
            try:
                decoded_parts.append(content.decode(cs, errors='replace'))
            except LookupError:
                decoded_parts.append(content.decode('utf-8', errors='replace'))
        else:
            decoded_parts.append(str(content))
    return ''.join(decoded_parts).strip()


def _get_part_bytes(part) -> bytes | None:
    """安全获取 MIME part 的二进制内容。"""
    data = part.get_payload(decode=True)
    if data is None:
        raw = part.get_payload()
        if isinstance(raw, str):
            try:
                data = base64.b64decode(raw)
            except Exception:
                return None
    return data if isinstance(data, (bytes, bytearray)) else None


def _is_pdf_bytes(data: bytes) -> bool:
    if len(data) <= 100 or _is_zip_bytes(data):
        return False
    return data.lstrip()[:5] == b'%PDF-'


def _is_zip_bytes(data: bytes) -> bool:
    return len(data) > 22 and data[:4] in (b'PK\x03\x04', b'PK\x05\x06')


def _is_ofd_zip(data: bytes) -> bool:
    """判断 ZIP 字节流是否为 OFD 文件（包含 OFD.xml）。"""
    if not _is_zip_bytes(data):
        return False
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            names = {n.lower() for n in zf.namelist()}
            return 'ofd.xml' in names
    except Exception:
        return False


def _unpack_zip_recursive(data: bytes, bundle: AttachmentBundle,
                          prefix: str = "", depth: int = 0) -> None:
    """递归解压 ZIP，将内部的 PDF/OFD/XML 加入 bundle。"""
    if depth > 3:
        return
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                name = info.filename
                # 处理部分中文 ZIP 文件名编码（CP437 -> GBK）
                try:
                    if not (info.flag_bits & 0x800):
                        name = name.encode('cp437').decode('gb18030')
                except Exception:
                    pass
                base = os.path.basename(name)
                if not base or base.startswith('._') or '__MACOSX' in name:
                    continue
                try:
                    content = zf.read(info.filename)
                except Exception:
                    continue

                lower = base.lower()
                if lower.endswith('.pdf') or _is_pdf_bytes(content):
                    bundle.pdfs.append((base, content))
                elif lower.endswith('.ofd') or _is_ofd_zip(content):
                    bundle.ofds.append((base, content))
                elif lower.endswith('.xml'):
                    bundle.xmls.append((base, content))
                elif lower.endswith('.zip') and _is_zip_bytes(content):
                    _unpack_zip_recursive(content, bundle, prefix=base, depth=depth + 1)
    except Exception:
        pass


def extract_email_attachments(msg: EmailMessage) -> AttachmentBundle:
    """全面提取邮件中的所有 PDF、OFD、XML（含 ZIP 内文件）及 HTML/纯文本正文。"""
    bundle = AttachmentBundle()
    html_parts: list[str] = []
    plain_parts: list[str] = []

    for part in msg.walk():
        if part.is_multipart():
            continue

        ct = (part.get_content_type() or '').lower()
        cd = (part.get_content_disposition() or '').lower()
        fn = decode_mime_str(part.get_filename())
        fn_lower = fn.lower()

        # 正文提取
        if ct == 'text/html' and cd != 'attachment' and not fn_lower.endswith(('.pdf', '.ofd', '.zip', '.xml')):
            payload = _get_part_bytes(part)
            if payload:
                cs = (part.get_content_charset() or 'utf-8').lower()
                if cs in ('gb2312', 'gbk', 'gb18030'):
                    cs = 'gb18030'
                try:
                    html_parts.append(payload.decode(cs, errors='replace'))
                except LookupError:
                    html_parts.append(payload.decode('utf-8', errors='replace'))
            continue

        if ct == 'text/plain' and cd != 'attachment' and not fn_lower.endswith(('.pdf', '.ofd', '.zip', '.xml')):
            payload = _get_part_bytes(part)
            if payload:
                cs = (part.get_content_charset() or 'utf-8').lower()
                if cs in ('gb2312', 'gbk', 'gb18030'):
                    cs = 'gb18030'
                try:
                    plain_parts.append(payload.decode(cs, errors='replace'))
                except LookupError:
                    plain_parts.append(payload.decode('utf-8', errors='replace'))
            continue

        # 附件提取：支持 attachment / inline / 无 disposition
        is_candidate = (
            cd in ('attachment', 'inline')
            or bool(fn)
            or ct in (
                'application/pdf', 'application/zip', 'application/x-zip-compressed',
                'application/octet-stream', 'application/ofd', 'application/xml', 'text/xml',
            )
        )
        if not is_candidate:
            continue

        data = _get_part_bytes(part)
        if not data:
            continue

        if fn_lower.endswith('.ofd') or ct == 'application/ofd' or _is_ofd_zip(data):
            if _is_zip_bytes(data):
                bundle.ofds.append((fn or f"attachment_{len(bundle.ofds) + 1}.ofd", data))
        elif fn_lower.endswith('.zip') or ct in ('application/zip', 'application/x-zip-compressed') or _is_zip_bytes(data):
            if _is_zip_bytes(data):
                _unpack_zip_recursive(data, bundle, prefix=fn)
        elif fn_lower.endswith('.pdf') or ct == 'application/pdf' or _is_pdf_bytes(data):
            if _is_pdf_bytes(data):
                bundle.pdfs.append((fn or f"attachment_{len(bundle.pdfs) + 1}.pdf", data))
        elif fn_lower.endswith('.xml') or ct in ('application/xml', 'text/xml'):
            bundle.xmls.append((fn or f"attachment_{len(bundle.xmls) + 1}.xml", data))

    if html_parts:
        bundle.html_text = "\n".join(html_parts)
    if plain_parts:
        bundle.plain_text = "\n".join(plain_parts)

    return bundle


# ── 向后兼容包装函数 ──

def extract_12306_pdf(msg: EmailMessage) -> bytes | None:
    """兼容旧接口：返回邮件中的第一个 PDF 字节流。"""
    bundle = extract_email_attachments(msg)
    return bundle.pdfs[0][1] if bundle.pdfs else None


def extract_ctrip_pdfs(msg: EmailMessage) -> tuple[list[bytes], str | None]:
    """兼容旧接口：返回 ([pdf_bytes], html_text)。"""
    bundle = extract_email_attachments(msg)
    return [data for _, data in bundle.pdfs], bundle.html_text
