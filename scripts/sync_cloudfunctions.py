#!/usr/bin/env python3
"""将 qmail_ticket 核心源码同步到微信云函数目录，消除多份代码割裂问题。

用法:
    python3 scripts/sync_cloudfunctions.py
"""
from __future__ import annotations

import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC_ROOT = os.path.join(ROOT, "qmail_ticket")
TARGETS = [
    os.path.join(ROOT, "cloudfunctions", "fetchTickets"),
    os.path.join(ROOT, "cloudfunctions", "sendEmail"),
]

# (源相对路径, 目标相对路径)
FILE_MAP = [
    ("models.py", "models.py"),
    ("email_utils.py", "utils/email_utils.py"),
    ("pdf_utils.py", "utils/pdf_utils.py"),
    ("sources/base.py", "sources/base.py"),
    ("sources/imap.py", "sources/imap.py"),
    ("parsers/__init__.py", "parsers/__init__.py"),
    ("parsers/base.py", "parsers/base.py"),
    ("parsers/xbrl.py", "parsers/xbrl.py"),
    ("parsers/ocr.py", "parsers/ocr.py"),
    ("parsers/train_12306.py", "parsers/train_12306.py"),
    ("parsers/ctrip.py", "parsers/ctrip.py"),
    ("parsers/universal.py", "parsers/universal.py"),
]

IMPORT_REWRITES = [
    (r'\bfrom qmail_ticket\.email_utils import\b', 'from utils.email_utils import'),
    (r'\bfrom qmail_ticket\.pdf_utils import\b', 'from utils.pdf_utils import'),
    (r'\bfrom qmail_ticket\.models import\b', 'from models import'),
    (r'\bfrom qmail_ticket\.sources\.', 'from sources.'),
    (r'\bfrom qmail_ticket\.parsers\.', 'from parsers.'),
    (r'\bfrom qmail_ticket\.parsers import\b', 'from parsers import'),
    (r'\bfrom qmail_ticket\.sources import\b', 'from sources import'),
]


def rewrite_imports(content: str) -> str:
    for pattern, repl in IMPORT_REWRITES:
        content = re.sub(pattern, repl, content)
    return content


def sync() -> None:
    for target in TARGETS:
        for src_rel, dst_rel in FILE_MAP:
            src_path = os.path.join(SRC_ROOT, src_rel)
            dst_path = os.path.join(target, dst_rel)
            os.makedirs(os.path.dirname(dst_path), exist_ok=True)
            with open(src_path, "r", encoding="utf-8") as f:
                content = f.read()
            rewritten = rewrite_imports(content)
            with open(dst_path, "w", encoding="utf-8") as f:
                f.write(rewritten)
        print(f"已同步 {len(FILE_MAP)} 个文件 -> {os.path.relpath(target, ROOT)}")


if __name__ == "__main__":
    sync()
