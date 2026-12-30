# Google Cloud VPS 云端部署指南（与已有项目共存）

本指南帮助你把 **车票管家（Qmail-Ticket）** 安全部署到已运行其他项目的 Google Cloud VPS 上，不占用 80/443 端口、不影响原有服务，并内置图文使用教程（访问路径 `/guide`）。

---

## 一、云端功能支持清单

| 功能 | 云端模式 (`QMAIL_MODE=cloud`) | 说明 |
| --- | --- | --- |
| QQ 邮箱 IMAP 拉取发票 | ✅ 完全支持 | 走 `imap.qq.com:993`（IMAPS），GCP 默认放行 |
| XBRL / OFD / PDF / HTML 解析 | ✅ 完全支持 | 容器已内置中文字体 `fonts-wqy-zenhei` |
| 在线核对 / 编辑 / 删除票据 | ✅ 完全支持 | 修改后自动重算 CSV 与 `print.pdf` |
| 导出打印版 PDF / CSV / ZIP | ✅ 完全支持 | 浏览器直接下载 |
| SMTP 发送到报销邮箱 | ✅ 完全支持 | 走 `smtp.qq.com:465`（SMTPS），不受 GCP 封禁 25 端口影响 |
| 图文使用教程（含 QQ 授权码获取） | ✅ 内置随行 | 侧边栏「使用教程」或直达 `/guide` |
| 多用户隔离 & 自动清理 | ✅ 自动启用 | 登录账号按独立目录隔离（匿名会话按 Cookie 隔离），默认 24 小时自动清理 |
| 账号登录与管理后台 | ✅ 默认开启 | 内置管理员 `admin` / `7758521`，登录后可在「账号管理」新增/改密/删除普通账号 |
| Foxmail 本地邮件直读 | ❌ 自动隐藏/禁用 | 依赖个人 Mac 本地目录，云端无法读取 |
| 打开 macOS Finder 文件夹 | ❌ 自动隐藏/禁用 | 依赖桌面 GUI，云端请直接下载文件 |
| 服务端保存邮箱授权码 | ❌ 自动禁用 | 仅在用户勾选时存到其浏览器 `localStorage`，不落盘服务器 |
| `启动车票管家.command` | ❌ 仅限 macOS 本地 | 云端使用 Docker 或 systemd 守护运行 |

---

## 二、部署前检查 GCP 连通性

Google Cloud 封禁出站 **25 端口**，但允许 **993（IMAPS）** 和 **465（SMTPS）**。先在 VPS 上验证：

```bash
nc -zv imap.qq.com 993
nc -zv smtp.qq.com 465
```

两边都返回 `succeeded!` / `open` 即可正常使用。

> **提示**：VPS 仅需开放 `127.0.0.1:18765` 给本机 Nginx/Caddy 反向代理，**无需**在 GCP 防火墙放行 `18765` 端口。

---

## 三、方案 A：Docker Compose 部署（推荐）

```bash
# 1. 拉取代码
git clone https://github.com/jiey871230-ship-it/Qmail-Ticket.git /opt/Qmail-Ticket
cd /opt/Qmail-Ticket

# 2. （可选）如需修改默认管理员账号/密码，可在 .env 中覆盖（默认 admin / 7758521）
# echo "QMAIL_ADMIN_USER=admin" > .env
# echo "QMAIL_ADMIN_PASS=换成你的新密码" >> .env

# 3. 构建并后台启动（仅绑定 127.0.0.1:18765，不与已有项目冲突）
docker compose up -d --build

# 4. 本机自检
curl http://127.0.0.1:18765/api/health
```

---

## 四、方案 B：Python venv + systemd 部署（无 Docker）

```bash
sudo apt update && sudo apt install -y python3-venv fonts-wqy-zenhei
git clone https://github.com/jiey871230-ship-it/Qmail-Ticket.git /opt/Qmail-Ticket
cd /opt/Qmail-Ticket
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

sudo cp deploy/qmail-ticket.service /etc/systemd/system/qmail-ticket.service
# 按需修改 User / QMAIL_ACCESS_CODE
sudo nano /etc/systemd/system/qmail-ticket.service

sudo systemctl daemon-reload
sudo systemctl enable --now qmail-ticket
sudo systemctl status qmail-ticket
```

---

## 五、反向代理与现有项目共存

### 方式 1：挂载到现有域名的子路径 `/ticket/`

把 [nginx-subpath.conf](../deploy/nginx-subpath.conf) 中的两段 `location` 复制到你原有项目的 Nginx `server { ... }` 块内，然后重载 Nginx：

```bash
sudo nginx -t && sudo systemctl reload nginx
```

完成后访问：
- 应用首页：`https://你的域名/ticket/`
- 图文教程：`https://你的域名/ticket/guide`

前端已使用相对路径自适应子路径，无需额外构建。

### 方式 2：使用独立二级域名 `ticket.yourdomain.com`

1. DNS 添加 `A` 记录：`ticket.yourdomain.com -> GCP VPS 公网 IP`。
2. 复制 [nginx-subdomain.conf](../deploy/nginx-subdomain.conf) 到 `/etc/nginx/sites-available/qmail-ticket` 并修改域名。
3. 启用站点并申请 HTTPS 证书：

```bash
sudo ln -s /etc/nginx/sites-available/qmail-ticket /etc/nginx/sites-enabled/
sudo nginx -t && sudo systemctl reload nginx
sudo certbot --nginx -d ticket.yourdomain.com
```

### 如果现有项目用的是 Caddy

在原有 `Caddyfile` 中追加：

```caddy
# 独立域名示例
ticket.yourdomain.com {
    reverse_proxy 127.0.0.1:18765
}

# 或子路径示例（放进已有域名块内）
handle_path /ticket/* {
    reverse_proxy 127.0.0.1:18765
}
```

---

## 六、常用运维命令

- **查看日志**：`docker compose logs -f` 或 `sudo journalctl -u qmail-ticket -f`
- **更新版本**：`git pull && docker compose up -d --build`
- **调整自动清理时间**：修改 `QMAIL_RETENTION_HOURS`（默认 `24` 小时，`0` 表示不自动清理）
- **安全建议**：公网部署务必开启 **HTTPS**；首次登录后建议在 `.env` 中修改默认管理员密码或确保仅自己知晓 `admin` 密码（已创建账号持久化于 `data/users.json`，关闭鉴权可设 `QMAIL_AUTH_ENABLED=0`）。
