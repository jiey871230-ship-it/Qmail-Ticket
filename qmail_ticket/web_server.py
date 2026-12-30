"""Qmail-Ticket 本地桌面 / 云端通用 Web 应用后端服务

零外部 Web 框架依赖（纯标准库 ThreadingHTTPServer），直接复用 qmail_ticket 核心引擎：
- 本地模式（local）：支持 QQ 邮箱 IMAP 与 Foxmail 本地邮件源、Finder 打开目录、本地配置记忆
- 云端模式（cloud）：仅启用 IMAP，提供会话级数据隔离、自动过期清理、可选访问口令保护
- 持久化历史提取任务与 manifest.json（兼容旧 local_output/ 历史目录）
- 支持在线核对/编辑/删除票据，自动重新生成 CSV 与合并打印版 print.pdf
- 支持打包下载 ZIP、SMTP 发送到报销邮箱，内置图文使用教程 (/guide)
"""
from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
import zipfile
from datetime import datetime
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlparse

import fitz
from PIL import Image

from qmail_ticket.config import get_imap_config, save_imap_config
from qmail_ticket.models import Ticket
from qmail_ticket.parsers import deduplicate_and_assign_names, get_parser
from qmail_ticket.sources import get_source

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")
OUTPUT_DIR = os.environ.get("QMAIL_DATA_DIR", "").strip() or os.path.join(ROOT, "local_output")
os.makedirs(OUTPUT_DIR, exist_ok=True)

TASK_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
SESSION_ID_RE = re.compile(r"^[0-9a-f]{16,32}$")
USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{2,32}$")
RESERVED_DATA_DIRS = frozenset({"sessions", "users"})
AUTH_COOKIE_NAME = "qmail_auth"
SESSION_COOKIE_NAME = "qmail_sid"
_PBKDF2_ITERATIONS = 120_000
_CLEANUP_INTERVAL_SECONDS = 600
_last_cleanup_ts = 0.0
_USERS_LOCK = threading.Lock()


def _parse_bool_env(raw: str | None, default: bool) -> bool:
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off")


def _build_app_config(
    mode: str | None = None,
    auth_enabled: bool | None = None,
    admin_user: str | None = None,
    admin_pass: str | None = None,
    auth_secret: str | None = None,
    retention_hours: int | None = None,
) -> dict:
    resolved_mode = (mode if mode is not None else os.environ.get("QMAIL_MODE", "local")).strip().lower()
    if resolved_mode not in ("local", "cloud"):
        resolved_mode = "local"
    resolved_auth = (
        bool(auth_enabled)
        if auth_enabled is not None
        else _parse_bool_env(os.environ.get("QMAIL_AUTH_ENABLED"), True)
    )
    resolved_admin_user = (
        admin_user if admin_user is not None else os.environ.get("QMAIL_ADMIN_USER", "admin")
    ).strip() or "admin"
    resolved_admin_pass = (
        admin_pass if admin_pass is not None else os.environ.get("QMAIL_ADMIN_PASS", "7758521")
    )
    if resolved_admin_pass == "":
        resolved_admin_pass = "7758521"
    resolved_secret = (
        auth_secret if auth_secret is not None else os.environ.get("QMAIL_AUTH_SECRET", "")
    ).strip()

    if retention_hours is None:
        raw_ret = os.environ.get("QMAIL_RETENTION_HOURS", "").strip()
        if raw_ret:
            try:
                resolved_ret = max(0, int(raw_ret))
            except ValueError:
                resolved_ret = 24 if resolved_mode == "cloud" else 0
        else:
            resolved_ret = 24 if resolved_mode == "cloud" else 0
    else:
        resolved_ret = max(0, int(retention_hours))

    return {
        "mode": resolved_mode,
        "auth_enabled": resolved_auth,
        "admin_user": resolved_admin_user,
        "admin_pass": resolved_admin_pass,
        "auth_secret": resolved_secret,
        "retention_hours": resolved_ret,
    }


APP_CONFIG = _build_app_config()


def _is_valid_task_id(task_id: str) -> bool:
    return bool(task_id and task_id not in RESERVED_DATA_DIRS and TASK_ID_RE.fullmatch(task_id))


def _hash_password(password: str, salt: str | None = None) -> tuple[str, str]:
    salt_hex = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        bytes.fromhex(salt_hex),
        _PBKDF2_ITERATIONS,
    )
    return salt_hex, digest.hex()


def _verify_password(password: str, salt: str, expected_hash: str) -> bool:
    if not salt or not expected_hash:
        return False
    try:
        _, computed = _hash_password(password, salt=salt)
    except Exception:
        return False
    return hmac.compare_digest(computed, expected_hash)


def _users_file_path() -> str:
    return os.path.join(OUTPUT_DIR, "users.json")


def _auth_secret_file_path() -> str:
    return os.path.join(OUTPUT_DIR, ".auth_secret")


def _get_auth_secret() -> bytes:
    configured = (APP_CONFIG.get("auth_secret") or "").strip()
    if configured:
        return configured.encode("utf-8")
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    secret_path = _auth_secret_file_path()
    with _USERS_LOCK:
        if os.path.isfile(secret_path):
            try:
                with open(secret_path, "r", encoding="utf-8") as f:
                    val = f.read().strip()
                if len(val) >= 32:
                    return val.encode("utf-8")
            except OSError:
                pass
        val = secrets.token_hex(32)
        tmp_path = secret_path + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            f.write(val)
        os.replace(tmp_path, secret_path)
        return val.encode("utf-8")


def _save_users_store(store: dict) -> None:
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    path = _users_file_path()
    tmp_path = path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(store, f, ensure_ascii=False, indent=2)
    os.replace(tmp_path, path)


def _ensure_users_store() -> dict:
    with _USERS_LOCK:
        path = _users_file_path()
        store: dict = {"users": {}}
        loaded = False
        if os.path.isfile(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict) and isinstance(data.get("users"), dict):
                    store = data
                    loaded = True
            except Exception:
                pass

        users = store["users"]
        admin_user = (APP_CONFIG.get("admin_user") or "admin").strip() or "admin"
        admin_pass = APP_CONFIG.get("admin_pass") or "7758521"
        dirty = not loaded
        if admin_user not in users:
            salt, pw_hash = _hash_password(admin_pass)
            users[admin_user] = {
                "username": admin_user,
                "role": "admin",
                "note": "系统管理员",
                "salt": salt,
                "passwordHash": pw_hash,
                "createdAt": datetime.now().strftime("%Y-%m-%d %H:%M"),
            }
            dirty = True
        elif users[admin_user].get("role") != "admin":
            users[admin_user]["role"] = "admin"
            dirty = True

        if dirty:
            _save_users_store(store)
        return store


def _public_user_dict(record: dict) -> dict:
    return {
        "username": record.get("username", ""),
        "role": record.get("role", "user"),
        "note": record.get("note", ""),
        "createdAt": record.get("createdAt", ""),
    }


def _sign_auth_cookie(username: str, role: str, ttl_seconds: int = 604800) -> str:
    exp = int(time.time()) + ttl_seconds
    raw_payload = f"{username}|{role}|{exp}".encode("utf-8")
    b64_payload = base64.urlsafe_b64encode(raw_payload).rstrip(b"=").decode("ascii")
    sig = hmac.new(_get_auth_secret(), b64_payload.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{b64_payload}.{sig}"


def _verify_auth_cookie(token: str) -> dict | None:
    if not token or "." not in token:
        return None
    parts = token.split(".", 1)
    if len(parts) != 2:
        return None
    b64_payload, sig = parts
    expected_sig = hmac.new(_get_auth_secret(), b64_payload.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected_sig):
        return None
    try:
        padding = "=" * (-len(b64_payload) % 4)
        decoded = base64.urlsafe_b64decode((b64_payload + padding).encode("ascii")).decode("utf-8")
        username, role, exp_s = decoded.split("|", 2)
        if int(exp_s) <= int(time.time()):
            return None
    except Exception:
        return None
    store = _ensure_users_store()
    record = store.get("users", {}).get(username)
    if not record:
        return None
    if record.get("role") != role:
        return None
    return _public_user_dict(record)


def _dir_latest_mtime(path: str) -> float:
    latest = 0.0
    try:
        latest = os.path.getmtime(path)
    except OSError:
        return 0.0
    for root_dir, dirs, files in os.walk(path):
        for name in dirs + files:
            try:
                mt = os.path.getmtime(os.path.join(root_dir, name))
                if mt > latest:
                    latest = mt
            except OSError:
                continue
    return latest


def _cleanup_expired_sessions(
    base_output_dir: str,
    retention_hours: int,
    force: bool = False,
) -> int:
    global _last_cleanup_ts
    if retention_hours <= 0:
        return 0
    now = time.time()
    if not force and (now - _last_cleanup_ts) < _CLEANUP_INTERVAL_SECONDS:
        return 0
    _last_cleanup_ts = now

    cutoff = now - retention_hours * 3600
    removed = 0

    sessions_root = os.path.join(base_output_dir, "sessions")
    if os.path.isdir(sessions_root):
        base_real = os.path.realpath(sessions_root)
        for name in os.listdir(sessions_root):
            full = os.path.join(sessions_root, name)
            real = os.path.realpath(full)
            if not real.startswith(base_real + os.sep) or not os.path.isdir(real):
                continue
            if _dir_latest_mtime(real) < cutoff:
                shutil.rmtree(real, ignore_errors=True)
                removed += 1

    users_root = os.path.join(base_output_dir, "users")
    if os.path.isdir(users_root):
        users_real = os.path.realpath(users_root)
        for uname in os.listdir(users_root):
            udir = os.path.realpath(os.path.join(users_root, uname))
            if not udir.startswith(users_real + os.sep) or not os.path.isdir(udir):
                continue
            for tid in os.listdir(udir):
                tdir = os.path.realpath(os.path.join(udir, tid))
                if not tdir.startswith(udir + os.sep) or not os.path.isdir(tdir):
                    continue
                if _dir_latest_mtime(tdir) < cutoff:
                    shutil.rmtree(tdir, ignore_errors=True)
                    removed += 1

    return removed


def _ticket_to_dict(t: Ticket, jpg_name: str = "", pdf_name: str = "") -> dict:
    return {
        "travelDate": t.travel_date,
        "carrier": t.carrier,
        "route": t.route,
        "amount": round(float(t.amount or 0.0), 2),
        "ticketType": t.ticket_type,
        "vehicle": t.vehicle,
        "item": t.item,
        "invoiceNo": t.invoice_no,
        "parseSource": t.parse_source,
        "status": t.status,
        "note": t.note,
        "fileStem": t.file_stem,
        "jpgName": jpg_name,
        "pdfName": pdf_name,
    }


def _pdf_to_jpg_bytes(pdf_bytes: bytes, dpi: int = 200) -> bytes:
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    pix = doc[0].get_pixmap(dpi=dpi)
    jpg_bytes = pix.tobytes("jpeg")
    doc.close()
    return jpg_bytes


def _generate_csv_file(tickets: list[dict], path: str) -> None:
    output = io.StringIO()
    w = csv.writer(output)
    w.writerow(["乘车日期", "交通工具", "车次/航班", "发到站", "项目", "票价", "状态"])
    total = 0.0
    for t in sorted(tickets, key=lambda x: (x.get("travelDate") or "9999-99-99", x.get("ticketType") or "")):
        amt = float(t.get("amount") or 0.0)
        status_cn = "待核对" if t.get("status") == "needs_review" else "正常"
        w.writerow([
            t.get("travelDate", ""),
            t.get("vehicle", ""),
            t.get("carrier", ""),
            t.get("route", ""),
            t.get("item", "票价"),
            f"{amt:.2f}",
            status_cn,
        ])
        total += amt
    w.writerow(["合计", "", "", "", "", f"{total:.2f}", ""])
    with open(path, "wb") as f:
        f.write(output.getvalue().encode("utf-8-sig"))


def _generate_print_pdf_file(tickets: list[dict], task_dir: str, out_path: str) -> None:
    A4_DPI = 200
    PAGE_W = int(210 / 25.4 * A4_DPI)
    PAGE_H = int(297 / 25.4 * A4_DPI)
    MARGIN = 72
    SPACING = 28

    train_images: list[Image.Image] = []
    flight_images: list[Image.Image] = []

    sorted_tickets = sorted(tickets, key=lambda x: x.get("travelDate") or "9999-99-99")
    for t in sorted_tickets:
        jpg_name = t.get("jpgName") or ""
        if not jpg_name:
            continue
        fpath = os.path.join(task_dir, jpg_name)
        if not os.path.isfile(fpath):
            continue
        try:
            img = Image.open(fpath)
            img.load()
            if t.get("ticketType") == "飞机":
                flight_images.append(img)
            else:
                train_images.append(img)
        except Exception:
            continue

    pages: list[Image.Image] = []

    def layout_images(imgs: list[Image.Image], cols: int, rows: int) -> None:
        per_page = cols * rows
        cell_w = (PAGE_W - 2 * MARGIN - (cols - 1) * SPACING) / cols
        cell_h = (PAGE_H - 2 * MARGIN - (rows - 1) * SPACING) / rows
        for i in range(0, len(imgs), per_page):
            page = Image.new("RGB", (PAGE_W, PAGE_H), "white")
            for j, img in enumerate(imgs[i:i + per_page]):
                img_ratio = img.width / img.height
                cell_ratio = cell_w / cell_h
                if img_ratio > cell_ratio:
                    new_w = cell_w
                    new_h = new_w / img_ratio
                else:
                    new_h = cell_h
                    new_w = new_h * img_ratio
                resized = img.resize((int(new_w), int(new_h)), Image.LANCZOS)
                col = j % cols
                row = j // cols
                x = MARGIN + col * (cell_w + SPACING) + (cell_w - new_w) / 2
                y = MARGIN + row * (cell_h + SPACING) + (cell_h - new_h) / 2
                page.paste(resized, (int(x), int(y)))
            pages.append(page)

    if train_images:
        layout_images(train_images, cols=2, rows=4)
    if flight_images:
        layout_images(flight_images, cols=1, rows=3)

    if pages:
        for p in pages:
            p.info["dpi"] = (A4_DPI, A4_DPI)
        buf = io.BytesIO()
        pages[0].save(buf, save_all=True, append_images=pages[1:], format="PDF")
        with open(out_path, "wb") as f:
            f.write(buf.getvalue())
    elif os.path.exists(out_path):
        os.remove(out_path)


def _compute_summary(tickets: list[dict]) -> dict:
    total = round(sum(float(t.get("amount") or 0.0) for t in tickets), 2)
    train_cnt = sum(1 for t in tickets if t.get("ticketType") == "火车")
    flight_cnt = sum(1 for t in tickets if t.get("ticketType") == "飞机")
    train_amt = round(sum(float(t.get("amount") or 0.0) for t in tickets if t.get("ticketType") == "火车"), 2)
    flight_amt = round(sum(float(t.get("amount") or 0.0) for t in tickets if t.get("ticketType") == "飞机"), 2)
    review_cnt = sum(1 for t in tickets if t.get("status") == "needs_review")
    xbrl_cnt = sum(1 for t in tickets if (t.get("parseSource") or "").startswith("xbrl"))
    return {
        "count": len(tickets),
        "totalAmount": total,
        "trainCount": train_cnt,
        "flightCount": flight_cnt,
        "trainAmount": train_amt,
        "flightAmount": flight_amt,
        "needsReviewCount": review_cnt,
        "xbrlCount": xbrl_cnt,
    }


def _load_task_manifest(task_id: str, base_dir: str | None = None) -> dict | None:
    if not _is_valid_task_id(task_id):
        return None
    root_dir = base_dir if base_dir is not None else OUTPUT_DIR
    task_dir = os.path.join(root_dir, task_id)
    if not os.path.isdir(task_dir):
        return None
    manifest_path = os.path.join(task_dir, "manifest.json")
    if os.path.isfile(manifest_path):
        try:
            with open(manifest_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            data["summary"] = _compute_summary(data.get("tickets", []))
            return data
        except Exception:
            pass

    # 兼容旧版 local_output/<task_id>/ticket_summary.csv（无 manifest.json 的历史批次）
    csv_path = os.path.join(task_dir, "ticket_summary.csv")
    if not os.path.isfile(csv_path):
        return None

    tickets: list[dict] = []
    jpg_files = {fn for fn in os.listdir(task_dir) if fn.lower().endswith(".jpg")}
    pdf_files = {fn for fn in os.listdir(task_dir) if fn.lower().endswith(".pdf") and fn != "print.pdf"}
    try:
        with open(csv_path, "r", encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                tdate = (row.get("乘车日期") or "").strip()
                if not tdate or tdate == "合计":
                    continue
                vehicle = (row.get("交通工具") or "").strip()
                carrier = (row.get("车次/航班") or "").strip()
                route = (row.get("发到站") or "").strip()
                amount = float((row.get("票价") or "0").strip() or 0)
                is_plane = vehicle == "飞机"
                suffix = "-机票" if is_plane else ""
                stem = f"{tdate}-{route}{suffix}"
                jpg_name = f"{stem}.jpg" if f"{stem}.jpg" in jpg_files else ""
                pdf_name = f"{stem}.pdf" if f"{stem}.pdf" in pdf_files else ""
                tickets.append({
                    "travelDate": tdate,
                    "carrier": carrier,
                    "route": route,
                    "amount": round(amount, 2),
                    "ticketType": "飞机" if is_plane else "火车",
                    "vehicle": vehicle or ("飞机" if is_plane else "火车"),
                    "item": "机票" if is_plane else "票价",
                    "invoiceNo": "",
                    "parseSource": "legacy",
                    "status": "ok",
                    "note": "",
                    "fileStem": stem,
                    "jpgName": jpg_name,
                    "pdfName": pdf_name,
                })
    except Exception:
        return None

    mtime = datetime.fromtimestamp(os.path.getmtime(csv_path)).strftime("%Y-%m-%d %H:%M")
    return {
        "taskId": task_id,
        "createdAt": mtime,
        "source": "imap",
        "startDate": "",
        "endDate": "",
        "tickets": tickets,
        "summary": _compute_summary(tickets),
        "diagnostics": {
            "scannedEmails": 0,
            "matchedEmails": 0,
            "parsedCount": len(tickets),
            "needsReviewCount": 0,
            "parseErrors": [],
        },
    }


def _save_task_manifest(task_id: str, manifest: dict, base_dir: str | None = None) -> None:
    if not _is_valid_task_id(task_id):
        return
    root_dir = base_dir if base_dir is not None else OUTPUT_DIR
    task_dir = os.path.join(root_dir, task_id)
    os.makedirs(task_dir, exist_ok=True)
    manifest["summary"] = _compute_summary(manifest.get("tickets", []))
    with open(os.path.join(task_dir, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)


def _rebuild_task_outputs(task_id: str, manifest: dict, base_dir: str | None = None) -> None:
    root_dir = base_dir if base_dir is not None else OUTPUT_DIR
    task_dir = os.path.join(root_dir, task_id)
    tickets = manifest.get("tickets", [])
    _generate_csv_file(tickets, os.path.join(task_dir, "ticket_summary.csv"))
    _generate_print_pdf_file(tickets, task_dir, os.path.join(task_dir, "print.pdf"))
    _save_task_manifest(task_id, manifest, base_dir=root_dir)


def _build_task_zip_bytes(task_id: str, manifest: dict, base_dir: str | None = None) -> bytes:
    root_dir = base_dir if base_dir is not None else OUTPUT_DIR
    task_dir = os.path.join(root_dir, task_id)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for t in manifest.get("tickets", []):
            jpg_name = t.get("jpgName")
            if jpg_name:
                p = os.path.join(task_dir, jpg_name)
                if os.path.isfile(p):
                    zf.write(p, f"jpgs/{jpg_name}")
            pdf_name = t.get("pdfName")
            if pdf_name:
                p = os.path.join(task_dir, pdf_name)
                if os.path.isfile(p):
                    zf.write(p, f"pdfs/{pdf_name}")
        for extra in ("ticket_summary.csv", "print.pdf"):
            p = os.path.join(task_dir, extra)
            if os.path.isfile(p):
                zf.write(p, extra)
    return buf.getvalue()


class AppHandler(BaseHTTPRequestHandler):
    """Qmail-Ticket 本地桌面 / 云端 Web App 请求处理器"""

    def log_message(self, fmt, *args):
        # 简洁日志
        sys.stdout.write(f"[web] {args[0]}\n")
        sys.stdout.flush()

    def _is_cloud(self) -> bool:
        return APP_CONFIG.get("mode") == "cloud"

    def _parse_cookies(self) -> dict[str, str]:
        raw = self.headers.get("Cookie", "")
        if not raw:
            return {}
        cookie = SimpleCookie()
        try:
            cookie.load(raw)
        except Exception:
            return {}
        return {k: m.value for k, m in cookie.items()}

    def _queue_cookie(self, value: str) -> None:
        if not hasattr(self, "_pending_cookies"):
            self._pending_cookies = []
        self._pending_cookies.append(value)

    def _auth_enabled(self) -> bool:
        return bool(APP_CONFIG.get("auth_enabled", True))

    def _current_user(self) -> dict | None:
        if not self._auth_enabled():
            return None
        cookies = self._parse_cookies()
        token = cookies.get(AUTH_COOKIE_NAME, "")
        return _verify_auth_cookie(token)

    def _is_authenticated(self) -> bool:
        if not self._auth_enabled():
            return True
        return self._current_user() is not None

    def _require_auth(self) -> bool:
        if self._is_authenticated():
            return True
        self._json_response(401, {"error": "请先登录", "authRequired": True})
        return False

    def _require_admin(self) -> bool:
        if not self._require_auth():
            return False
        user = self._current_user()
        if not user or user.get("role") != "admin":
            self._json_response(403, {"error": "仅管理员可访问账号管理后台"})
            return False
        return True

    def _ensure_session_id(self) -> str:
        cookies = self._parse_cookies()
        sid = cookies.get(SESSION_COOKIE_NAME, "")
        if sid and SESSION_ID_RE.fullmatch(sid):
            return sid
        sid = secrets.token_hex(12)
        self._queue_cookie(
            f"{SESSION_COOKIE_NAME}={sid}; Path=/; HttpOnly; SameSite=Lax; Max-Age=2592000"
        )
        return sid

    def _get_user_output_dir(self) -> str:
        if not self._is_cloud():
            os.makedirs(OUTPUT_DIR, exist_ok=True)
            return OUTPUT_DIR
        user = self._current_user()
        if user and user.get("username"):
            safe_name = user["username"]
            user_dir = os.path.join(OUTPUT_DIR, "users", safe_name)
        else:
            sid = self._ensure_session_id()
            user_dir = os.path.join(OUTPUT_DIR, "sessions", sid)
        os.makedirs(user_dir, exist_ok=True)
        return user_dir

    def _meta_payload(self) -> dict:
        is_cloud = self._is_cloud()
        auth_enabled = self._auth_enabled()
        user = self._current_user() if auth_enabled else None
        return {
            "app": "qmail-ticket",
            "mode": APP_CONFIG.get("mode", "local"),
            "features": {
                "foxmail": not is_cloud,
                "openFolder": not is_cloud,
                "serverConfigPersistence": not is_cloud,
            },
            "authRequired": auth_enabled,
            "authenticated": (user is not None) if auth_enabled else True,
            "user": user,
            "retentionHours": int(APP_CONFIG.get("retention_hours", 0) or 0),
        }

    def do_OPTIONS(self):
        self.send_response(200)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    def do_GET(self):
        self._pending_cookies = []
        parsed = urlparse(self.path)
        path = unquote(parsed.path)

        if path in ("/", "/index.html", "/guide", "/guide/"):
            self._serve_file(os.path.join(WEB_DIR, "index.html"), "text/html; charset=utf-8")
            return

        if path == "/api/health":
            self._json_response(200, {"app": "qmail-ticket", "status": "ok"})
            return

        if path == "/api/meta":
            self._json_response(200, self._meta_payload())
            return

        if path == "/api/auth/status":
            auth_enabled = self._auth_enabled()
            user = self._current_user() if auth_enabled else None
            self._json_response(200, {
                "required": auth_enabled,
                "authenticated": (user is not None) if auth_enabled else True,
                "user": user,
            })
            return

        if path == "/api/admin/users":
            if not self._require_admin():
                return
            store = _ensure_users_store()
            records = list(store.get("users", {}).values())
            records.sort(key=lambda u: (0 if u.get("role") == "admin" else 1, u.get("createdAt", "")), reverse=False)
            admin_items = [_public_user_dict(u) for u in records if u.get("role") == "admin"]
            user_items = sorted(
                [_public_user_dict(u) for u in records if u.get("role") != "admin"],
                key=lambda u: u.get("createdAt", ""),
                reverse=True,
            )
            self._json_response(200, {"users": admin_items + user_items})
            return

        if path.startswith("/api/") or path.startswith("/output/"):
            if not self._require_auth():
                return

        if path == "/api/config":
            if self._is_cloud():
                self._json_response(200, {
                    "email": "",
                    "code": "",
                    "hasSaved": False,
                    "cloudMode": True,
                })
                return
            cfg = get_imap_config() or {}
            self._json_response(200, {
                "email": cfg.get("email", ""),
                "code": cfg.get("code", ""),
                "hasSaved": bool(cfg.get("email") and cfg.get("code")),
                "cloudMode": False,
            })
            return

        if path == "/api/tasks":
            if self._is_cloud():
                _cleanup_expired_sessions(OUTPUT_DIR, int(APP_CONFIG.get("retention_hours", 0) or 0))
            user_dir = self._get_user_output_dir()
            tasks = []
            if os.path.isdir(user_dir):
                entries = sorted(
                    os.listdir(user_dir),
                    key=lambda name: os.path.getmtime(os.path.join(user_dir, name)),
                    reverse=True,
                )
                for tid in entries:
                    if not _is_valid_task_id(tid):
                        continue
                    m = _load_task_manifest(tid, base_dir=user_dir)
                    if m and m.get("tickets"):
                        tasks.append({
                            "taskId": tid,
                            "createdAt": m.get("createdAt", ""),
                            "source": m.get("source", "imap"),
                            "startDate": m.get("startDate", ""),
                            "endDate": m.get("endDate", ""),
                            "summary": m["summary"],
                        })
            self._json_response(200, {"tasks": tasks})
            return

        if path.startswith("/api/tasks/"):
            tid = path[len("/api/tasks/"):].strip("/")
            user_dir = self._get_user_output_dir()
            m = _load_task_manifest(tid, base_dir=user_dir)
            if not m:
                self._json_response(404, {"error": "批次不存在"})
                return
            self._json_response(200, m)
            return

        if path.startswith("/api/download/"):
            parts = path[len("/api/download/"):].split("/", 1)
            if len(parts) != 2:
                self._json_response(400, {"error": "无效下载路径"})
                return
            tid, kind = parts
            user_dir = self._get_user_output_dir()
            m = _load_task_manifest(tid, base_dir=user_dir)
            if not m:
                self._json_response(404, {"error": "批次不存在"})
                return
            task_dir = os.path.join(user_dir, tid)
            if kind == "zip":
                data = _build_task_zip_bytes(tid, m, base_dir=user_dir)
                self._send_bytes(data, "application/zip", download_name=f"tickets-{tid}.zip")
                return
            if kind == "csv":
                p = os.path.join(task_dir, "ticket_summary.csv")
                if os.path.isfile(p):
                    self._serve_file(p, "text/csv; charset=utf-8", download_name=f"ticket_summary-{tid}.csv")
                    return
            if kind == "print.pdf":
                p = os.path.join(task_dir, "print.pdf")
                if os.path.isfile(p):
                    self._serve_file(p, "application/pdf", download_name=f"print-{tid}.pdf")
                    return
            self._json_response(404, {"error": "文件不存在"})
            return

        if path.startswith("/output/"):
            rel = path[len("/output/"):].lstrip("/")
            user_dir = self._get_user_output_dir()
            base_real = os.path.realpath(user_dir)
            full = os.path.realpath(os.path.join(user_dir, rel))
            if not full.startswith(base_real + os.sep) or not os.path.isfile(full):
                self._json_response(404, {"error": "File not found"})
                return
            lower = full.lower()
            ct = (
                "image/jpeg" if lower.endswith((".jpg", ".jpeg"))
                else "application/pdf" if lower.endswith(".pdf")
                else "text/csv; charset=utf-8" if lower.endswith(".csv")
                else "application/octet-stream"
            )
            self._serve_file(full, ct)
            return

        self._json_response(404, {"error": "Not found"})

    def do_POST(self):
        self._pending_cookies = []
        path = unquote(urlparse(self.path).path)
        body = self._read_body()

        if path == "/api/auth/login":
            if not self._auth_enabled():
                self._json_response(200, {"ok": True, "user": None})
                return
            username = str(body.get("username") or "").strip()
            password = str(body.get("password") or "")
            if not username or not password:
                self._json_response(400, {"error": "请输入用户名和密码"})
                return
            store = _ensure_users_store()
            record = store.get("users", {}).get(username)
            if not record or not _verify_password(password, record.get("salt", ""), record.get("passwordHash", "")):
                self._json_response(401, {"error": "用户名或密码错误"})
                return
            pub_user = _public_user_dict(record)
            token = _sign_auth_cookie(pub_user["username"], pub_user["role"])
            self._queue_cookie(
                f"{AUTH_COOKIE_NAME}={token}; Path=/; HttpOnly; SameSite=Lax; Max-Age=604800"
            )
            self._json_response(200, {"ok": True, "user": pub_user})
            return

        if path == "/api/auth/logout":
            self._queue_cookie(
                f"{AUTH_COOKIE_NAME}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"
            )
            self._json_response(200, {"ok": True})
            return

        if path == "/api/admin/users":
            if not self._require_admin():
                return
            self._handle_admin_create_user(body)
            return

        if path.startswith("/api/admin/users/") and path.endswith("/password"):
            if not self._require_admin():
                return
            parts = path.strip("/").split("/")
            if len(parts) == 5 and parts[0:3] == ["api", "admin", "users"] and parts[4] == "password":
                self._handle_admin_reset_password(parts[3], body)
                return
            self._json_response(404, {"error": "Not found"})
            return

        if path.startswith("/api/"):
            if not self._require_auth():
                return

        if path == "/api/config":
            if self._is_cloud():
                self._json_response(200, {"ok": True, "persisted": False})
                return
            email_addr = (body.get("email") or "").strip()
            code = "".join((body.get("code") or "").split())
            if email_addr and code:
                save_imap_config(email_addr, code)
            self._json_response(200, {"ok": True, "persisted": True})
            return

        if path in ("/api/fetch", "/api/fetchTickets"):
            self._handle_fetch(body)
            return

        if path == "/api/send-email":
            self._handle_send_email(body)
            return

        if path == "/api/tasks/clear":
            self._handle_clear_all_tasks()
            return

        # 更新单条票据信息: POST /api/tasks/<tid>/tickets/<idx>
        if path.startswith("/api/tasks/") and "/tickets/" in path:
            parts = path.strip("/").split("/")
            if len(parts) == 5 and parts[0] == "api" and parts[1] == "tasks" and parts[3] == "tickets":
                try:
                    idx = int(parts[4])
                except ValueError:
                    self._json_response(400, {"error": "无效的票据索引"})
                    return
                self._handle_update_ticket(parts[2], idx, body)
                return

        # 打开 Finder 文件夹: POST /api/tasks/<tid>/open-folder
        if path.startswith("/api/tasks/") and path.endswith("/open-folder"):
            if self._is_cloud():
                self._json_response(400, {"error": "云端模式不支持打开本地 Finder，请直接下载文件"})
                return
            parts = path.strip("/").split("/")
            if len(parts) == 4 and _is_valid_task_id(parts[2]):
                user_dir = self._get_user_output_dir()
                task_dir = os.path.join(user_dir, parts[2])
                if os.path.isdir(task_dir):
                    try:
                        subprocess.Popen(["open", task_dir])
                    except Exception:
                        pass
                    self._json_response(200, {"ok": True, "path": task_dir})
                    return
                self._json_response(404, {"error": "目录不存在"})
                return

        self._json_response(404, {"error": "Not found"})

    def do_DELETE(self):
        self._pending_cookies = []
        path = unquote(urlparse(self.path).path)
        if path.startswith("/api/admin/users/"):
            if not self._require_admin():
                return
            username = path[len("/api/admin/users/"):].strip("/")
            if username and "/" not in username:
                self._handle_admin_delete_user(username)
                return
            self._json_response(404, {"error": "Not found"})
            return
        if path.startswith("/api/"):
            if not self._require_auth():
                return
        if path == "/api/tasks":
            self._handle_clear_all_tasks()
            return
        if path.startswith("/api/tasks/") and "/tickets/" in path:
            parts = path.strip("/").split("/")
            if len(parts) == 5 and parts[0] == "api" and parts[1] == "tasks" and parts[3] == "tickets":
                try:
                    idx = int(parts[4])
                except ValueError:
                    self._json_response(400, {"error": "无效的票据索引"})
                    return
                self._handle_delete_ticket(parts[2], idx)
                return
        if path.startswith("/api/tasks/"):
            tid = path[len("/api/tasks/"):].strip("/")
            if tid and "/" not in tid:
                self._handle_delete_task(tid)
                return
        self._json_response(404, {"error": "Not found"})

    # ── 管理员账号管理 ──

    def _handle_admin_create_user(self, body: dict) -> None:
        username = str(body.get("username") or "").strip()
        password = str(body.get("password") or "")
        note = str(body.get("note") or "").strip()[:60]

        if not USERNAME_RE.fullmatch(username):
            self._json_response(400, {"error": "用户名需为 2-32 位字母、数字、点、下划线或短横线"})
            return
        if len(password) < 4:
            self._json_response(400, {"error": "密码长度至少为 4 位"})
            return

        store = _ensure_users_store()
        with _USERS_LOCK:
            if username in store["users"]:
                self._json_response(400, {"error": "该用户名已存在"})
                return
            salt, pw_hash = _hash_password(password)
            record = {
                "username": username,
                "role": "user",
                "note": note,
                "salt": salt,
                "passwordHash": pw_hash,
                "createdAt": datetime.now().strftime("%Y-%m-%d %H:%M"),
            }
            store["users"][username] = record
            _save_users_store(store)
        self._json_response(201, {"ok": True, "user": _public_user_dict(record)})

    def _handle_admin_reset_password(self, username: str, body: dict) -> None:
        password = str(body.get("password") or "")
        if len(password) < 4:
            self._json_response(400, {"error": "新密码长度至少为 4 位"})
            return
        store = _ensure_users_store()
        with _USERS_LOCK:
            record = store["users"].get(username)
            if not record:
                self._json_response(404, {"error": "账号不存在"})
                return
            if record.get("role") == "admin":
                self._json_response(400, {"error": "请通过环境变量修改管理员密码"})
                return
            salt, pw_hash = _hash_password(password)
            record["salt"] = salt
            record["passwordHash"] = pw_hash
            _save_users_store(store)
        self._json_response(200, {"ok": True, "user": _public_user_dict(record)})

    def _handle_admin_delete_user(self, username: str) -> None:
        store = _ensure_users_store()
        with _USERS_LOCK:
            record = store["users"].get(username)
            if not record:
                self._json_response(404, {"error": "账号不存在"})
                return
            if record.get("role") == "admin":
                self._json_response(400, {"error": "不能删除管理员账号"})
                return
            del store["users"][username]
            _save_users_store(store)
        self._json_response(200, {"ok": True, "deleted": username})

    # ── 业务处理 ──

    def _handle_fetch(self, body: dict) -> None:
        source_type = (body.get("source") or "imap").strip().lower()
        email_addr = (body.get("email") or "").strip()
        code = "".join((body.get("code") or "").split())
        start_s = (body.get("startDate") or "").strip()
        end_s = (body.get("endDate") or "").strip()
        remember = body.get("remember", True)

        if self._is_cloud() and source_type == "foxmail":
            self._json_response(400, {"error": "云端部署不支持读取本机 Foxmail，请使用 QQ 邮箱 IMAP"})
            return

        if source_type == "imap" and (not email_addr or not code):
            self._json_response(400, {"error": "请输入 QQ 邮箱地址与授权码"})
            return

        if source_type == "imap" and remember and not self._is_cloud():
            try:
                save_imap_config(email_addr, code)
            except Exception:
                pass

        try:
            sd = datetime.strptime(start_s, "%Y-%m-%d") if start_s else None
            ed = datetime.strptime(end_s, "%Y-%m-%d").replace(hour=23, minute=59, second=59) if end_s else None
        except ValueError:
            self._json_response(400, {"error": "日期格式应为 YYYY-MM-DD"})
            return

        if self._is_cloud():
            _cleanup_expired_sessions(OUTPUT_DIR, int(APP_CONFIG.get("retention_hours", 0) or 0))
        user_dir = self._get_user_output_dir()
        task_id = str(uuid.uuid4())[:8]
        task_dir = os.path.join(user_dir, task_id)

        try:
            if source_type == "foxmail":
                source = get_source("foxmail")
            else:
                source = get_source("imap", email=email_addr, code=code, timeout=60)

            source.connect()
            raw_emails = source.search(sd, ed)
            source.disconnect()

            scanned_emails = getattr(source, "last_stats", {}).get("scanned_emails", 0)
            raw_results = []
            parse_errors = []

            for raw in raw_emails:
                parser = get_parser(raw)
                if not parser:
                    continue
                try:
                    results = parser.parse(raw)
                except Exception as e:
                    parse_errors.append(f"{raw.subject[:30]}: {e}")
                    continue
                if results:
                    raw_results.extend(results)

            deduped = deduplicate_and_assign_names(raw_results)

            if not deduped:
                self._json_response(200, {
                    "taskId": "",
                    "createdAt": datetime.now().strftime("%Y-%m-%d %H:%M"),
                    "source": source_type,
                    "startDate": start_s,
                    "endDate": end_s,
                    "tickets": [],
                    "summary": _compute_summary([]),
                    "diagnostics": {
                        "scannedEmails": scanned_emails,
                        "matchedEmails": len(raw_emails),
                        "parsedCount": 0,
                        "needsReviewCount": 0,
                        "parseErrors": parse_errors,
                    },
                })
                return

            os.makedirs(task_dir, exist_ok=True)
            all_tickets: list[dict] = []

            for pdf_bytes, pdf_name, tickets in deduped:
                jpg_name = os.path.splitext(pdf_name)[0] + ".jpg"
                try:
                    jpg_bytes = _pdf_to_jpg_bytes(pdf_bytes, dpi=200)
                    with open(os.path.join(task_dir, jpg_name), "wb") as f:
                        f.write(jpg_bytes)
                except Exception:
                    jpg_name = ""

                with open(os.path.join(task_dir, pdf_name), "wb") as f:
                    f.write(pdf_bytes)

                for t in tickets:
                    all_tickets.append(_ticket_to_dict(t, jpg_name=jpg_name, pdf_name=pdf_name))

            manifest = {
                "taskId": task_id,
                "createdAt": datetime.now().strftime("%Y-%m-%d %H:%M"),
                "source": source_type,
                "startDate": start_s,
                "endDate": end_s,
                "tickets": all_tickets,
                "summary": _compute_summary(all_tickets),
                "diagnostics": {
                    "scannedEmails": scanned_emails,
                    "matchedEmails": len(raw_emails),
                    "parsedCount": len(all_tickets),
                    "needsReviewCount": sum(1 for t in all_tickets if t.get("status") == "needs_review"),
                    "parseErrors": parse_errors,
                },
            }
            _rebuild_task_outputs(task_id, manifest, base_dir=user_dir)
            self._json_response(200, manifest)

        except Exception as e:
            self._json_response(500, {"error": str(e)})

    def _handle_update_ticket(self, task_id: str, idx: int, body: dict) -> None:
        user_dir = self._get_user_output_dir()
        manifest = _load_task_manifest(task_id, base_dir=user_dir)
        if not manifest:
            self._json_response(404, {"error": "批次不存在"})
            return
        tickets = manifest.get("tickets", [])
        if idx < 0 or idx >= len(tickets):
            self._json_response(400, {"error": "票据索引越界"})
            return

        t = tickets[idx]
        for key in ("travelDate", "carrier", "route", "ticketType", "vehicle", "item", "note"):
            if key in body:
                t[key] = str(body[key]).strip()
        if "amount" in body:
            try:
                t["amount"] = round(float(body["amount"]), 2)
            except (TypeError, ValueError):
                pass
        t["status"] = "ok"
        t["note"] = ""

        _rebuild_task_outputs(task_id, manifest, base_dir=user_dir)
        self._json_response(200, manifest)

    def _handle_delete_ticket(self, task_id: str, idx: int) -> None:
        user_dir = self._get_user_output_dir()
        manifest = _load_task_manifest(task_id, base_dir=user_dir)
        if not manifest:
            self._json_response(404, {"error": "批次不存在"})
            return
        tickets = manifest.get("tickets", [])
        if idx < 0 or idx >= len(tickets):
            self._json_response(400, {"error": "票据索引越界"})
            return

        tickets.pop(idx)
        _rebuild_task_outputs(task_id, manifest, base_dir=user_dir)
        self._json_response(200, manifest)

    def _dir_size(self, path: str) -> int:
        total = 0
        for root_dir, _, files in os.walk(path):
            for fn in files:
                try:
                    total += os.path.getsize(os.path.join(root_dir, fn))
                except OSError:
                    pass
        return total

    def _handle_delete_task(self, task_id: str) -> None:
        if not _is_valid_task_id(task_id):
            self._json_response(404, {"error": "历史批次不存在"})
            return
        user_dir = self._get_user_output_dir()
        base = os.path.realpath(user_dir)
        target = os.path.realpath(os.path.join(user_dir, task_id))
        if target == base or not target.startswith(base + os.sep) or not os.path.isdir(target):
            self._json_response(404, {"error": "历史批次不存在"})
            return
        freed = self._dir_size(target)
        shutil.rmtree(target, ignore_errors=True)
        self._json_response(200, {
            "ok": True,
            "deletedTaskId": task_id,
            "freedBytes": freed,
        })

    def _handle_clear_all_tasks(self) -> None:
        user_dir = self._get_user_output_dir()
        removed = 0
        freed = 0
        if os.path.isdir(user_dir):
            for name in os.listdir(user_dir):
                if not self._is_cloud() and name in RESERVED_DATA_DIRS:
                    continue
                if not _is_valid_task_id(name):
                    continue
                full = os.path.join(user_dir, name)
                if os.path.isdir(full):
                    freed += self._dir_size(full)
                    shutil.rmtree(full, ignore_errors=True)
                    removed += 1
        self._json_response(200, {
            "ok": True,
            "removedCount": removed,
            "freedBytes": freed,
        })

    def _handle_send_email(self, body: dict) -> None:
        import smtplib
        from email import encoders
        from email.mime.base import MIMEBase
        from email.mime.multipart import MIMEMultipart
        from email.mime.text import MIMEText

        task_id = (body.get("taskId") or "").strip()
        email_addr = (body.get("email") or "").strip()
        auth_code = "".join((body.get("code") or "").split())
        to_address = (body.get("toAddress") or "").strip()

        if not all([task_id, email_addr, auth_code, to_address]):
            self._json_response(400, {"error": "请填写完整的发件邮箱、授权码和收件邮箱"})
            return

        user_dir = self._get_user_output_dir()
        manifest = _load_task_manifest(task_id, base_dir=user_dir)
        if not manifest or not manifest.get("tickets"):
            self._json_response(400, {"error": "当前批次没有可发送的票据"})
            return

        try:
            zip_bytes = _build_task_zip_bytes(task_id, manifest, base_dir=user_dir)
            s = manifest["summary"]
            msg = MIMEMultipart()
            msg["From"] = email_addr
            msg["To"] = to_address
            msg["Subject"] = f"车票管家 - 报销票据汇总（共 {s['count']} 张，¥{s['totalAmount']:.2f}）"
            msg.attach(MIMEText(
                f"附件包含本次提取的 {s['count']} 张报销凭证（合计 ¥{s['totalAmount']:.2f}），"
                f"内含高清 JPG、原件 PDF、ticket_summary.csv 汇总表及合并排版 print.pdf。",
                "plain", "utf-8",
            ))

            part = MIMEBase("application", "zip")
            part.set_payload(zip_bytes)
            encoders.encode_base64(part)
            part.add_header("Content-Disposition", "attachment", filename=("utf-8", "", f"tickets-{task_id}.zip"))
            msg.attach(part)

            with smtplib.SMTP_SSL("smtp.qq.com", 465, timeout=60) as server:
                server.login(email_addr, auth_code)
                server.send_message(msg)

            self._json_response(200, {"success": True, "to": to_address})
        except Exception as e:
            self._json_response(500, {"error": str(e)})

    # ── 工具方法 ──

    def _read_body(self) -> dict:
        length = int(self.headers.get("Content-Length", 0))
        if length <= 0:
            return {}
        try:
            return json.loads(self.rfile.read(length))
        except Exception:
            return {}

    def _emit_pending_cookies(self) -> None:
        for hdr in getattr(self, "_pending_cookies", []):
            self.send_header("Set-Cookie", hdr)

    def _json_response(self, code: int, data: dict) -> None:
        payload = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self._emit_pending_cookies()
        self.end_headers()
        self.wfile.write(payload)

    def _send_bytes(self, data: bytes, content_type: str, download_name: str | None = None) -> None:
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        if download_name:
            self.send_header("Content-Disposition", f'attachment; filename="{download_name}"')
        self._emit_pending_cookies()
        self.end_headers()
        self.wfile.write(data)

    def _serve_file(self, path: str, content_type: str, download_name: str | None = None) -> None:
        with open(path, "rb") as f:
            data = f.read()
        self._send_bytes(data, content_type, download_name=download_name)


PORT_FILE = "/tmp/qmail-ticket-port"


def _find_free_port(preferred: int = 18765) -> int:
    for port in (preferred, *range(preferred + 1, preferred + 50)):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    return 0


def run_server(
    host: str = "127.0.0.1",
    port: int = 18765,
    mode: str = "local",
    data_dir: str | None = None,
    open_browser: bool = True,
) -> None:
    global OUTPUT_DIR, APP_CONFIG
    APP_CONFIG = _build_app_config(mode=mode)
    if data_dir:
        OUTPUT_DIR = os.path.abspath(data_dir)
    os.makedirs(OUTPUT_DIR, exist_ok=True)

    is_cloud = APP_CONFIG["mode"] == "cloud"
    if is_cloud:
        open_browser = False
        actual_port = port
        server = ThreadingHTTPServer((host, actual_port), AppHandler)
        actual_port = server.server_address[1]
        url = f"http://{host}:{actual_port}"
    else:
        actual_port = _find_free_port(port)
        server = ThreadingHTTPServer((host, actual_port), AppHandler)
        actual_port = server.server_address[1]
        url = f"http://127.0.0.1:{actual_port}"
        try:
            with open(PORT_FILE, "w", encoding="utf-8") as f:
                f.write(str(actual_port))
        except Exception:
            pass

    print("=" * 56)
    print(f"  车票管家 · Qmail-Ticket Web 服务已启动 ({APP_CONFIG['mode']} 模式)")
    print(f"  监听地址: {url}")
    print(f"  数据目录: {OUTPUT_DIR}")
    if APP_CONFIG["auth_enabled"]:
        _ensure_users_store()
        print(f"  登录鉴权: 已启用（管理员账号: {APP_CONFIG['admin_user']}）")
    else:
        print("  登录鉴权: 已关闭 (QMAIL_AUTH_ENABLED=0)")
    if is_cloud:
        print(f"  自动清理: {APP_CONFIG['retention_hours']} 小时 (0 为不自动清理)")
    else:
        print("  保持此窗口运行，按 Ctrl+C 停止服务")
    print("=" * 56)
    sys.stdout.flush()

    if open_browser:
        threading.Timer(0.6, webbrowser.open, args=(url,)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n服务已停止。")
        server.server_close()
    finally:
        if not is_cloud:
            try:
                if os.path.exists(PORT_FILE):
                    os.remove(PORT_FILE)
            except Exception:
                pass


def main() -> None:
    parser = argparse.ArgumentParser(description="Qmail-Ticket Web 服务")
    parser.add_argument(
        "--host",
        default=os.environ.get("QMAIL_HOST", "127.0.0.1"),
        help="监听地址（默认 QMAIL_HOST 或 127.0.0.1）",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("QMAIL_PORT", "18765")),
        help="监听端口（默认 QMAIL_PORT 或 18765）",
    )
    parser.add_argument(
        "--mode",
        choices=("local", "cloud"),
        default=os.environ.get("QMAIL_MODE", "local").strip().lower(),
        help="运行模式：local（桌面）或 cloud（云端）",
    )
    parser.add_argument(
        "--data-dir",
        default=os.environ.get("QMAIL_DATA_DIR", "").strip() or None,
        help="历史票据数据目录（默认 QMAIL_DATA_DIR 或 ./local_output）",
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="启动时不自动打开浏览器",
    )
    args = parser.parse_args()
    run_server(
        host=args.host,
        port=args.port,
        mode=args.mode,
        data_dir=args.data_dir,
        open_browser=not args.no_browser,
    )


if __name__ == "__main__":
    main()
