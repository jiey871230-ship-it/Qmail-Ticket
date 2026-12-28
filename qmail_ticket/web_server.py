"""Qmail-Ticket 本地桌面 Web 应用后端服务

零外部 Web 框架依赖（纯标准库 ThreadingHTTPServer），直接复用 qmail_ticket 核心引擎：
- 同时支持 QQ 邮箱 IMAP 与 Foxmail 本地邮件源
- 持久化历史提取任务与 manifest.json（兼容旧 local_output/ 历史目录）
- 支持在线核对/编辑/删除票据，自动重新生成 CSV 与合并打印版 print.pdf
- 支持一键打开 Finder 文件夹、打包下载 ZIP、SMTP 发送到报销邮箱
"""
from __future__ import annotations

import csv
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import uuid
import webbrowser
import zipfile
from datetime import datetime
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
OUTPUT_DIR = os.path.join(ROOT, "local_output")
os.makedirs(OUTPUT_DIR, exist_ok=True)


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


def _load_task_manifest(task_id: str) -> dict | None:
    task_dir = os.path.join(OUTPUT_DIR, task_id)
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


def _save_task_manifest(task_id: str, manifest: dict) -> None:
    task_dir = os.path.join(OUTPUT_DIR, task_id)
    os.makedirs(task_dir, exist_ok=True)
    manifest["summary"] = _compute_summary(manifest.get("tickets", []))
    with open(os.path.join(task_dir, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)


def _rebuild_task_outputs(task_id: str, manifest: dict) -> None:
    task_dir = os.path.join(OUTPUT_DIR, task_id)
    tickets = manifest.get("tickets", [])
    _generate_csv_file(tickets, os.path.join(task_dir, "ticket_summary.csv"))
    _generate_print_pdf_file(tickets, task_dir, os.path.join(task_dir, "print.pdf"))
    _save_task_manifest(task_id, manifest)


def _build_task_zip_bytes(task_id: str, manifest: dict) -> bytes:
    task_dir = os.path.join(OUTPUT_DIR, task_id)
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
    """Qmail-Ticket 桌面 Web App 请求处理器"""

    def log_message(self, fmt, *args):
        # 简洁日志
        sys.stdout.write(f"[web] {args[0]}\n")
        sys.stdout.flush()

    def do_OPTIONS(self):
        self.send_response(200)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    def do_GET(self):
        parsed = urlparse(self.path)
        path = unquote(parsed.path)

        if path in ("/", "/index.html"):
            self._serve_file(os.path.join(WEB_DIR, "index.html"), "text/html; charset=utf-8")
            return

        if path == "/api/health":
            self._json_response(200, {"app": "qmail-ticket", "status": "ok"})
            return

        if path == "/api/config":
            cfg = get_imap_config() or {}
            self._json_response(200, {
                "email": cfg.get("email", ""),
                "code": cfg.get("code", ""),
                "hasSaved": bool(cfg.get("email") and cfg.get("code")),
            })
            return

        if path == "/api/tasks":
            tasks = []
            if os.path.isdir(OUTPUT_DIR):
                entries = sorted(
                    os.listdir(OUTPUT_DIR),
                    key=lambda name: os.path.getmtime(os.path.join(OUTPUT_DIR, name)),
                    reverse=True,
                )
                for tid in entries:
                    m = _load_task_manifest(tid)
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
            m = _load_task_manifest(tid)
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
            m = _load_task_manifest(tid)
            if not m:
                self._json_response(404, {"error": "批次不存在"})
                return
            task_dir = os.path.join(OUTPUT_DIR, tid)
            if kind == "zip":
                data = _build_task_zip_bytes(tid, m)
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
            full = os.path.realpath(os.path.join(OUTPUT_DIR, rel))
            if not full.startswith(os.path.realpath(OUTPUT_DIR)) or not os.path.isfile(full):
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
        path = unquote(urlparse(self.path).path)
        body = self._read_body()

        if path == "/api/config":
            email_addr = (body.get("email") or "").strip()
            code = (body.get("code") or "").strip()
            if email_addr and code:
                save_imap_config(email_addr, code)
            self._json_response(200, {"ok": True})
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
                self._handle_update_ticket(parts[2], int(parts[4]), body)
                return

        # 打开 Finder 文件夹: POST /api/tasks/<tid>/open-folder
        if path.startswith("/api/tasks/") and path.endswith("/open-folder"):
            parts = path.strip("/").split("/")
            if len(parts) == 4:
                task_dir = os.path.join(OUTPUT_DIR, parts[2])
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
        path = unquote(urlparse(self.path).path)
        if path == "/api/tasks":
            self._handle_clear_all_tasks()
            return
        if path.startswith("/api/tasks/") and "/tickets/" in path:
            parts = path.strip("/").split("/")
            if len(parts) == 5 and parts[0] == "api" and parts[1] == "tasks" and parts[3] == "tickets":
                self._handle_delete_ticket(parts[2], int(parts[4]))
                return
        if path.startswith("/api/tasks/"):
            tid = path[len("/api/tasks/"):].strip("/")
            if tid and "/" not in tid:
                self._handle_delete_task(tid)
                return
        self._json_response(404, {"error": "Not found"})

    # ── 业务处理 ──

    def _handle_fetch(self, body: dict) -> None:
        source_type = (body.get("source") or "imap").strip().lower()
        email_addr = (body.get("email") or "").strip()
        code = (body.get("code") or "").strip()
        start_s = (body.get("startDate") or "").strip()
        end_s = (body.get("endDate") or "").strip()
        remember = body.get("remember", True)

        if source_type == "imap" and (not email_addr or not code):
            self._json_response(400, {"error": "请输入 QQ 邮箱地址与授权码"})
            return

        if source_type == "imap" and remember:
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

        task_id = str(uuid.uuid4())[:8]
        task_dir = os.path.join(OUTPUT_DIR, task_id)

        try:
            if source_type == "foxmail":
                source = get_source("foxmail")
            else:
                source = get_source("imap", email=email_addr, code=code)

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
            _rebuild_task_outputs(task_id, manifest)
            self._json_response(200, manifest)

        except Exception as e:
            self._json_response(500, {"error": str(e)})

    def _handle_update_ticket(self, task_id: str, idx: int, body: dict) -> None:
        manifest = _load_task_manifest(task_id)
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

        _rebuild_task_outputs(task_id, manifest)
        self._json_response(200, manifest)

    def _handle_delete_ticket(self, task_id: str, idx: int) -> None:
        manifest = _load_task_manifest(task_id)
        if not manifest:
            self._json_response(404, {"error": "批次不存在"})
            return
        tickets = manifest.get("tickets", [])
        if idx < 0 or idx >= len(tickets):
            self._json_response(400, {"error": "票据索引越界"})
            return

        tickets.pop(idx)
        _rebuild_task_outputs(task_id, manifest)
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
        base = os.path.realpath(OUTPUT_DIR)
        target = os.path.realpath(os.path.join(OUTPUT_DIR, task_id))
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
        removed = 0
        freed = 0
        if os.path.isdir(OUTPUT_DIR):
            for name in os.listdir(OUTPUT_DIR):
                full = os.path.join(OUTPUT_DIR, name)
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
        auth_code = (body.get("code") or "").strip()
        to_address = (body.get("toAddress") or "").strip()

        if not all([task_id, email_addr, auth_code, to_address]):
            self._json_response(400, {"error": "请填写完整的发件邮箱、授权码和收件邮箱"})
            return

        manifest = _load_task_manifest(task_id)
        if not manifest or not manifest.get("tickets"):
            self._json_response(400, {"error": "当前批次没有可发送的票据"})
            return

        try:
            zip_bytes = _build_task_zip_bytes(task_id, manifest)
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

            with smtplib.SMTP_SSL("smtp.qq.com", 465, timeout=30) as server:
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

    def _json_response(self, code: int, data: dict) -> None:
        payload = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(payload)

    def _send_bytes(self, data: bytes, content_type: str, download_name: str | None = None) -> None:
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        if download_name:
            self.send_header("Content-Disposition", f'attachment; filename="{download_name}"')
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


def run_server(port: int = 18765, open_browser: bool = True) -> None:
    actual_port = _find_free_port(port)
    server = ThreadingHTTPServer(("127.0.0.1", actual_port), AppHandler)
    actual_port = server.server_address[1]
    url = f"http://127.0.0.1:{actual_port}"
    try:
        with open(PORT_FILE, "w", encoding="utf-8") as f:
            f.write(str(actual_port))
    except Exception:
        pass
    print("=" * 56)
    print("  车票管家 · Qmail-Ticket 桌面 Web 应用已启动")
    print(f"  访问地址: {url}")
    print(f"  输出目录: {OUTPUT_DIR}")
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
        try:
            if os.path.exists(PORT_FILE):
                os.remove(PORT_FILE)
        except Exception:
            pass


if __name__ == "__main__":
    no_browser = "--no-browser" in sys.argv
    run_server(open_browser=not no_browser)
