#!/usr/bin/env python3
"""fnOS unified-gateway web UI for the video dedupe core.

Serves on an AF_UNIX socket (fnOS desktop iframe via gatewayPrefix); a TCP
fallback exists for Windows development and tests. Plain stdlib forms, no
client framework. Visual language: Strata / Gainsty design tokens (light
default, emerald accent, Outfit variable font self-hosted, no CDN); 0.2.27
replaces the former Steam-dark identity while keeping markup contracts,
polling behaviour and safety copy untouched.
Only fnOS-forwarded admin requests may read pages or act (X-Trim-Isadmin);
the anonymous surface is static assets only (PUBLIC_GET_PATHS).
"""
from __future__ import annotations

import argparse
import contextlib
import html
import json
import os
import re
import secrets
from pathlib import Path
import socket
import socketserver
import sqlite3
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlencode, urlparse

import videodedupe as v
import tasks

GATEWAY_PREFIX = "/app/video-dedupe"  # 统一网关前缀：路由时剥离，渲染时回加

# 任务协调（Review 26.10.12 §四B）：页面不再各自用进程内布尔猜测忙碌/进度，
# 统一读 tasks 表的持久化任务记录；互斥靠 tasks.claim 的跨进程操作锁
# （Web 与 CLI 共用）。_PLAN_PREVIEW 是本进程内计划确认页的预演状态缓存
# （§5A 计划生成与预演分离：{"ok": True, "detail": 预演结果} 或
# {"ok": False, "error": 原因}；跨进程持久的事实来源是任务行与计划文档）。
_PLAN_PREVIEW = {}

# 多帧预览生成串行（§三.3/§四C）：生成只在 POST /preview/generate，占用
# tasks.oplock（与扫描同一把跨进程操作锁）——同一时刻全局至多一路 ffmpeg
# 预览，请求线程不排队、忙碌即明确返回；GET /preview 纯读缓存不再生成。

# --- 访问边界（Review 26.10.12 §四E/P1）-------------------------------------
# 匿名可读的 GET 白名单：随包静态资源中的字体（/font）与样式表（/static/app.css）。
# 脚本 app.js 属业务页面资源，与管理员页面同权限（§四E 公开面只列「静态字体和
# 样式」）；业务页面、JSON 接口、缩略图一律要求管理员。
PUBLIC_GET_PATHS = {"/font", "/static/app.css"}
# /static/ 只放随包分发的静态文件（§四E）：文件名白名单精确匹配，无任何路径
# 拼接，业务静态资源不得混入本目录。
_STATIC_TYPES = {
    "app.css": "text/css; charset=utf-8",
    "app.js": "text/javascript; charset=utf-8",
    "review.js": "text/javascript; charset=utf-8",  # 审阅页草稿串行保存（§3），管理员同权
}
# POST 表单体上限：勾选清单按万级文件预留的余量，超出即 413（防异常客户端）。
MAX_BODY_BYTES = 4 * 1024 * 1024
# CSRF：进程级随机令牌，渲染时注入所有 POST 表单，提交时统一比对。
# 仅管理员能读到页面（即令牌），跨站请求拿不到它，故无法伪造表单提交。
_CSRF_TOKEN = secrets.token_hex(32)
_POST_FORM_RE = re.compile(r"(<form\b[^>]*\bmethod\s*=\s*['\"]?post['\"]?[^>]*>)", re.IGNORECASE)

# --- 清理执行入口（2026-10-23 产品决策放行；Review 26.10.12 §四A 阶段 0 结论）--
# 阶段 0 真机验证确认系统回收站对第三方应用不可达（web API file.rm 即永久
# 删除、无移入回收站端点），用户决策：清理以永久删除为正式机制，回收站列入
# 备选（docs/BACKLOG.md）。引擎层唯一门禁 videodedupe.require_cleanup_available
# 同步放行——安全边界始终在引擎（Linux 限制/confirm=计划号/计划即合同/原子
# 暂存/journal/执行终检）。Web 入口不再单独设开关；将来接入回收站时翻转引擎
# 门禁并升级计划版本即可（BACKLOG.md）。


def _icon(inner, cls="ic"):
    """内联线条图标：统一 viewBox 24 / stroke 1.8 / currentColor，全单引号（守住引号配对测试）。"""
    return ("<svg class='" + cls + "' viewBox='0 0 24 24' fill='none' stroke='currentColor'"
            " stroke-width='1.8' stroke-linecap='round' stroke-linejoin='round' aria-hidden='true'>"
            + inner + "</svg>")


_PATHS = {
    "logo": "<rect x='8.4' y='5.2' width='10.9' height='10.9' rx='2.5' fill='currentColor' stroke='none' opacity='.4'/><path fill='currentColor' stroke='none' fill-rule='evenodd' d='M7.2 8H13.1A2.5 2.5 0 0 1 15.6 10.5V16.4A2.5 2.5 0 0 1 13.1 18.9H7.2A2.5 2.5 0 0 1 4.7 16.4V10.5A2.5 2.5 0 0 1 7.2 8ZM9.2 11V15.9L13.4 13.4Z'/>",
    "home": "<path d='M3 11.5 12 4l9 7.5'/><path d='M5.5 10.5V20h13v-9.5'/><path d='M10 20v-5.5h4V20'/>",
    "review": "<path d='M16.5 3.5H6.5a3 3 0 0 0-3 3v10'/><rect x='7' y='7' width='13.5' height='13.5' rx='2.2'/><circle cx='11.2' cy='11.2' r='1.4' fill='currentColor' stroke='none'/><path d='M9.6 17.3l2.7-2.7 1.9 1.9 2.3-2.3 2.4 2.4'/>",
    "cog": "<path d='M4 7.5h9.5M18.5 7.5H20M4 16.5h1.5M10.5 16.5H20'/><circle cx='16' cy='7.5' r='2.3'/><circle cx='8' cy='16.5' r='2.3'/>",
    "moon": "<path d='M20 14.5A8.5 8.5 0 0 1 9.5 4 8.5 8.5 0 1 0 20 14.5Z'/>",
    "sun": "<circle cx='12' cy='12' r='4'/><path d='M12 2.8v1.9M12 19.3v1.9M4.8 4.8l1.3 1.3M17.9 17.9l1.3 1.3M2.8 12h1.9M19.3 12h1.9M4.8 19.2l1.3-1.3M17.9 6.1l1.3-1.3'/>",
    "lock": "<rect x='5' y='10.5' width='14' height='10' rx='2.2'/><path d='M8 10.5V8a4 4 0 0 1 8 0v2.5'/>",
    "bulb": "<path d='M12 3a6 6 0 0 0-3.4 10.9c.8.6 1.4 1.5 1.4 2.4v.7h4v-.7c0-.9.6-1.8 1.4-2.4A6 6 0 0 0 12 3Z'/><path d='M9.8 20h4.4'/>",
    "clock": "<circle cx='12' cy='12' r='8.5'/><path d='M12 7.5V12l3.2 2'/>",
    "folder": "<path d='M3.5 7a2 2 0 0 1 2-2h4.2l2.2 2.5h6.6a2 2 0 0 1 2 2V17a2 2 0 0 1-2 2h-13a2 2 0 0 1-2-2Z'/>",
    "check": "<path d='M5 12.5l4.5 4.5L19 7.5'/>",
    "done": "<circle cx='12' cy='12' r='8.5'/><path d='M8.5 12.5l2.4 2.4 4.6-5'/>",
    "sparkle": "<path d='M12 3.5l1.7 4.8 4.8 1.7-4.8 1.7L12 16.5l-1.7-4.8L5.5 10l4.8-1.7Z'/><path d='M18.6 15.9l.7 1.9 1.9.7-1.9.7-.7 1.9-.7-1.9-1.9-.7 1.9-.7Z'/>",
}
ICONS = {k: _icon(p) for k, p in _PATHS.items()}      # 18px：导航、tile 锁与勾选
ICONS_S = {k: _icon(p, "ic ic-s") for k, p in _PATHS.items()}  # 15px：正文行内


def scan_scope_label(cfg, items):
    """Human label for a stored scan scope (read from the scan result, never
    re-derived from current config). None = all authorized roots in full."""
    if items is None:
        return "全部授权文件夹"
    if not items:
        return "自选（勾选的目录当时不存在，实际未扫描）"
    roots = {r["id"]: r for r in cfg["roots"]}

    def name(item):
        base = (roots.get(item["root"]) or {"path": "已移除的目录 " + item["root"]})["path"]
        return f"{base}/{item['rel']}" if item["rel"] else f"{base}（整个文件夹）"

    names = [name(i) for i in items]
    text = "、".join(names[:3]) + (f" 等 {len(names)} 处" if len(names) > 3 else "")
    return f"自选 {len(names)} 处：{text}"


def plan_status_view(task, result):
    """计划任务状态视图（Review 26.10.12 §4：任务行是计划状态的唯一事实来源）。

    模块级纯函数，/plan-status 的 JSON 与 HTML 两分支共同消费，不再各自判断。
    phase/done/total 取自任务行（write_progress→tasks.reflect 的镜像），绝不读
    全局 progress.json——它此刻可能属于另一个进行中的任务（如扫描），查询旧
    任务不能串台。plan_id 仅在 SUCCESS 且结果可读时给出；SUCCESS 但结果损坏
    时保持 None，由页面如实呈现「结果不可读」，绝不回退读旧 plan_ready。"""
    task = task or {}
    return {"status": task.get("status") or "",
            "running": task.get("status") in tasks.ACTIVE,
            "phase": task.get("phase") or "",
            "done": task.get("done") or 0,
            "total": task.get("total") or 0,
            "error": task.get("error"),
            "plan_id": result.get("plan_id")
                      if task.get("status") == tasks.SUCCESS and isinstance(result, dict) else None}


PAGE = """<!doctype html><html lang=zh-CN><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1"><title>视频查重助手</title>
<script>try{if(localStorage.vdTheme==='dark')document.documentElement.classList.add('dark')}catch(e){}</script>
<link rel=icon href='data:image/svg+xml,%3Csvg xmlns=%27http://www.w3.org/2000/svg%27 viewBox=%270 0 512 512%27%3E%3Crect width=%27512%27 height=%27512%27 rx=%27112%27 fill=%27%231D4ED8%27/%3E%3Crect x=%27180%27 y=%27110%27 width=%27232%27 height=%27232%27 rx=%2754%27 fill=%27%23FFFFFF%27 fill-opacity=%270.3%27/%3E%3Crect x=%27100%27 y=%27170%27 width=%27232%27 height=%27232%27 rx=%2754%27 fill=%27%23FFFFFF%27/%3E%3Cpath d=%27M196 232 196 340 286 286Z%27 fill=%27%231D4ED8%27/%3E%3C/svg%3E'>
<link rel=stylesheet href='{px}/static/app.css'></head>
<body>
<header class=topbar><div class=in>
<a class=brand href='{px}/'><span class=logo>{ic_logo}</span>视频查重助手</a>
<nav class=tabs>
<a href='{px}/' class='{on_home}'>{ic_home} 概览</a>
<a href='{px}/review' class='{on_review}'>{ic_review} 审阅</a>
<a href='{px}/config' class='{on_config}'>{ic_cog} 设置</a>
</nav>
<span class=grow></span>
<a class=pill id=st-pill href='{px}/' title=任务状态><i></i><span id=st-txt>状态…</span></a>
<span class=ver>{version}</span>
<button class=iconbtn onclick=toggleTheme() title=切换深浅色 aria-label=切换深浅色><span class=only-light>{ic_moon}</span><span class=only-dark>{ic_sun}</span></button>
</div></header>
<main class=wrap>
<script>var VD_PX='{px}';</script>
<script src='{px}/static/app.js'></script>"""


class Handler(BaseHTTPRequestHandler):
    server_version = "videodedupe-web/" + v.VERSION
    protocol_version = "HTTP/1.1"  # 统一网关是 1.1 反向代理；所有响应必须带 Content-Length
    config = None  # set on server

    def log_message(self, fmt, *args):
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def note_exception(self, e):
        """原始异常先落 webui.log；错误页发送本身失败（客户端已断开）不再刷屏。"""
        import traceback
        sys.stderr.write("--- request exception ---\n")
        traceback.print_exc(file=sys.stderr)
        sys.stderr.flush()

    def _safe_write(self, data):
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass  # 浏览器/网关已断开，属正常现象

    def address_string(self):
        # AF_UNIX 连接没有 peer 地址（client_address 为空元组）。
        return "gateway" if self.server.gateway else (self.client_address[0] if self.client_address else "-")

    # --- helpers -----------------------------------------------------------
    def page(self, body, status=200, active=""):
        px = getattr(self, "px", "")
        # CSRF（Review 26.10.12 §四E）：所有 POST 表单统一注入隐藏令牌，
        # do_POST 侧统一比对；令牌只出现在管理员可见的页面里。
        body = _POST_FORM_RE.sub(
            lambda m: m.group(1) + "<input type=hidden name=csrf value='" + _CSRF_TOKEN + "'>", body)
        head = (PAGE.replace("{px}", px)
                    .replace("{on_home}", "on" if active == "home" else "")
                    .replace("{on_review}", "on" if active == "review" else "")
                    .replace("{on_config}", "on" if active == "config" else "")
                    .replace("{version}", "v" + v.VERSION))
        for name in ("logo", "home", "review", "cog", "moon", "sun"):
            head = head.replace("{ic_%s}" % name, ICONS[name])
        data = (head + v.safe_text(body) + "</main></body></html>").encode("utf-8", "replace")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if not getattr(self, "_head", False):
            self._safe_write(data)

    def json_out(self, obj, status=200):
        data = json.dumps(v._sanitize_json(obj), ensure_ascii=False).encode("utf-8", "replace")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if not getattr(self, "_head", False):
            self._safe_write(data)

    def redirect(self, path):
        """表单提交成功的统一应答（§四B 请求行为表）：303 → GET 页。
        响应体为空且不含任何脚本——浏览器刷新、回退再前进都不会重提 POST。"""
        self.send_response(303)
        self.send_header("Location", self.px + path)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def is_admin(self):
        # 身份注入头（X-Trim-Isadmin / X-Trim-Userid）只在统一网关 AF_UNIX socket
        # 模式可信：socket 由 fnOS 网关独占连接，头部是网关校验会话后重写的，
        # 外部客户端无法直达。--tcp 开发模式下客户端可任意伪造这些头，一律不认；
        # VD_ALLOW_NO_ADMIN=1 是开发逃生阀（服务只监听 127.0.0.1），风险自负。
        if self.server.gateway:
            return self.headers.get("X-Trim-Isadmin", "").lower() == "true"
        return os.environ.get("VD_ALLOW_NO_ADMIN", "") == "1"

    def _drain_body(self):
        """决定不处理该 POST 时排空请求体（有界），保持 keep-alive 连接干净；
        长度不可信则直接断开，避免残留字节污染网关转发的下一个请求。"""
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if 0 <= length <= MAX_BODY_BYTES:
            if length:
                self.rfile.read(length)
        else:
            self.close_connection = True

    def _post_guard(self):
        """POST 统一前置校验（Review 26.10.12 §四E）：管理员 → 请求体上限 → CSRF。
        返回解析后的表单 dict；已自行应答（403/400/413）时返回 None。"""
        if not self.is_admin():
            self._drain_body()
            self.page("<h1>需要管理员权限</h1>"
                      "<p class=lead>此操作仅限管理员执行；请以管理员账号登录飞牛后重试。</p>",
                      status=403, active="home")
            return None
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length < 0:
            self.close_connection = True  # 长度不可信，无法安全排空/解析
            self.page(self.error_body("请求无法解析", "Content-Length 不是合法整数。"), status=400, active="home")
            return None
        if length > MAX_BODY_BYTES:
            self.close_connection = True  # body 未读取，断开连接避免残留字节错位
            self.page(self.error_body("请求体过大", f"表单数据超过 {MAX_BODY_BYTES // 1048576} MB 上限。"),
                      status=413, active="home")
            return None
        try:
            qs = parse_qs(self.rfile.read(length).decode("utf-8"))
        except UnicodeDecodeError as e:
            raise v.Unsafe("请求体不是有效的 UTF-8 表单数据") from e
        if (qs.get("csrf") or [""])[0] != _CSRF_TOKEN:
            self.page(self.error_body("安全校验未通过",
                                      "表单令牌缺失或不匹配（CSRF 防护）；请从本应用页面重新操作。"),
                      status=403, active="home")
            return None
        return qs

    def cfg(self):
        return v.read_config(self.config)

    def cfg_or_none(self):
        try:
            return self.cfg()
        except (OSError, ValueError):
            return None

    # --- 任务状态（§四B：页面统一读任务记录，不用进程内布尔猜测）-------------
    def active_task(self):
        cfg = self.cfg_or_none()
        return tasks.active(cfg) if cfg else None

    def task_of(self, ttype):
        """某类型最近一条任务记录（含终态）；无配置/库不可读时返回 None。"""
        cfg = self.cfg_or_none()
        return tasks.latest(cfg, ttype) if cfg else None

    def _bound_task(self, qs, ttype):
        """状态/结果页固定任务读取（§四B 请求行为表）：?task= 绑定具体任务行，
        不靠「最近一条」猜测当前状态；不存在或类型不符返回 "missing"，缺省回落
        latest（兼容无任务 ID 的旧链接）。"""
        tid = (qs.get("task") or [""])[0]
        if not tid:
            return "latest", self.task_of(ttype)
        cfg = self.cfg_or_none()
        task = tasks.get(cfg, tid) if cfg else None
        if not task or task["type"] != ttype:
            return "missing", None
        return "bound", task

    def _task_not_found(self):
        self.page("<h1>任务不存在</h1>"
                  "<p class=hint>没有对应编号的任务记录；链接可能已过期，或任务属于其他类型。</p>"
                  f"<p><a class='btn big' href='{self.px}/'>返回概览</a></p>", status=404, active="home")

    def _fail_claimed_task(self, cfg, task_id, error):
        """占用后失败收尾（§5A）：任务行落 FAILED；收尾本身再失败时把原始异常与
        收尾异常都写日志，行交给启动 reconcile 兜底——不谎称已落终态。"""
        try:
            tasks.finish(cfg, tasks.FAILED, error=str(error)[:500], task_id=task_id)
        except Exception as finish_error:
            import traceback
            sys.stderr.write(f"--- task {task_id} 收尾失败；原始异常: {error!r} ---\n")
            traceback.print_exception(type(finish_error), finish_error,
                                      finish_error.__traceback__, file=sys.stderr)
            sys.stderr.flush()

    @staticmethod
    def task_result(task):
        if not task or not task.get("result"):
            return None
        try:
            return json.loads(task["result"])
        except ValueError:
            return None

    def busy_page(self, busy):
        """统一忙碌应答（§四B）：重复提交返回当前任务信息，不覆盖、不排队。"""
        task = getattr(busy, "task", None) or {}
        label = tasks.TYPE_LABELS.get(task.get("type"), "后台任务")
        self.page(f"<h1>{label}正在进行中</h1>"
                  "<p>同一工作区同时只运行一个后台任务；当前任务完成后即可开始新的操作。</p>"
                  f"<p><a class='btn big' href='{self.px}/'>查看当前任务进度</a></p>",
                  status=503, active="home")

    def route(self):
        """Strip the gateway prefix for routing (keeping the query); remember it for rendering."""
        path = urlparse(self.path).path
        if path == GATEWAY_PREFIX or path.startswith(GATEWAY_PREFIX + "/"):
            self.px = GATEWAY_PREFIX
            stripped = self.path[len(GATEWAY_PREFIX):]
            return stripped if stripped.startswith("/") else "/" + stripped
        self.px = ""
        return self.path

    def do_HEAD(self):
        self._head = True
        try:
            self.do_GET()
        finally:
            self._head = False

    def do_GET(self):
        url = urlparse(self.route())
        try:
            # Review 26.10.12 P1/§四E：业务 GET/HEAD 一律管理员；匿名面仅 PUBLIC_GET_PATHS。
            # 403 页不展示日志尾部等内部信息（读取边界从陌生人侧收起）。
            if url.path not in PUBLIC_GET_PATHS and not self.is_admin():
                self.page("<h1>需要管理员权限</h1>"
                          "<p class=lead>此页面仅限管理员查看；请以管理员账号登录飞牛后重试。</p>",
                          status=403, active="home")
                return
            if url.path == "/":
                self.get_home(parse_qs(url.query), active="home")
            elif url.path == "/config":
                self.get_config(parse_qs(url.query), active="config")
            elif url.path == "/progress":
                self.get_progress()
            elif url.path == "/plan-status":
                self.get_plan_status(parse_qs(url.query))
            elif url.path == "/plan-review":
                self.get_plan_review(parse_qs(url.query))
            elif url.path == "/apply-status":
                self.get_apply_status(parse_qs(url.query))
            elif url.path == "/apply-result":
                self.get_apply_result(parse_qs(url.query))
            elif url.path == "/browse":
                self.get_browse(parse_qs(url.query))
            elif url.path == "/thumb":
                self.get_thumb(parse_qs(url.query))
            elif url.path == "/preview":
                self.get_preview(parse_qs(url.query))
            elif url.path == "/compare":
                self.get_compare(parse_qs(url.query))
            elif url.path == "/font":
                self.get_font(parse_qs(url.query))
            elif url.path.startswith("/static/"):
                self.get_static(url.path[len("/static/"):])
            elif url.path == "/review":
                self.get_review(parse_qs(url.query))
            elif url.path == "/apply":
                self.get_apply(parse_qs(url.query))
            else:
                self.page("<h1>页面不存在</h1><p class=hint>请从概览页进入。</p>", status=404, active="home")
        except v.Unsafe as e:
            self.page(self.error_body("无法完成该操作", str(e)), status=400, active="home")
        except BlockingIOError:
            self.page(self.error_body("扫描正在进行中", "扫描会占用一段时间，期间此页面暂停使用；请稍后刷新查看进度。"), status=503, active="home")
        except (OSError, ValueError, KeyError, sqlite3.Error) as e:
            self.note_exception(e)
            msg = str(e)
            if "temporarily unavailable" in msg or "Errno 11" in msg or "locked" in msg.lower() or "busy" in msg.lower():
                self.page(self.error_body("数据库或任务正忙", "当前有后台任务正在读写状态库；请稍后刷新重试。"), status=503, active="home")
            else:
                self.page(self.error_body("出错了", msg), status=500, active="home")

    def do_POST(self):
        url = urlparse(self.route())
        try:
            qs = self._post_guard()
            if qs is None:
                return
            if url.path == "/scan":
                self.post_scan(qs)
            elif url.path == "/cancel":
                self.post_cancel(qs)
            elif url.path == "/draft":
                self.post_draft(qs)
            elif url.path == "/plan":
                self.post_plan(qs)
            elif url.path == "/apply":
                self.post_apply(qs)
            elif url.path == "/preview/generate":
                self.post_preview_generate(qs)
            elif url.path == "/report":
                self.post_report(qs)
            elif url.path == "/cache/clean":
                self.post_cache_clean(qs)
            elif url.path == "/preferences":
                self.post_preferences(qs)
            else:
                self.page("<h1>页面不存在</h1>", status=404, active="home")
        except v.Unsafe as e:
            self.note_exception(e)
            self.page(self.error_body("操作被安全检查拦下", str(e)), status=400, active="home")
        except BlockingIOError as e:
            self.note_exception(e)
            self.page(self.error_body("扫描正在进行中", "请等待扫描完成后再执行该操作。"), status=503, active="home")
        except (OSError, ValueError, KeyError, sqlite3.Error) as e:
            self.note_exception(e)
            msg = str(e)
            if "locked" in msg.lower() or "busy" in msg.lower():
                self.page(self.error_body("数据库正忙", "后台任务正在占用状态库，请稍后重试。"), status=503, active="home")
            else:
                self.page(self.error_body("出错了", msg), status=500, active="home")

    @staticmethod
    def tail_log(cfg, lines=40):
        """webui.log 就在应用数据目录；错误页直接展示最近日志，免去 SSH。"""
        try:
            with open(Path(cfg["state_dir"]) / "webui.log", "rb") as f:
                f.seek(0, 2)
                size = f.tell()
                f.seek(max(0, size - 16384))
                text = f.read().decode("utf-8", "replace")
            tail = "\n".join(text.splitlines()[-lines:])
            return tail or "（日志暂无内容）"
        except OSError:
            return "（日志文件暂不可读）"

    def error_body(self, title, detail):
        cfg = self.cfg_or_none()
        log_tail = self.tail_log(cfg) if cfg else "（尚未生成配置）"
        return (f"<h1>{html.escape(title)}</h1><div class=card><p><b>{html.escape(detail)}</b></p>"
                f"<p class=hint>下面的运行日志包含技术细节，反馈问题时请连同截图：</p>"
                f"<pre>{html.escape(log_tail)}</pre></div>"
                "<p><a class='btn ghost' href='javascript:history.back()'>返回上一步</a></p>")

    # --- overview ------------------------------------------------------------
    @staticmethod
    def display_progress(cfg):
        progress = v.read_progress(cfg) or {"phase": "idle"}
        # 兼容旧版预演结束较晚，将清理结果覆盖为待确认的情况。
        if progress.get("phase") == "plan_ready":
            done = tasks.completed_apply(cfg, progress.get("plan_id"))
            if done:
                return {"phase": "apply_done", "task": done["id"]}
        return progress

    def plan_controls(self, task):
        if task["status"] == tasks.STOPPING:
            return "<p>已请求停止，等待当前文件核对结束。停止后可回概览重新扫描。</p>"
        return (f"<form method=post action='{self.px}/cancel'>"
                f"<input type=hidden name=task value='{task['id']}'>"
                "<button class='btn ghost'>停止生成计划</button></form>")

    def get_home(self, qs=None, active=""):
        cfg = self.cfg_or_none()
        if cfg is None or not cfg["roots"]:
            self.page(
                "<h1>欢迎使用视频查重助手</h1><p class=lead>帮您找出重复和画面相似的视频，确认后再安全删除，释放存储空间。</p>"
                "<div class=card><h2 style=margin-top:0>开始之前：选择要扫描的文件夹</h2>"
                "<p>本应用<strong>不会自动访问</strong>您的文件。请先授权：</p>"
                "<ul class=plain>"
                "<li>打开飞牛的 <b>系统设置 → 应用 → 视频查重助手 → 访问权限</b></li>"
                "<li>点「添加」，选择存放视频的文件夹</li>"
                "<li>权限选择：<span class='badge b-ok'>读写</span> 表示「确认后可以删除这里的重复文件」；"
                "<span class='badge b-ref'>只读</span> 表示「只用来对比参考，绝不删除」</li></ul>"
                "<p>添加完成后，回到应用中心<strong>停止本应用再启动</strong>，然后回到本页开始第一次扫描。</p></div>")
            return
        progress = self.display_progress(cfg)
        phase = progress.get("phase", "idle")
        # §四B：运行态以任务记录为准（重启后核对已终结陈旧行，页面不再长期
        # 显示执行中）；progress.json 只提供实时数字与终态相位。
        active = tasks.active(cfg)
        plan_running = active is not None and active["type"] == "plan"
        applying = active is not None and active["type"] == "apply"
        scanning = active is not None and active["type"] == "scan"
        # 阶段链（Strata Monitor 式状态条）：done=已过、act=进行中、err=出错、默认灰=未到
        if applying:
            chain = ("done", "done", "act", "next")
        elif plan_running:
            chain = ("done", "act", "next", "next")
        elif scanning:
            chain = ("act", "next", "next", "next")
        elif phase == "apply_error":
            chain = ("done", "done", "done", "err")
        elif phase == "plan_error":
            chain = ("done", "err", "next", "next")
        elif phase in {"error", "interrupted", "cancelled"}:
            chain = ("err", "next", "next", "next")
        elif phase == "plan_ready":
            chain = ("done", "done", "act", "next")
        elif phase == "apply_done":
            chain = ("done", "done", "done", "done")
        elif phase == "done":
            chain = ("done", "next", "next", "next")
        else:
            chain = ("next", "next", "next", "next")
        # §四F 报告导出独立操作：POST /report 成功后 303 回本页，提示导出位置
        report_banner = ""
        if (qs or {}).get("report") and cfg:
            report_banner = (f"<div class='card banner'><p class=m0>{ICONS_S['done']} 审计报告已导出到"
                             f" <code>{html.escape(cfg.get('export_dir', ''))}</code>"
                             "（CSV 明细与 HTML 报告各一份，文件名以扫描编号开头）。</p></div>")
        parts = [report_banner, "<h1>概览</h1>",
                 "<div class=chain>"
                 f"<span class='ph {chain[0]}'><i></i>扫描</span>"
                 f"<span class='ph {chain[1]}'><i></i>生成计划</span>"
                 f"<span class='ph {chain[2]}'><i></i>确认删除</span>"
                 f"<span class='ph {chain[3]}'><i></i>清理完成</span>"
                 "</div>"]
        rescan = (f"<form method=post action='{self.px}/scan' data-scan-scope>"
                  "<button class='btn big'>重新扫描</button></form>")
        # 真正回收仍由 claim 在独占锁内重新检查。
        if (scanning or plan_running) and tasks.stale(active) and tasks.lock_free(cfg):
            parts.append("<div class=card><h3>上次任务长时间没有进展</h3>"
                         "<p>重新扫描时会先核对任务是否仍在运行。不会执行删除。</p>"
                         + rescan + "</div>")
        elif applying:
            done, total = progress.get("done", 0), progress.get("total", 0)
            freed = progress.get("freed", 0)
            pct = min(100, int(done * 100 / total)) if total else 0
            parts.append("<div class=card id=applybox>"
                         "<h3><span class='status-dot d-run'></span>正在执行删除（<span id=a-done>"
                         f"{done:,}</span> / <span id=a-total>{total:,}</span> 个文件）</h3>"
                         "<div class=bar><div id=a-bar style='width:" + str(pct) + "%'></div></div>"
                         f"<p class=hint>已释放约 <span id=a-freed>{freed / 2**20:.0f}</span> MB；"
                         "每个文件删除前会做一次内容校验（耗时与文件大小成正比）。</p>"
                         f"<p><a class='btn ghost' href='{self.px}/apply-status?task={active['id']}'>查看详细状态</a></p></div>")
            parts.append("""<script>
vdPoll('""" + self.px + """/apply-status?task=""" + active['id'] + """',d=>{
  document.getElementById('a-done').textContent=(d.done||0).toLocaleString();
  document.getElementById('a-total').textContent=(d.total||0).toLocaleString();
  const t=d.total||0,p=t?Math.min(100,Math.round((d.done||0)*100/t)):0;
  document.getElementById('a-bar').style.width=p+'%';
  document.getElementById('a-freed').textContent=((d.freed||0)/1048576).toFixed(0);
},d=>{
  if(d.running===false){location.reload();return true;}
  return false;
});
</script>""")
        elif plan_running:
            done = progress.get("done", 0) if phase == "planning" else 0
            total = progress.get("total", 0) if phase == "planning" else 0
            cur_text = str(progress.get("current", "")) if phase == "planning" else ""
            pct = min(99, int(done * 100 / total)) if total else 0
            parts.append("<div class=card id=planbox>"
                         "<h3><span class='status-dot d-run'></span>正在生成清理计划（已核对 <span id=p-done>"
                         f"{done:,}</span> / <span id=p-total>{total:,}</span> 个文件）</h3>"
                         "<div class=bar><div id=p-bar style='width:" + str(pct) + "%'></div></div>"
                         f"<p class=hint>正在核对：<span id=p-cur>{html.escape(cur_text)}</span>。"
                         "这一步只读文件、不做任何修改；完成后可在「审阅」页继续。</p>"
                         f"<p><a class='btn ghost' href='{self.px}/plan-status?task={active['id']}'>查看详细状态</a></p>"
                         + self.plan_controls(active) + "</div>")
            parts.append("""<script>
vdPoll('""" + self.px + """/plan-status?task=""" + active['id'] + """',d=>{
  document.getElementById('p-done').textContent=(d.done||0).toLocaleString();
  document.getElementById('p-total').textContent=(d.total||0).toLocaleString();
  const t=d.total||0,p=t?Math.min(99,Math.round((d.done||0)*100/t)):0;
  document.getElementById('p-bar').style.width=p+'%';
  document.getElementById('p-cur').textContent=d.current||'';
},d=>{
  if(d.recoverable||d.running===false){location.reload();return true;}
  return false;
});
</script>""")
        elif scanning:
            # §三.2 三阶段进度：查找视频（总数未知→只报已发现数，不伪造百分比/
            # 剩余时间）、识别内容（done/total 真实进度）、整理结果（两两比对）。
            stopped = active.get("status") == tasks.STOPPING
            phase_p = progress.get("phase", "fingerprint")
            if phase_p == "discover":
                label, num, pct, bar_vis = "正在查找视频", f"{progress.get('found', 0):,} 个视频已发现", 0, "display:none"
            elif phase_p == "grouping":
                done, total = progress.get("done", 0), progress.get("total", 0)
                pct = min(99, int(done * 100 / total)) if total else 0
                label, num, bar_vis = "正在整理结果", f"已比较 {done:,} / {total:,} 个候选", ""
            else:
                done, total = progress.get("done", 0), progress.get("total", 0)
                pct = min(99, int(done * 100 / total)) if total else 0
                label, num, bar_vis = "正在识别内容", f"已识别 {done:,} / {total:,} 个视频", ""
            if stopped:
                stop_html = ("<p style='margin-top:10px'><span class='badge b-warn'>已请求停止</span> "
                             "<span class=hint>正在等待当前步骤结束，请稍候…</span></p>")
            else:
                stop_html = (f"<form method=post style='margin-top:10px' action='{self.px}/cancel' "
                             "data-confirm='确定要取消这次扫描吗？已成功识别的结果会保留；再次扫描会复用已有识别结果。'>"
                             f"<input type=hidden name=task value='{active['id']}'><button class='btn danger'>停止扫描</button></form>")
            parts.append("<div class=card id=scanbox>"
                         f"<h3><span class='status-dot d-run'></span><span id=p-label>{label}</span> · "
                         f"<span id=p-num style='font-size:14px;font-weight:500;color:var(--muted)'>{num}</span></h3>"
                         f"<div class=bar id=p-bar-wrap style='{bar_vis}'><div id=p-bar style='width:{pct}%'></div></div>"
                         f"<p class=hint>正在处理：<span id=p-cur>{html.escape(str(progress.get('current', '')))}</span></p>"
                         # 真机验收 26.10.13 反馈1：不必等扫描完成，随时可看已发现的重复
                         f"<p style='margin-top:8px'><a class='btn ghost sm' href='{self.px}/review'>实时查看已发现的重复</a></p>"
                         + stop_html + "</div>")
            # 三阶段静默轮询：阶段切换只换文案与数字，不整页刷新（白屏闪烁）；
            # 结束（完成/失败/已停止）时刷新一次呈现对应结束状态卡。
            parts.append("""<script>
vdPoll('""" + self.px + """/progress',d=>{
  const label=document.getElementById('p-label');
  const num=document.getElementById('p-num');
  const wrap=document.getElementById('p-bar-wrap');
  const bar=document.getElementById('p-bar');
  const cur=document.getElementById('p-cur');
  if(!label)return;
  const mg=document.getElementById('m-g');
  if(mg){  // 扫描中四卡实时刷新（反馈1）：重复指标取已识别部分——初步值，
    // 扫描结束后可能调整（不标下界前缀、不做释放承诺）
    mg.textContent=(d.dup_groups||0).toLocaleString();
    document.getElementById('m-c').textContent=(d.dup_clean||0).toLocaleString();
    const b=d.dup_bytes||0;
    document.getElementById('m-s').textContent=(b>=1073741824?(b/1073741824).toFixed(1)+' GB':b>=1048576?(b/1048576).toFixed(1)+' MB':(b/1024).toFixed(0)+' KB');
    document.getElementById('m-v').textContent=((d.total||d.found||0)).toLocaleString();
  }
  if(d.phase==='discover'){
    label.textContent='正在查找视频';
    num.textContent=(d.found||0).toLocaleString()+' 个视频已发现';
    if(wrap)wrap.style.display='none';
    cur.textContent=d.current||'';
  }else if(d.phase==='fingerprint'){
    label.textContent='正在识别内容';
    num.textContent='已识别 '+(d.done||0).toLocaleString()+' / '+(d.total||0).toLocaleString()+' 个视频';
    const t=d.total||0;
    if(wrap){wrap.style.display='';}
    if(bar){bar.style.width=(t?Math.min(99,Math.round((d.done||0)*100/t)):0)+'%';}
    cur.textContent=d.current||'';
  }else if(d.phase==='grouping'){
    label.textContent='正在整理结果';
    num.textContent='已比较 '+(d.done||0).toLocaleString()+' / '+(d.total||0).toLocaleString()+' 个候选';
    const t=d.total||0;
    if(wrap){wrap.style.display='';}
    if(bar){bar.style.width=(t?Math.min(99,Math.round((d.done||0)*100/t)):0)+'%';}
    cur.textContent='';
  }
},d=>{
  if(d.phase==='done'||d.phase==='error'||d.phase==='cancelled'){location.reload();return true;}
  return false;
});
</script>""")
        elif phase == "error":
            parts.append("<div class=card><h3><span class='status-dot d-err'></span>上次扫描遇到问题</h3>"
                         f"<p><b>{html.escape(str(progress.get('error', '')))}</b></p>"
                         f"<p class=hint>运行日志（最近部分）：</p>"
                         f"<pre>{html.escape(self.tail_log(cfg, 25))}</pre>"
                         f"<form method=post action='{self.px}/scan' data-scan-scope><button class=btn>重新尝试扫描</button></form></div>")
        elif phase == "interrupted":
            parts.append("<div class=card><h3><span class='status-dot d-warn'></span>上次任务被中断</h3>"
                         "<p>任务已停止，或因应用重启、异常退出而中断；已成功计算的指纹缓存仍保留，<b>再次扫描会复用已有识别结果</b>。</p>"
                         f"<p><a class='btn ghost' href='{self.px}/apply-status'>核对清理状态</a> "
                         f"<a class='btn ghost' href='{self.px}/plan-status'>核对计划状态</a></p>"
                         f"<form method=post action='{self.px}/scan' data-scan-scope><button class='btn big'>重新扫描</button></form></div>")
        elif phase == "apply_done":
            task_q = "?task=" + html.escape(progress["task"], quote=True) if progress.get("task") else ""
            parts.append("<div class=card><h3>上次清理已完成</h3>"
                         "<p>下方统计来自清理前的扫描。请重新扫描，查看剩余重复文件。</p>"
                         f"<p><a class='btn ghost' href='{self.px}/apply-result{task_q}'>查看清理结果</a></p>"
                         + rescan + "</div>")
        elif phase == "plan_ready":
            parts.append("<div class=card><h3>清理计划已生成</h3>"
                         f"<p><a class='btn' href='{self.px}/plan-review'>查看清理清单</a></p>"
                         + rescan + "</div>")
        elif phase == "plan_error":
            parts.append("<div class=card><h3><span class='status-dot d-err'></span>生成清理计划失败</h3>"
                         f"<p><b>{html.escape(str(progress.get('error', '')))}</b></p>"
                         f"<p><a class='btn' href='{self.px}/review'>返回审阅调整选择</a> "
                         f"<a class='btn ghost' href='{self.px}/plan-status'>查看计划状态</a></p>" + rescan + "</div>")
        elif phase == "apply_error":
            parts.append("<div class=card><h3><span class='status-dot d-err'></span>清理执行未完成</h3>"
                         f"<p><b>{html.escape(str(progress.get('error', '')))}</b></p>"
                         f"<p><a class='btn' href='{self.px}/apply-status'>查看删除状态与日志核对</a></p>" + rescan + "</div>")
        elif phase == "cancelled":
            # §三.2 已停止：独立结束状态——给停止位置、数量与「复用已有识别结果」
            # 的明确说法（缓存键 (path,stat)，不称精确断点续跑）。
            where = progress.get("stopped_at", "")
            stage = {"discover": "查找视频", "fingerprint": "识别内容", "grouping": "整理结果"}.get(where, "扫描")
            found = progress.get("found", 0)
            if where == "fingerprint" and progress.get("total"):
                detail = f"停止时正在「{stage}」：已发现 {found:,} 个视频，已识别 {progress.get('done', 0):,} / {progress.get('total', 0):,} 个。"
            elif where == "grouping":
                detail = f"停止时正在「{stage}」：{found:,} 个视频已识别完成。"
            else:
                detail = f"停止时正在「{stage}」：已发现 {found:,} 个视频。"
            parts.append("<div class=card><h3><span class='status-dot d-warn'></span>扫描已停止</h3>"
                         f"<p>{detail}</p>"
                         "<p class=hint>已成功计算的识别结果（画面指纹、缩略图等）已保留；"
                         "<b>再次扫描会复用已有识别结果</b>，只对没识别过或发生变化的文件重新计算。</p>"
                         f"<form method=post action='{self.px}/scan' data-scan-scope><button class='btn big'>再次扫描</button></form></div>")
        else:
            dot = "d-ok" if phase == "done" else "d-idle"
            if phase == "done":
                scan_id = progress.get("scan_id", "")
                summary = progress.get("summary") or {}
                skipped_total = int(summary.get("skipped_total", 0))
                with v.state(cfg, exclusive=False) as db:
                    scope_used = v.load_scope(db, scan_id)
                # §三.2 结束状态：完成 vs 完成但有跳过——同一 summary 给出数量、
                # 原因样本与下一步，页面不再自行猜测。
                stats = ""
                if summary:
                    stats = (f"<p class=hint>共识别 {summary.get('files', 0):,} 个视频："
                             f"完全重复 {summary.get('exact_groups', 0):,} 组、画面相似 {summary.get('visual_groups', 0):,} 组。</p>")
                    if summary.get("filtered_small"):
                        stats += (f"<p class=hint>已按最小体积过滤 {int(summary['filtered_small']):,} 个小于 "
                                  f"{int(summary.get('min_size_mb', 0))} MB 的视频文件。</p>")
                if skipped_total:
                    samples = [*(summary.get("scan_warning_samples") or []), *(summary.get("fingerprint_error_samples") or [])]
                    sample_html = "".join(f"<li>{html.escape(str(s))}</li>" for s in samples[:5])
                    skip_html = (f"<p style='margin-top:8px'><span class='badge b-warn'>完成，但有 {skipped_total} 处跳过</span> "
                                 "本轮未能识别以下文件或目录（消失、不可读或视频损坏），不影响其余结果：</p>"
                                 f"<ul class=plain>{sample_html}</ul>"
                                 "<p class=hint>下次扫描会自动重试被跳过的部分。</p>")
                    title = "扫描完成（部分内容被跳过）"
                else:
                    skip_html = ""
                    title = "扫描完成"
                parts.append(f"<div class=card><h3><span class='status-dot {dot}'></span>{title}</h3>"
                             f"<p class=hint>本次范围：{html.escape(scan_scope_label(cfg, scope_used))}。</p>{stats}{skip_html}"
                             "<p class=hint>扫描会逐个读取视频画面并计算指纹；之后再次扫描会自动跳过没变化的文件，速度很快。</p>"
                             f"<a class='btn big' href='{self.px}/review?scan={scan_id}'>查看发现的重复视频</a> "
                             f"<form method=post style=display:inline action='{self.px}/report'>"
                             f"<input type=hidden name=scan value='{html.escape(scan_id)}'>"
                             "<button class='btn ghost'>导出审计报告</button></form> "
                             f"<form method=post style=display:inline action='{self.px}/scan' data-scan-scope>"
                             "<button class='btn ghost'>重新扫描</button></form></div>")
            else:
                parts.append("<div class=card><h3><span class='status-dot d-idle'></span>空闲，尚未扫描</h3>"
                             "<p class=hint>扫描会逐个读取视频画面并计算指纹，大文件夹首次可能需要数小时；期间建议暂停下载和文件整理。"
                             "之后再次扫描会自动跳过没变化的文件，速度很快。</p>"
                             f"<form method=post action='{self.px}/scan' data-scan-scope>"
                             "<button class='btn big'>开始扫描</button></form></div>")
        # 指标大数字卡：单一来源 = scans.summary（Review 26.10.12 §四D/P2「首页
        # 重复计算建议」收口：扫描完成时随结果持久化的聚合指标，候选口径与审阅
        # 页「应用建议」同源）；旧库行缺摘要时由 scan_metrics 按需现算，只读。
        metrics = None
        if not (scanning or applying or plan_running):
            with v.state(cfg, exclusive=False) as db:
                row = db.execute("SELECT id FROM scans ORDER BY created DESC LIMIT 1").fetchone()
                if row:
                    m = v.scan_metrics(db, cfg, row[0])
                    if m:
                        metrics = (m["groups"], m["candidates"], m["reclaim"], m["files"])

        def _metric(num, lab, sub):
            return (f"<div class=metric><div class=num>{num}</div><div class=lab>{lab}</div>"
                    f"<div class=sub>{sub}</div></div>")

        if metrics:
            g_n, c_n, reclaim, files_n = metrics
            human = (f"{reclaim / 2**30:.1f} GB" if reclaim >= 2**30
                     else f"{reclaim / 2**20:.1f} MB" if reclaim >= 2**20
                     else f"{reclaim / 2**10:.0f} KB")
            m_html = (_metric(f"{g_n:,}", "重复组", "疑似重复或相似的视频分组")
                      + _metric(f"{c_n:,}", "建议可清理", "点「应用建议」才会勾选的文件数")
                      + _metric(human, "可释放空间", "清理全部建议项后预计释放")
                      + _metric(f"{files_n:,}", "视频总数", "最近一次扫描覆盖的文件"))
        elif scanning:
            # 真机验收 26.10.13 反馈1 + §6 去承诺化：扫描中四卡实时渲染——重复
            # 指标取已识别部分，为初步值（不写「≥」下界前缀、不承诺「可释放
            # 空间」），统一副标注「扫描结束后可能调整」；视频总数为已发现/
            # 已识别数。引擎 progress 字段名与数值口径不变，只改呈现文案。
            found = progress.get("found", 0) or progress.get("total", 0)
            b_n = int(progress.get("dup_bytes", 0))
            human = (f"{b_n / 2**30:.1f} GB" if b_n >= 2**30
                     else f"{b_n / 2**20:.1f} MB" if b_n >= 2**20
                     else f"{b_n / 2**10:.0f} KB")
            m_html = (f"<div class=metric><div class=num id=m-g>{int(progress.get('dup_groups', 0)):,}</div><div class=lab>完全重复候选（初步）</div><div class=sub>扫描结束后可能调整</div></div>"
                      f"<div class=metric><div class=num id=m-c>{int(progress.get('dup_clean', 0)):,}</div><div class=lab>建议可清理</div><div class=sub>扫描结束后可能调整</div></div>"
                      f"<div class=metric><div class=num id=m-s>{human}</div><div class=lab>候选文件合计大小</div><div class=sub>扫描结束后可能调整</div></div>"
                      f"<div class=metric><div class=num id=m-v>{found:,}</div><div class=lab>视频总数</div><div class=sub>已发现（识别进行中）</div></div>")
        else:
            m_html = (_metric("—", "重复组", "完成扫描后显示")
                      + _metric("—", "建议可清理", "完成扫描后显示")
                      + _metric("—", "可释放空间", "完成扫描后显示")
                      + _metric("—", "视频总数", "完成扫描后显示"))
        parts.append("<div class=metrics>" + m_html + "</div>")
        dirs = "".join(
            f"<div class=card><h3>{ICONS['folder']} <code>{html.escape(r['path'])}</code></h3>"
            f"<p class=role>{'<span class=\"badge b-ok\">读写授权：确认后可删除此处重复视频</span>' if r['role'] == 'cleanup' else '<span class=\"badge b-ref\">只读授权：仅作对比参考，绝不删除</span>'}</p>"
            # 真机验收 26.10.13 反馈2：授权根本身可勾选（整个文件夹），不必
            # 点开逐个勾子目录。容器带 .tree 使既有收集器一并收集该勾选。
            f"<p class=tree style='margin:2px 0'><label style='font-weight:500'>"
            f"<input type=checkbox onchange=updateScopeSummary() data-root='{html.escape(r['id'], True)}' data-rel='' data-whole=1 value='{html.escape(r['id'], True)}:'> "
            "扫描整个文件夹（含所有子目录）</label></p>"
            f"<p style='margin:2px 0'><button type=button class='btn ghost sm' onclick=\"browseTree(this,'{html.escape(r['id'], True)}')\">或展开勾选子文件夹</button></p>"
            f"<div id='tree-{html.escape(r['id'], True)}' style='display:none'></div></div>"
            for r in cfg["roots"])
        # §三.1：扫描范围显式双模式——「全部授权文件夹」与「只扫描勾选的文件夹」
        # 由用户明确选择；自选模式未勾选任何子文件夹时禁止启动（前端不提交 +
        # 服务端 400 双保险），不再是「未勾选=扫描全部」的隐式回退。
        # 已有审阅草稿时说明旧草稿归属：草稿绑定扫描编号（scan_guard），新扫描
        # 生成新编号，绝不自动沿用旧选择。
        draft_note = ""
        with v.state(cfg, exclusive=False) as db:
            drow = db.execute("SELECT d.scan FROM drafts d JOIN scans s ON s.id=d.scan "
                              "ORDER BY s.created DESC LIMIT 1").fetchone()
        if drow:
            draft_note = ("<p class=hint>上次审阅的选择草稿保存在扫描 <code>"
                          + html.escape(str(drow[0])[:12]) + "…</code> 名下（可在「历次扫描」回到该页继续）；"
                          "<b>新扫描会生成新编号，不会沿用旧选择</b>。</p>")
        prefs = v.read_preferences(cfg)
        active_hw = v.select_hwaccel(cfg)
        perf_labels = {"eco": "节能低占用", "balanced": "均衡模式", "fast": "高性能模式"}
        if active_hw:
            accel_note = f"GPU 硬解（{active_hw['backend'].upper()} · {active_hw['device']}）"
        elif prefs["hwaccel"] == "cpu":
            accel_note = "已指定仅使用 CPU 软解"
        else:
            accel_note = "CPU 低占用软解（未检测到可用 GPU 硬解）"
        min_labels = {0: "不限制大小", 10: "10 MB 以上", 50: "50 MB 以上", 100: "100 MB 以上", 500: "500 MB 以上", 1024: "1 GB 以上"}
        min_opts = "".join(
            f"<option value='{m}'{' selected' if prefs['min_size_mb'] == m else ''}>{min_labels[m]}</option>"
            for m in v.MIN_SIZE_OPTIONS)
        strat_defs = (
            ("standard", "标准查重（推荐）", "精确重复 + 画面相似；识别改名复制与不同清晰度/转码版本"),
            ("exact", "极速查重（仅完全一致）", "只比对文件大小与字节哈希，不解码视频；零 CPU/GPU 负担，速度最快"),
            ("deep", "深度画面相似", "放宽画面与时长容差，识别轻微裁剪、去片头或大幅压制版本"),
        )
        strat_html = "".join(
            f"<label class='strategy-opt'><input type=radio name=vd-scan-strategy value='{val}'"
            f"{' checked' if prefs['scan_mode'] == val else ''}>"
            f"<div><strong>{title}</strong><span>{desc}</span></div></label>"
            for val, title, desc in strat_defs)
        parts.append("<h2>扫描方式与加速</h2>"
                     "<div class=card>"
                     f"<div class=strategy-grid>{strat_html}</div>"
                     "<div class=form-row>"
                     f"<label>忽略小视频 <select id=vd-min-size>{min_opts}</select></label>"
                     f"<span class=hint>当前解码：{html.escape(accel_note)} · {perf_labels.get(prefs['perf_profile'], '节能低占用')} · "
                     f"<a href='{self.px}/config'>在设置中调整</a></span>"
                     "</div></div>"
                     "<h2>扫描范围</h2>"
                     "<p class=hint>在「系统设置 → 应用 → 访问权限」中增删文件夹；改动后重启本应用生效。</p>"
                     + draft_note
                     + "<p class=mode-picker>"
                     "<label><input type=radio name=vd-scan-mode value=all checked onchange=updateScopeSummary()> 扫描全部已授权文件夹</label>"
                     "<label><input type=radio name=vd-scan-mode value=pick onchange=updateScopeSummary()> 只扫描勾选的文件夹</label>"
                     "</p>"
                     f"<div class=grid>{dirs}</div>"
                     "<p id=scope-summary class=hint>当前选择：扫描全部已授权文件夹</p>")
        # 子文件夹树：懒加载浏览 + 勾选；勾选绑定根身份（rootid:rel），服务端只认该根下的该子目录
        parts.append("""<script>
const VD_ROOTS = """ + json.dumps({r["id"]: {"path": r["path"], "role": r["role"]} for r in cfg["roots"]}, ensure_ascii=False).replace("</", "<\\/") + """;
const treeCache = {};
async function browseTree(btn, rootId){
  const box = document.getElementById('tree-' + rootId);
  if (box.style.display === 'none') {
    box.style.display = 'block';
    if (!box.dataset.loaded) { await loadDir(rootId, '', box); box.dataset.loaded = '1'; }
  } else { box.style.display = 'none'; }
}
async function loadDir(rootId, rel, container){
  const key = rootId + '|' + rel;
  const spinner = document.createElement('div');
  spinner.className = 'hint'; spinner.textContent = '加载中…';
  container.appendChild(spinner);
  const qs = new URLSearchParams({root: rootId, rel: rel});
  const res = await fetch('""" + self.px + """/browse?' + qs);
  spinner.remove();
  if (!res.ok) { container.textContent += '（此文件夹无法读取）'; return; }
  const dirs = await res.json();
  if (!dirs.length) { container.innerHTML += '<div class=hint>（没有子文件夹了）</div>'; return; }
  const ul = document.createElement('ul');
  ul.className = 'tree';
  for (const d of dirs) {
    const li = document.createElement('li');
    const label = document.createElement('label');
    const cb = document.createElement('input');
    cb.type = 'checkbox'; cb.value = rootId + ':' + d.rel;
    cb.dataset.root = rootId; cb.dataset.rel = d.rel;
    cb.addEventListener('change', updateScopeSummary);
    label.appendChild(cb);
    label.appendChild(document.createTextNode(' ' + d.name));
    li.appendChild(label);
    const childBox = document.createElement('div');
    childBox.className = 'subtree'; childBox.style.display = 'none';
    const expander = document.createElement('span');
    expander.textContent = ' ▸'; expander.className = 'hint'; expander.style.cursor = 'pointer';
    expander.onclick = async () => {
      if (childBox.style.display === 'none') {
        childBox.style.display = 'block';
        if (!childBox.dataset.loaded) { await loadDir(rootId, d.rel, childBox); childBox.dataset.loaded = '1'; }
        expander.textContent = ' ▾';
      } else { childBox.style.display = 'none'; expander.textContent = ' ▸'; }
    };
    label.appendChild(expander);
    li.appendChild(childBox);
    ul.appendChild(li);
  }
  container.appendChild(ul);
}
function scanMode(){
  const r = document.querySelector('input[name="vd-scan-mode"]:checked');
  return r ? r.value : 'all';
}
function pickedItems(){
  // 反馈2：根级勾选（data-whole）覆盖该根的全部子选择——收集时跳过被
  // 整根覆盖的子目录勾选，避免「已选 N 处」把已包含的子目录重复计数。
  const whole = new Set();
  document.querySelectorAll('.tree input[data-whole]:checked').forEach(cb => whole.add(cb.dataset.root));
  const items = [];
  document.querySelectorAll('.tree input:checked').forEach(cb => {
    if (cb.dataset.whole || !whole.has(cb.dataset.root)) items.push(cb);
  });
  return items;
}
function pickedScope(){
  return pickedItems().map(cb => cb.value);
}
function updateScopeSummary(){
  const el = document.getElementById('scope-summary');
  if (scanMode() === 'all') { el.textContent = '当前选择：扫描全部已授权文件夹'; return; }
  const picked = pickedItems().map(cb => {
    const info = VD_ROOTS[cb.dataset.root] || {};
    const loc = (info.path || cb.dataset.root) + (cb.dataset.rel ? '/' + cb.dataset.rel : '');
    return (cb.dataset.whole ? '整个 ' + loc : loc) + (info.role === 'reference' ? '（仅参考）' : '（可清理）');
  });
  el.textContent = picked.length ? '已选择 ' + picked.length + ' 处：' + picked.join('、')
                                 : '尚未勾选任何文件夹——可勾选整个文件夹，或展开勾选子文件夹；也可改选「扫描全部已授权文件夹」';
}
// Review 26.10.12 P1：显式 submit 监听 + preventDefault，取消确认绝不提交。
// 旧内联 onsubmit='return startScopedScan(this)' 因 async 返回 Promise 恒真值，
// confirm 取消后表单照样提交；函数体内本无 await，改回同步布尔即可被监听器使用。
// §三.1：模式随表单显式提交（scope_mode）；自选模式未勾选任何子文件夹时
// 禁止启动（alert 后不提交，服务端同样拒绝），绝不悄悄变成全盘扫描。
function startScopedScan(form){
  const mode = scanMode();
  const picked = pickedScope();
  if (mode === 'pick') {
    if (!picked.length) {
      alert('「只扫描勾选的文件夹」需要先勾选至少一个文件夹（可勾选整个文件夹，或展开勾选子文件夹）；如要扫描全部，请选择「扫描全部已授权文件夹」。');
      return false;
    }
    if (!confirm('只扫描勾选的 ' + picked.length + ' 处文件夹，现在开始吗？')) return false;
  } else if (!confirm('将扫描全部已授权文件夹，现在开始吗？')) {
    return false;
  }
  form.querySelectorAll('input[data-dyn-scope]').forEach(el => el.remove());
  const stratEl = document.querySelector('input[name="vd-scan-strategy"]:checked');
  const strat = stratEl ? stratEl.value : 'standard';
  const minEl = document.getElementById('vd-min-size');
  const minSize = minEl ? minEl.value : '0';
  const stratInput = document.createElement('input');
  stratInput.type = 'hidden'; stratInput.name = 'scan_mode'; stratInput.value = strat; stratInput.dataset.dynScope = '1';
  form.appendChild(stratInput);
  const minInput = document.createElement('input');
  minInput.type = 'hidden'; minInput.name = 'min_size_mb'; minInput.value = minSize; minInput.dataset.dynScope = '1';
  form.appendChild(minInput);
  const modeInput = document.createElement('input');
  modeInput.type = 'hidden'; modeInput.name = 'scope_mode'; modeInput.value = mode; modeInput.dataset.dynScope = '1';
  form.appendChild(modeInput);
  for (const v of picked) {
    const input = document.createElement('input');
    input.type = 'hidden'; input.name = 'scope'; input.value = v; input.dataset.dynScope = '1';
    form.appendChild(input);
  }
  return true;
}
document.querySelectorAll('form[data-scan-scope]').forEach(f => f.addEventListener('submit', e => {
  if (!startScopedScan(f)) e.preventDefault();
}));
</script>""")
        with v.state(cfg, exclusive=False) as db:
            scans = db.execute("SELECT id,created,scope,options FROM scans ORDER BY created DESC LIMIT 10").fetchall()
        if scans:
            mode_badges = {
                "exact": " <span class='badge b-ref'>极速</span>",
                "standard": " <span class='badge b-ok'>标准</span>",
                "deep": " <span class='badge b-warn'>深度</span>",
            }
            def _opt_badge(raw_opt):
                if not raw_opt:
                    return ""
                try:
                    data = json.loads(raw_opt)
                    return mode_badges.get(data.get("mode"), "") if isinstance(data, dict) else ""
                except (ValueError, TypeError):
                    return ""
            rows = "".join(
                f"<tr><td><code>{s[:12]}…</code></td><td>{created}</td>"
                f"<td class=hint>{html.escape(scan_scope_label(cfg, json.loads(scope) if scope else None))}{_opt_badge(opt_raw)}</td>"
                f"<td><a class='btn ghost sm' href='{self.px}/review?scan={s}'>查看重复情况</a></td></tr>"
                for s, created, scope, opt_raw in scans)
            parts.append("<h2>历次扫描</h2><table><tr><th>编号</th><th>时间</th><th>范围</th><th></th></tr>" + rows + "</table>")
        else:
            parts.append("<h2>历次扫描</h2><p class=hint>还没有扫描记录。完成第一次扫描后，这里可以查看每组重复视频。</p>")
        self.page("".join(parts), active=active or "home")

    # --- config ---------------------------------------------------------------
    def get_config(self, qs=None, active=""):
        cfg = self.cfg_or_none()
        if cfg is None or not cfg["roots"]:
            self.get_home()
            return
        dirs = "".join(
            f"<tr><td><code>{html.escape(r['path'])}</code></td>"
            f"<td>{'<span class=\"badge b-ok\">读写：可清理</span>' if r['role'] == 'cleanup' else '<span class=\"badge b-ref\">只读：仅参考</span>'}</td></tr>"
            for r in cfg["roots"])
        banner = ""
        if (qs or {}).get("saved"):
            banner = (f"<div class='card banner'><p class=m0>{ICONS_S['done']} 解码加速与资源占用设置已保存，将在下次扫描与预览时生效。</p></div>")
        if (qs or {}).get("cleaned"):
            rt = (qs.get("thumbs") or ["0"])[0]
            rp = (qs.get("previews") or ["0"])[0]
            mb = (qs.get("mb") or ["0"])[0]
            banner += (f"<div class='card banner'><p class=m0>{ICONS_S['done']} 已清理无用缓存：{html.escape(rt)} 个缩略图、"
                       f"{html.escape(rp)} 个多帧预览文件（约 {html.escape(mb)} MB）。</p></div>")
        running_task = self.active_task()
        if running_task is not None and running_task["type"] == "plan":
            banner += f"<div class='card banner'><p class=m0>{ICONS_S['clock']} 清理计划正在后台生成。<a href='{self.px}/plan-status?task={running_task['id']}'>查看进度</a></p></div>"
        prefs = v.read_preferences(cfg)
        hw_info = v.detect_hwaccel(cfg, force=bool((qs or {}).get("saved")))
        active_hw = v.select_hwaccel(cfg)
        if hw_info.get("available"):
            avail_text = "、".join(
                f"{it['backend'].upper()}（{it['device']}，{Path(it['ffmpeg']).name}）"
                for it in hw_info["available"]
            )
            hw_status_html = f"<p><span class='badge b-ok'>硬件加速已就绪</span> 可用后端：{html.escape(avail_text)}</p>"
        else:
            notes_html = "<br>".join(html.escape(n) for n in (hw_info.get("notes") or ["未检测到可用 GPU 硬解，使用 CPU 软解"]))
            hw_status_html = f"<p><span class='badge b-warn'>当前使用 CPU</span> {notes_html}</p>"
        hw_opts = "".join(
            f"<option value='{val}'{' selected' if prefs['hwaccel'] == val else ''}>{label}</option>"
            for val, label in (
                ("auto", "自动选择（推荐：优先 GPU 硬解，不支持自动回退 CPU）"),
                ("vaapi", "VAAPI（Intel / AMD 核显推荐）"),
                ("cuda", "NVIDIA CUDA（NVDEC）"),
                ("qsv", "Intel QSV"),
                ("cpu", "仅使用 CPU 软解"),
            )
        )
        perf_opts = "".join(
            f"<option value='{val}'{' selected' if prefs['perf_profile'] == val else ''}>{label}</option>"
            for val, label in (
                ("eco", "节能低占用（推荐 NAS：单解码线程 + 低 CPU/I/O 优先级，防止设备卡顿）"),
                ("balanced", "均衡模式（2 解码线程 + 低优先级）"),
                ("fast", "高性能模式（多解码线程，适合性能富余主机）"),
            )
        )
        accel_diag = f"GPU {active_hw['backend'].upper()} ({Path(active_hw['ffmpeg']).name})" if active_hw else f"CPU ({prefs['perf_profile']})"
        self.page(
            banner +
            "<h1>设置</h1><p class=lead>这里展示当前授权目录、解码加速与维护工具。</p>"
            "<div class=card><h2>扫描范围</h2>"
            "<p>来自「系统设置 → 应用 → 视频查重助手 → 访问权限」：</p>"
            "<table><tr><th>文件夹</th><th>授权与含义</th></tr>" + dirs + "</table>"
            "<p class=hint>想增删文件夹或改权限？在上述设置页操作，然后到应用中心停止并启动本应用。"
            "改动后旧的扫描结果作废，需要重新扫描（已识别过的文件不会重复耗时）。</p></div>"
            "<div class=card><h2>解码加速与性能</h2>"
            + hw_status_html +
            f"<form method=post action='{self.px}/preferences'>"
            f"<div class=form-row><label>解码方式 <select name=hwaccel>{hw_opts}</select></label></div>"
            f"<div class=form-row><label>CPU 资源占用 <select name=perf_profile>{perf_opts}</select></label></div>"
            "<p class=hint>硬件加速开启后若遇到个别冷门视频编码无法硬解，会自动回退 CPU 软解保证扫描完成。</p>"
            "<button class='btn sm'>保存加速与性能设置</button></form></div>"
            "<div class=card><h2>删除记录存档</h2>"
            f"<p>每次执行删除，都会在共享文件夹 <code>{html.escape(cfg.get('export_dir', ''))}</code> 留下一份"
            "<strong>删除明细记录</strong>（删了哪些文件、何时、多大），您在文件管理器里随时能查，作为事后核对依据。</p>"
            "<p class=hint>视频预览图和扫描数据库属于应用内部数据，不在共享目录中。</p>"
            f"<form method=post action='{self.px}/cache/clean' style='margin-top:10px' "
            "data-confirm='将清理不再被已保存扫描记录引用的缩略图与多帧预览缓存（不影响指纹缓存与扫描记录），继续吗？'>"
            "<button class='btn ghost sm'>清理无用缩略图与预览缓存</button></form></div>"
            "<h2>诊断信息</h2><div class=card><p>应用版本 <code>"
            + html.escape(v.VERSION) + "</code> · 引擎 " + html.escape(tool_versions(cfg))
            + " · 加速 <code>" + html.escape(accel_diag) + "</code>"
            + "</p><p class=hint>运行日志（最近部分，反馈问题时请截图）：</p><pre>"
            + html.escape(self.tail_log(cfg, 25)) + "</pre></div>"
            "<details><summary>原始配置（JSON）</summary><pre>"
            + html.escape(json.dumps({k: val for k, val in sorted(cfg.items()) if not k.startswith('_')}, ensure_ascii=False, indent=2, default=str))
            + "</pre></details>", active=active or "config")

    def post_preferences(self, qs):
        cfg = self.cfg()
        hw = (qs.get("hwaccel") or [""])[0].strip()
        prof = (qs.get("perf_profile") or [""])[0].strip()
        if not hw or not prof:
            self.page(self.error_body("参数不完整", "请选择解码加速方式与资源占用档位。"), status=400, active="config")
            return
        v.save_preferences(cfg, {"hwaccel": hw, "perf_profile": prof})
        v.clear_hwaccel_cache()
        self.redirect("/config?saved=1")

    def post_cache_clean(self, qs):
        cfg = self.cfg()
        try:
            res = v.cleanup_orphan_cache(cfg)
        except BlockingIOError as e:
            raise e
        mb = f"{res['freed_bytes'] / 2**20:.1f}"
        self.redirect(f"/config?cleaned=1&thumbs={res['removed_thumbs']}&previews={res['removed_previews']}&mb={mb}")

    # --- scan / cancel ----------------------------------------------------------
    def post_scan(self, qs):
        cfg = self.cfg()
        # 范围条目形如 rootid:相对路径（root id 不含冒号，首个冒号分隔），
        # 服务端按配置校验绑定与路径合法性。
        # §三.1：范围模式显式化——scope_mode=pick 必须携带范围条目，绝不静默
        # 回退全盘（前端未勾选不提交，此处兜底拒绝）；scope_mode=all 只扫全部，
        # 忽略树上残留的勾选；缺省（旧入口/直接 POST）维持「无 scope = 全部授权目录」。
        mode = (qs.get("scope_mode") or [""])[0]
        if mode not in ("", "all", "pick"):
            self.page(self.error_body("未知的扫描范围模式", "范围模式参数无效，请从页面重新提交。"), status=400, active="home")
            return
        scope_values = qs.get("scope", [])
        if mode == "pick" and not scope_values:
            self.page(self.error_body("还没有选择要扫描的文件夹",
                                      "「只扫描勾选的文件夹」需要先勾选至少一个文件夹"
                                      "（可勾选整个文件夹，或展开勾选子文件夹）；"
                                      "如要扫描全部，请改选「扫描全部已授权文件夹」。"), status=400, active="home")
            return
        if mode == "all":
            scope_values = []
        if scope_values:
            cfg["scan_scope"] = sorted(set(scope_values))
            v.scan_scope(cfg)  # Unsafe -> 400：未知根/绝对路径/../符号链接，验证在前不占任务
        prefs = v.read_preferences(cfg)
        raw_strat = (qs.get("scan_mode") or [""])[0].strip()
        raw_min = (qs.get("min_size_mb") or [""])[0].strip()
        if raw_strat and raw_strat not in v.SCAN_MODES:
            self.page(self.error_body("未知的扫描方式", "扫描方式参数无效，请从概览页重新选择后开始扫描。"), status=400, active="home")
            return
        if raw_min:
            try:
                min_mb = int(raw_min)
            except ValueError:
                min_mb = -1
            if min_mb not in v.MIN_SIZE_OPTIONS:
                self.page(self.error_body("无效的文件大小阈值", "最小文件大小参数无效，请从概览页重新选择。"), status=400, active="home")
                return
        else:
            min_mb = prefs["min_size_mb"]
        scan_mode = raw_strat or prefs["scan_mode"]
        cfg["scan_mode"] = scan_mode
        cfg["min_size_mb"] = min_mb
        v.scan_options(cfg)
        if raw_strat or raw_min:
            v.save_preferences(cfg, {"scan_mode": scan_mode, "min_size_mb": min_mb})
        # §四B：配置与参数验证完成后才占用任务；检查与占用在操作锁内原子完成，
        # 忙碌判断不再依赖进程内布尔（Web 与 CLI 共用同一把锁）。
        try:
            task = tasks.claim(cfg, "scan")
        except tasks.Busy as busy:
            self.busy_page(busy)
            return
        try:
            threading.Thread(target=scan_worker, args=(cfg,), daemon=True).start()
        except Exception as e:
            self._fail_claimed_task(cfg, task["id"], e)
            self.note_exception(e)
            self.page(self.error_body("无法启动后台任务", str(e)), status=500, active="home")
            return
        # §四B：POST 成功一律 303 → 带任务 ID 的 GET 页（概览即扫描进度页），
        # 响应体不含脚本，刷新/回退不会重提 POST。
        self.redirect("/?task=" + task["id"])

    def post_cancel(self, qs):
        cfg = self.cfg()
        active = tasks.active(cfg)
        # §四B：停止绑定具体任务 ID，不能取消其他任务；不匹配/已终结即明确拒绝。
        task_id = (qs.get("task") or [""])[0]
        if task_id and (not active or active["id"] != task_id):
            self.page(self.error_body("没有匹配的运行中任务",
                                      "要停止的任务不存在或已经结束；请刷新页面后从当前任务卡操作。"), status=400, active="home")
            return
        if active and active["type"] == "plan" and task_id:
            if active["status"] != tasks.STOPPING and not tasks.request_stop(cfg, task_id):
                self.page(self.error_body("无法停止计划", "请刷新后核对当前任务。"), status=409)
                return
            self.redirect("/?task=" + task_id)
            return
        if active and active["type"] != "scan":
            self.page(self.error_body("该任务不支持在线停止",
                                      "当前运行的是「" + tasks.TYPE_LABELS.get(active["type"], "后台任务") +
                                      "」，为只读核对或删除安全流程，不能中途打断；请等待其完成。"), status=400, active="home")
            return
        if active:
            tasks.request_stop(cfg, active["id"])  # running→stopping，页面与任务行一致
        v.cancel_path(cfg).parent.mkdir(parents=True, exist_ok=True)
        v.cancel_path(cfg).touch()
        # §四B：POST 成功一律 303 → 概览（带被停止任务的 ID；无任务行时纯概览）
        self.redirect(("/?task=" + active["id"]) if active else "/")

    def post_report(self, qs):
        """审计报告导出（Review 26.10.12 §四F 独立操作）：显式触发、秒级完成，
        只读数据库 + 写 export_dir，不占用任务行——报告成败只影响本次应答，
        绝不改写扫描/清理的业务状态；失败经统一异常分支如实呈现错误页。"""
        cfg = self.cfg()
        scan_id = (qs.get("scan") or [""])[0]
        if not scan_id:
            with v.state(cfg, exclusive=False) as db:
                row = db.execute("SELECT id FROM scans ORDER BY created DESC LIMIT 1").fetchone()
            if not row:
                self.page(self.error_body("没有可导出的扫描", "还没有完成过扫描；请先完成扫描，再导出审计报告。"),
                          status=400, active="home")
                return
            scan_id = row[0]
        v.export_audit(cfg, scan_id)  # Unsafe(越界/配置变化)/OSError(export_dir 不可写) → 统一错误页
        self.redirect("/?report=done&scan=" + scan_id)

    # --- review -----------------------------------------------------------------
    # §四D/P2：审阅页服务端分页（每页 20 组）+ 超大分组成员预览（默认前 12 个，
    # ?full=<gid> 展开）——万级结果不再每次审阅全量加载文件记录与缩略图。
    REVIEW_PAGE_SIZE = 20
    GROUP_MEMBER_PREVIEW = 12

    @staticmethod
    def _qp(qs, name, default=""):
        value = (qs.get(name) or [""])[0].strip()
        return value or default

    def _review_filters(self, qs, groups, draft):
        """解析审阅筛选（§三.3/§四D）：类型 / 待处理-已处理 / 文件夹 / 名称。
        默认先显示完全相同结果（无完全相同组时回落全部）；已处理 = 草稿中该组
        有明确决定（待清理选择、跳过或已确认差异），未触碰即待处理。"""
        kind = self._qp(qs, "kind")
        if kind not in {"exact", "visual", "all"}:
            kind = "exact" if any(g["kind"] == "exact" for g in groups) else "all"
        state_f = self._qp(qs, "state")
        if state_f not in {"pending", "done", "all"}:
            state_f = "all"

        def decided(g):
            ent = draft["groups"].get(g["gid"]) or {}
            return bool(ent.get("clean") or ent.get("confirmed") or ent.get("skip"))

        shown, root_f, q_raw = [], self._qp(qs, "root"), self._qp(qs, "q")
        needle = q_raw.lower()
        for g in groups:
            if kind != "all" and g["kind"] != kind:
                continue
            if root_f and not any(k.startswith(root_f + ":") for k in g["members"]):
                continue
            if needle and not any(needle in k.rsplit("/", 1)[-1].lower() for k in g["members"]):
                continue
            if state_f == "pending" and decided(g):
                continue
            if state_f == "done" and not decided(g):
                continue
            shown.append(g)
        return {"kind": kind, "state": state_f, "root": root_f, "q": q_raw}, shown

    def _review_url(self, scan_id, page, f, full=""):
        """审阅页链接（翻页/展开）：保留全部当前筛选参数，避免翻页后回落默认。"""
        params = {"scan": scan_id, "page": str(page)}
        for name in ("kind", "state", "root"):
            if f[name]:
                params[name] = f[name]
        if f["q"]:
            params["q"] = f["q"]
        if full:
            params["full"] = full
        return f"{self.px}/review?{urlencode(params)}"

    def get_review(self, qs, active=""):
        scan_id = self._qp(qs, "scan")
        cfg = self.cfg()
        live_mode = False
        task = self.active_task()
        progress = v.read_progress(cfg) or {}
        scanning_now = task is not None and task["type"] == "scan"
        if not scan_id:
            if (scanning_now and progress.get("phase") in ("discover", "fingerprint", "grouping")
                    and progress.get("scan_id")):
                # 真机验收 26.10.13 反馈1：默认优先呈现进行中扫描的实时预览
                live_mode, scan_id = True, progress["scan_id"]
            else:
                with v.state(cfg, exclusive=False) as db:
                    row = db.execute("SELECT id FROM scans ORDER BY created DESC LIMIT 1").fetchone()
                if not row:
                    hint = ("扫描正在进行中，识别开始后这里会实时显示已发现的完全重复组；"
                            f"<a href='{self.px}/'>查看进度</a>。" if scanning_now else "")
                    self.page("<h1>还没有可审阅的结果</h1><p class=lead>先到概览页完成一次扫描，这里就会显示发现的重复视频。"
                              + hint + "</p>"
                              f"<p><a class=btn href='{self.px}/'>去概览</a></p>", active="review")
                    return
                scan_id = row[0]
        elif scanning_now and progress.get("scan_id") == scan_id \
                and progress.get("phase") in ("discover", "fingerprint", "grouping"):
            live_mode = True  # 显式打开运行中扫描 → 同样实时预览
        if scanning_now and not live_mode:
            self.page("<h1>扫描正在进行中</h1><p>请等扫描完成后再来审阅；<a href='" + self.px + "/'>查看进度</a>。</p>", status=503, active="review")
            return
        active = self.active_task()
        with v.state(cfg, exclusive=False) as db:
            # 组行轻量（成员 key 列表 + 持久化建议）；文件记录只按本页渲染需要加载
            if live_mode:
                groups = v.live_groups(db, scan_id)  # 进行中扫描的初步完全重复组（无 scans 行，不走 guard）
                draft = {"rev": 0, "groups": {}}
            else:
                groups = v.load_groups(db, scan_id)   # Unsafe（扫描不存在/配置变化）→ 统一 400 页
                draft = v.load_draft(db, cfg, scan_id)  # 草稿绑定本次扫描：新扫描/配置变化不继承旧选择
            filt, shown = self._review_filters(qs, groups, draft)
            total = len(shown)
            pages = max(1, -(-total // self.REVIEW_PAGE_SIZE))
            try:
                page = max(1, min(pages, int(self._qp(qs, "page") or "1")))
            except ValueError:
                page = 1
            page_groups = shown[(page - 1) * self.REVIEW_PAGE_SIZE:page * self.REVIEW_PAGE_SIZE]
            # 超大分组不全量加载（§四D/P2）：默认每组只取前 N 个成员；?full=<gid>
            # 的组展开全部。旧库行没有持久化建议时需全组成员现算建议（一次性）。
            wanted, full_param = set(), self._qp(qs, "full")
            for g in page_groups:
                if g.get("suggest") is None:
                    wanted.update(g["members"])
                elif full_param == g["gid"]:
                    wanted.update(g["members"])
                else:
                    wanted.update(g["members"][:self.GROUP_MEMBER_PREVIEW])
            captured = (v.live_files(db, scan_id, wanted) if live_mode
                        else v.load_files(db, cfg, scan_id, wanted))
        if not groups:
            if live_mode:
                self.page(f"<h1>审阅 · 扫描进行中</h1><div class=card><h3>{ICONS_S['clock']} 还没有发现完全重复的组</h3>"
                          f"<p class=hint>识别开始后这里会实时显示已发现的完全重复组（刷新页面查看最新）。"
                          f"<a href='{self.px}/'>查看扫描进度</a>。</p></div>"
                          f"<p><a class='btn ghost' href='{self.px}/review'>刷新</a> <a class='btn' href='{self.px}/'>返回概览</a></p>", active="review")
                return
            self.page(f"<h1>审阅</h1><div class=card><h3>{ICONS_S['sparkle']} 没有发现重复或相似的视频</h3>"
                      f"<p class=hint>这批文件夹里没有可清理的内容。</p></div>"
                      f"<p><a class='btn ghost' href='{self.px}/'>返回概览</a></p>", active="review")
            return
        if live_mode:
            banner = (f"<div class='card banner'><p class=m0>{ICONS_S['clock']} <b>扫描进行中——实时预览</b>："
                      "以下为<b>已识别部分</b>的完全重复候选（初步），数字与建议在扫描结束后可能调整（"
                      f"<a href='{self.px}/review'>刷新</a> 查看最新）；画面相似组要等扫描完成才会出现。"
                      "本页为只读预览——不能勾选、不能生成清理计划；扫描完成后从概览进入即可正常审阅。"
                      f"<a href='{self.px}/'>查看扫描进度</a></p></div>")
        else:
            banner = ""
        if not live_mode and active is not None and active["type"] == "plan":
            progress = v.read_progress(cfg) or {}
            banner = (f"<div class='card banner'><p class=m0>{ICONS_S['clock']} 清理计划正在后台生成"
                      f"（已核对 {progress.get('done', 0)}/{progress.get('total', 0)} 个文件）；生成期间本页仍可浏览，"
                      f"但请勿重复提交。<a href='{self.px}/plan-status?task={active['id']}'>查看进度</a></p></div>")
        if live_mode:
            lead = (f"共 {len(groups)} 组完全重复候选·初步（当前筛选 {total} 组）——识别仍在进行，"
                    "数字为已识别部分的初步值，扫描结束后可能调整。<span class='badge b-ref'>受保护</span>"
                    "的文件（只读文件夹或被多处引用的硬链接）不会进入清理计划。")
        else:
            lead = (f"共 {len(groups)} 组疑似重复（当前筛选 {total} 组）。"
                    "点文件卡上的「标记待清理」按钮勾选；<b>点画面进入并排比较</b>（画面不兼任勾选）。"
                    f"<span class='badge b-ref'>{ICONS_S['lock']} 受保护</span>"
                    "的文件（只读文件夹或被多处引用的硬链接）不会进入清理计划。<b>每组至少保留一个</b>；"
                    "保留多份、整组不清理都是正常决定。选择会自动保存为审阅草稿（只属于本次扫描）。")
        parts = [banner, f"<h1>审阅重复视频</h1><p class=lead>{lead}</p>"]
        if not live_mode:
            parts.append("<div class='card note'><p class=m0>" + ICONS_S['bulb'] +
                         " 初次进入<b>不预选任何清理项</b>。「内容完全一致」的组提供批量建议，点「应用建议」后才会勾选："
                         "优先保留受保护副本，否则按文件夹路径与文件名的稳定顺序保留第一份——不用文件大小判断质量。"
                         "「画面相似」只是候选线索：语言、音轨、字幕、剪辑版本可能不同，请看预览图确认是同一内容再标记；"
                         "外挂字幕不一致或读取异常的组不做批量建议，会列出原因，需人工判断。</p></div>")
        # --- 筛选表单（§三.3：类型 / 待处理-已处理 / 文件夹 / 名称）---------------
        def option(value, label, current):
            return f"<option value='{value}'{' selected' if value == current else ''}>{label}</option>"
        root_opts = "".join(f"<option value='{r['id']}'{' selected' if r['id'] == filt['root'] else ''}>"
                            f"{html.escape(r['path'])}</option>" for r in cfg["roots"])
        parts.append(
            f"<form method=get id=filter-form action='{self.px}/review' class=card style='padding:14px 18px'>"
            f"<input type=hidden name=scan value='{scan_id}'>"
            "<div class=chain>"
            f"<label>类型 <select name=kind>{''.join([option('exact', '完全相同', filt['kind']), option('visual', '画面相似待比较', filt['kind']), option('all', '全部', filt['kind'])])}</select></label> "
            f"<label>状态 <select name=state>{''.join([option('all', '全部组', filt['state']), option('pending', '待处理', filt['state']), option('done', '已处理', filt['state'])])}</select></label> "
            f"<label>文件夹 <select name=root><option value=''>全部</option>{root_opts}</select></label> "
            f"<label>名称 <input name=q value='{html.escape(filt['q'])}' placeholder='文件名包含…' style='width:150px'></label> "
            "<button class='btn sm'>筛选</button> "
            f"<a class='btn ghost sm' href='{self.px}/review?scan={scan_id}'>重置</a>"
            "</div></form>")

        def suggest_of(g):
            # 建议单一来源：扫描时持久化的 groups.suggest；旧库行 NULL 才现算
            return g["suggest"] if g.get("suggest") is not None else \
                v.suggest_members(cfg, [captured[k] for k in g["members"]], g.get("exacts"))

        def names_of(keys):
            labels = [f"<span title='{html.escape(k)}'>{html.escape(k.split(':', 1)[1].rsplit('/', 1)[-1])}</span>"
                      for k in keys[:3]]
            return "、".join(labels) + (f" 等 {len(keys)} 个" if len(keys) > 3 else "")

        page_sug = {g["gid"]: suggest_of(g) for g in page_groups}
        if not live_mode:
            parts.append("<script>VD_SUGGEST=" +
                         json.dumps({gid: {"clean": s["clean"], "reset": sorted(s["keep"])}
                                     for gid, s in page_sug.items() if s["clean"] or s["keep"]},
                                    ensure_ascii=False).replace("</", "<\\/") + ";</script>")
        for g in page_groups:
            gid = g["gid"]
            ent = draft["groups"].get(gid) or {}
            clean = set(ent.get("clean") or [])
            skip = bool(ent.get("skip"))
            expanded = full_param == gid
            keys_shown = g["members"] if expanded else g["members"][:self.GROUP_MEMBER_PREVIEW]
            hidden_n = len(g["members"]) - len(keys_shown)
            members = [captured[k] for k in keys_shown]
            s = page_sug[gid]
            kind_badge = ("<span class='badge b-ok'>内容完全一致</span>" if g["kind"] == "exact"
                          else "<span class='badge b-warn'>画面相似 · 请确认是同一内容</span>")
            head_extra = f"{len(g['members'])} 个文件"
            if not hidden_n:  # 成员全部加载时才给合计大小（截断预览不误导）
                head_extra += f" · 合计 {sum(captured[k]['stat']['size'] for k in g['members']) / 2**20:.0f} MB"
            compare_url = f"{self.px}/compare?scan={scan_id}&gid={html.escape(gid)}"
            group_btns = ""
            if not live_mode:  # 只读预览不带比较/建议/勾选交互（比较页依赖完成态数据）
                group_btns = f"<a class='btn ghost sm' href='{compare_url}'>并排比较</a> "
                if g["kind"] != "exact":
                    # 真机验收 26.10.14 反馈1：画面相似组也能批量处理——保留
                    # 第一份、其余预勾选待清理；差异确认门槛照旧，不绕过。
                    group_btns += ("<button type=button class='btn ghost sm' onclick='batchMarkVisual(this)' "
                                   "title='按列表顺序保留第一份，其余标记待清理；有差异的组仍需在并排比较页确认'>"
                                   "批量标记：保留第一份</button> ")
                if s["clean"]:
                    group_btns += (f"<button type=button class='btn ghost sm' onclick='applySuggest(\"{gid}\")'>"
                                   "应用本组建议</button>")
                group_btns += ("<button type=button class='btn ghost sm' onclick='clearPicks(this.closest(\".card\"))'>"
                               "清空勾选</button> ")
                group_btns += (f"<button type=button class='btn ghost sm' onclick='toggleSkip(this)'>"
                               f"{'取消跳过' if skip else '跳过本组'}</button>")
            skip_badge = (f"<span class='badge b-warn skip-badge' style='{'display:none' if not skip else ''}'>"
                          "已跳过 · 本组不参与本次清理</span>")
            # 组内差异提示（产品决策 2026-10-14：不再强制确认——提示保留、
            # 门槛移除）。差异用已加载成员的元数据零 IO 现算（超大组截断预览
            # 时可能不全，仅供提示）。
            g_notes = v.media_diff_notes([m.get("meta") or {} for m in members])
            if clean and g_notes:
                diff_html = (f"<div class=diffnote>{ICONS_S['bulb']} 本组存在 {'、'.join(g_notes)} 差异"
                             "（语言/字幕/剪辑版本可能不同），清理前建议<a href='" + compare_url + "'>并排比较</a>核对。</div>")
            else:
                diff_html = ""
            advice = []
            if s["keep"]:
                keeps = "、".join(
                    f"<b title='{html.escape(k)}'>{html.escape(k.split(':', 1)[1].rsplit('/', 1)[-1])}</b>"
                    f"（{html.escape(reason)}）" for k, reason in s["keep"].items())
                advice.append(f"批量建议——保留：{keeps}。")
            if s["clean"]:
                advice.append(f"建议清理：{names_of(s['clean'])}（与保留副本字节完全一致）。")
            for skipinfo in s["skipped"]:
                advice.append(f"{ICONS_S['bulb']} 不做批量建议：{html.escape(skipinfo['reason'])}"
                              f"（涉及 {names_of(skipinfo['members'])}）。")
            if s["manual"]:
                advice.append(f"其余 {len(s['manual'])} 个画面相似但内容不同的版本不做字节级批量建议，"
                              "可点「批量标记：保留第一份」预勾选或逐项手动标记。")
            if not advice:
                advice.append("画面相似候选：分辨率、音轨、字幕或剪辑版本可能不同，可点「批量标记：保留第一份」"
                              "先勾选（底部还有全部相似组的一次性批量标记），或逐项手动标记；"
                              "组内差异会以提示条标注，建议清理前并排比较核对。")
            parts.append(f"<div class=card data-gid='{html.escape(gid)}' data-kind='{g['kind']}'"
                         f" data-skip='{1 if skip else 0}'"
                         f" data-skip-reason='{html.escape(str(ent.get('skip_reason') or ''), True)}'>"
                         f"<div class=g-head><h3>{kind_badge} {head_extra}</h3>{skip_badge}<span class=grow></span>"
                         + group_btns +
                         f"</div><div class=hint style='margin:6px 0 0'>{' '.join(advice)}</div>{diff_html}<div class=tiles>")
            for item in members:
                k = v.key(item)
                root = next(r for r in cfg["roots"] if r["id"] == item["root"])
                protected = root["role"] == "reference" or item["stat"]["nlink"] > 1
                picked = k in clean and not skip
                meta = item.get("meta", {})
                distance = ""
                if g["kind"] == "visual" and item.get("vhash") and len(members) > 1:
                    others = [m for m in members if m is not item and m.get("vhash")]
                    if others:
                        distance = min(
                            round(sum(v.hamming(x, y) for x, y in zip(item["vhash"], o["vhash"])) / len(v.FRAME_POSITIONS), 1)
                            for o in others
                        )
                compare_url = f"{self.px}/compare?scan={scan_id}&gid={html.escape(gid)}"
                thumb = (f"<img src='{self.px}/thumb?scan={scan_id}&f={html.escape(k)}' loading=lazy "
                         "onerror='vdThumbFail(this)' alt='点击进入并排比较'>"
                         if item.get("thumb") else "<div class=thumb-blank></div>")
                # §三.3/P0：默认全部保留（不预选）；状态从服务端草稿恢复（§四D）。
                # 画面/名称是进入比较页的链接；勾选由 pickbtn 显式承担，不兼任。
                badge = (f"<span class='badge b-ref corner' title='只读文件夹或硬链接，不会进入清理计划'>"
                         f"{ICONS_S['lock']} 受保护</span>" if protected
                         else f"<span class='badge corner {'b-err' if picked else 'b-ok'}' data-st>"
                         f"{'待清理' if picked else '保留'}</span>")
                cls = "tile prot" if protected else ("tile sel" if picked else "tile")
                if live_mode:
                    # 只读预览：徽章按初步建议呈现（picked 恒空，受保护照常）
                    if not protected:
                        suggest_clean = k in s["clean"]
                        badge = (f"<span class='badge corner {'b-err' if suggest_clean else 'b-ok'}'>"
                                 f"{'初步建议清理' if suggest_clean else '保留'}</span>")
                    cls = "tile prot" if protected else "tile"
                # 中性呈现：算法指纹距离是原始差异度量（汉明距离均值/64），不是相似百分比或质量评分
                sim = (f"<br>画面指纹距离 {distance}/64" if distance != "" else "")
                button = "" if protected or live_mode else (
                    f"<button type=button class=pickbtn onclick='togglePick(this)' aria-pressed='{'true' if picked else 'false'}'>"
                    f"{'改为保留' if picked else '标记待清理'}</button>")
                meta_line = (
                    f"{item['stat']['size'] / 2**20:.1f} MB · 极速模式（字节完全一致）"
                    if meta.get("skipped") else
                    f"{item['stat']['size'] / 2**20:.1f} MB · {meta.get('duration', 0):.0f} 秒 · "
                    f"{meta.get('width') or '?'}×{meta.get('height') or '?'}{sim}"
                )
                if live_mode:
                    parts.append(
                        f"<div class='{cls}'>{badge}"
                        f"{thumb}"
                        f"<span class=name title='{html.escape(item['rel'])}'>{html.escape(Path(item['rel']).name)}</span>"
                        f"<div class=meta>{meta_line}"
                        f"<span class=path title='{html.escape(item['rel'])}'>{ICONS_S['folder']} {html.escape(root['path'] + '/' + str(Path(item['rel']).parent))}</span></div></div>")
                    continue
                parts.append(
                    f"<div class='{cls}'>{badge}"
                    f"<a class=thumblnk href='{compare_url}' title='并排比较本组全部版本'>{thumb}</a>"
                    f"<a class=name style='text-decoration:none;color:inherit' href='{compare_url}' title='{html.escape(item['rel'])}'>{html.escape(Path(item['rel']).name)}</a>"
                    f"<div class=meta>{meta_line}"
                    f"<span class=path title='{html.escape(item['rel'])}'>{ICONS_S['folder']} {html.escape(root['path'] + '/' + str(Path(item['rel']).parent))}</span></div>"
                    f"{button}"
                    f"<input type=checkbox name=sel value='{html.escape(k)}'{' checked' if picked else ''}"
                    f" {'disabled' if protected else ''} style='display:none'></div>")
            parts.append("</div>")
            if not live_mode and hidden_n > 0:
                ref_ids = {r["id"] for r in cfg["roots"] if r["role"] == "reference"}
                hidden_inputs = []
                for hk in g["members"][self.GROUP_MEMBER_PREVIEW:]:
                    h_prot = hk.split(":", 1)[0] in ref_ids
                    h_pick = hk in clean and not skip and not h_prot
                    hidden_inputs.append(
                        f"<input type=checkbox name=sel value='{html.escape(hk)}'"
                        f"{' checked' if h_pick else ''}{' disabled' if h_prot else ''} "
                        "data-hidden-pick=1 style='display:none'>"
                    )
                parts.append("".join(hidden_inputs))
            if hidden_n > 0:
                parts.append(f"<div class=hint style='margin-top:10px'>本组共 {len(g['members'])} 个文件，先显示前 {len(keys_shown)} 个。"
                             f"<a href='{self._review_url(scan_id, page, filt, full=gid)}'>显示全部 {len(g['members'])} 个</a></div>")
            parts.append("</div>")
        # --- 分页导航（服务端分页，§四D/P2）---------------------------------------
        if pages > 1:
            nav = ["<div class=card style='padding:12px 18px;display:flex;gap:12px;align-items:center;flex-wrap:wrap'>"]
            if page > 1:
                nav.append(f"<a class='btn ghost sm' href='{self._review_url(scan_id, page - 1, filt, full=full_param)}'>上一页</a>")
            nav.append(f"<span class=hint>第 {page} / {pages} 页 · 当前筛选 {total} 组 · 每页 {self.REVIEW_PAGE_SIZE} 组</span>")
            if page < pages:
                nav.append(f"<a class='btn ghost sm' href='{self._review_url(scan_id, page + 1, filt, full=full_param)}'>下一页</a>")
            nav.append("</div>")
            parts.append("".join(nav))
        if not live_mode:
            parts.append("<div class=sticky>"
                         f"<form method=post id=plan-form action='{self.px}/plan'>"
                         f"<input type=hidden name=scan value='{scan_id}'>"
                         # §3（Review 26.10.12）：提交绑定草稿修订号（服务端不匹配即 409）；
                         # review.js 提交前等串行保存成功后把本值刷新为最新已存修订。
                         f"<input type=hidden name=draft_rev value='{draft['rev']}'>"
                         "<button class='btn big' id=plan-btn>下一步：生成清理计划（先预演，不会删除）</button></form> "
                         "<button type=button class='btn ghost' onclick='applySuggest()'>应用建议</button> "
                         "<button type=button class='btn ghost' onclick='batchMarkAllVisual()' "
                         "title='所有画面相似组各保留第一份（列表顺序），其余全部标记待清理'>批量标记相似组</button> "
                         "<button type=button class='btn ghost' onclick='clearPicks()'>全部取消勾选</button> "
                         f"<span id=draft-st class='badge b-ok'>草稿已保存（修订 {draft['rev']}）</span>"
                         "<span class=hint>选择自动保存为本次扫描的草稿；<b>草稿未保存或保存失败时无法提交</b>。"
                         "已生成的计划不受后续草稿修改影响；改了选择就重新生成计划。</span></div>")
        if live_mode:
            # 只读预览不带草稿保存/提交脚本（无勾选交互，刷新即可看最新）
            self.page("".join(parts), active="review")
            return
        # 草稿自动保存脚本在 static/review.js（§3 串行保存/编辑序号，X1 先例同
        # app.js）；页面只注入 JSON 配置（扫描号/草稿修订/CSRF/前缀）。
        # 修订号由脚本随每次保存推进，生成计划前先等串行保存完成再提交（draft_rev）。
        parts.append("<script type=application/json id=vd-review-cfg>"
                     + json.dumps({"scan": scan_id, "rev": draft["rev"], "csrf": _CSRF_TOKEN,
                                   "px": self.px},
                                  ensure_ascii=False).replace("</", "<\\/") + "</script>"
                     f"<script src='{self.px}/static/review.js'></script>")
        self.page("".join(parts), active="review")

    def get_progress(self):
        try:
            self.json_out(self.display_progress(self.cfg()))
        except v.Unsafe:
            self.json_out({"phase": "idle"})

    def get_browse(self, qs):
        root_id = (qs.get("root") or [""])[0]
        rel = (qs.get("rel") or [""])[0]
        try:
            self.json_out(v.browse_dirs(self.cfg(), root_id, rel))
        except v.Unsafe as e:
            self.note_exception(e)
            self.json_out({"error": str(e)}, status=400)
        except OSError as e:
            self.note_exception(e)
            self.json_out({"error": str(e)}, status=404)

    def get_thumb(self, qs):
        # Review 26.10.12 §四E：缩略图只按 (scan, key) 查应用私有库定位，不接受
        # 任意路径；记录必须归属该扫描，且其根仍在当前授权目录内；文件名收口为
        # 纯文件名（拒绝任何路径成分），落点固定在 state_dir/thumbs 下。
        scan_id = (qs.get("scan") or [""])[0]
        ident = (qs.get("f") or [""])[0]
        if not scan_id or not ident:
            self.page("<p>参数不完整</p>", status=404)
            return
        cfg = self.cfg()
        with v.state(cfg, exclusive=False) as db:
            row = db.execute("SELECT record FROM files WHERE scan=? AND key=?", (scan_id, ident)).fetchone()
        rec = json.loads(row[0]) if row else None
        if not rec or rec.get("root") not in {r["id"] for r in cfg["roots"]}:
            self.page("<p>无缩略图</p>", status=404)
            return
        name = rec.get("thumb") or ""
        if Path(name).name != name:
            self.page("<p>无缩略图</p>", status=404)
            return
        try:
            data = (Path(cfg["state_dir"]) / "thumbs" / name).read_bytes()
        except OSError:
            data = b""
        if not data:
            self.page("<p>无缩略图</p>", status=404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "private, max-age=86400")
        self.end_headers()
        if not getattr(self, "_head", False):
            self._safe_write(data)

    def _locate_preview_record(self, scan_id, ident):
        """GET /preview 与 POST /preview/generate 共用的记录定位与读取边界：
        (scan, key) 必须命中本扫描的文件记录、根仍被授权、元数据可定位帧位置、
        扫描后文件未变化（stat 复核，不把别的视频画面冒充扫描时的内容）。
        返回 (cfg, rec, error)；error 非空时 rec 为 None，由调用方按各自
        格式（HTML 页 / JSON）应答。"""
        if not scan_id or not ident:
            return None, None, "参数不完整"
        cfg = self.cfg()
        with v.state(cfg, exclusive=False) as db:
            row = db.execute("SELECT record FROM files WHERE scan=? AND key=?", (scan_id, ident)).fetchone()
        rec = json.loads(row[0]) if row else None
        meta = rec.get("meta") or {} if rec else {}
        if not rec or rec.get("root") not in {r["id"] for r in cfg["roots"]} or meta.get("error") or not meta.get("duration"):
            return cfg, None, "无预览帧"
        try:
            if v.snapshot(v.file_path(cfg, rec).lstat()) != rec.get("stat"):
                return cfg, rec, "文件在扫描后已变化，请重新扫描"
        except (OSError, v.Unsafe):
            return cfg, None, "无预览帧"
        return cfg, rec, ""

    def get_preview(self, qs):
        """比较页五帧图片（Review 26.10.12 §三.3/§四C）：只读已生成的缓存
        （cached_preview_frames，键按文件身份与预览版本去重），无缓存 404——
        生成已移到 POST /preview/generate，页面缺缓存时显式点生成，GET 请求
        线程绝不顺手跑 ffmpeg。"""
        try:
            pos = float((qs.get("p") or [""])[0])
        except ValueError:
            pos = -1.0
        if pos not in v.FRAME_POSITIONS:
            self.page("<p>参数不完整</p>", status=404)
            return
        cfg, rec, err = self._locate_preview_record((qs.get("scan") or [""])[0], (qs.get("f") or [""])[0])
        if err:
            self.page(f"<p>{err}</p>", status=404)
            return
        frame = next((f for f in v.cached_preview_frames(cfg, rec)
                      if f.get("pos") == pos and f.get("img")), None)
        if not frame:
            self.page("<p>预览画面尚未生成</p>", status=404)
            return
        try:
            data = (Path(cfg["state_dir"]) / "previews" / frame["img"]).read_bytes()
        except OSError:
            data = b""
        if not data:
            self.page("<p>此帧画面生成失败</p>", status=404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "private, max-age=86400")
        self.end_headers()
        if not getattr(self, "_head", False):
            self._safe_write(data)

    def post_preview_generate(self, qs):
        """POST /preview/generate：显式生成比较页五帧预览（§四C——生成移出 GET）。
        管理员+CSRF+请求体上限由 _post_guard 统一完成；参数经 _locate_preview_record
        校验后占用 tasks.oplock（与扫描同一把跨进程操作锁，非阻塞）：忙碌即明确
        返回，不在请求线程排队；锁内复查缓存（拿到锁前他人可能已生成，按文件
        身份与预览版本去重）后经 preview_frames 生成——保持 ffmpeg 单路
        -threads 1。JSON 应答供比较页 fetch。不新增任务类型：预览生成不进
        tasks 表，占用期间扫描/清理会收到忙碌提示，反向同理。"""
        cfg, rec, err = self._locate_preview_record((qs.get("scan") or [""])[0], (qs.get("f") or [""])[0])
        if err:
            self.json_out({"error": err}, status=404)
            return
        if any(f.get("img") for f in v.cached_preview_frames(cfg, rec)):
            self.json_out({"ok": True, "cached": True})  # 已有缓存：不占锁不重复生成
            return
        generating = False
        try:
            with tasks.oplock(cfg):
                cached_now = [f for f in v.cached_preview_frames(cfg, rec) if f.get("img")]
                if cached_now:
                    frames = cached_now  # 等锁期间他人已生成：直接复用
                else:
                    generating = True
                    frames = v.preview_frames(cfg, rec, (rec.get("meta") or {}).get("duration"))
                    generating = False
        except OSError:
            if generating:  # 生成自身失败（写缓存出错）≠ 锁忙碌，两者分开
                self.json_out({"error": "预览生成失败（写入缓存出错）"}, status=500)
            else:
                self.json_out({"error": "busy",
                               "detail": "另一项后台任务或预览生成正在占用，请稍后重试"}, status=409)
            return
        except (v.Unsafe, ValueError, subprocess.SubprocessError) as e:
            self.json_out({"error": str(e)}, status=500)
            return
        ok_frames = [f for f in frames if f.get("img")]
        self.json_out({"ok": bool(ok_frames), "generated": len(ok_frames),
                       "errors": [f.get("error") for f in frames if f.get("error")]})

    # --- compare（§三.3 相似组比较界面）--------------------------------------
    COMPARE_MAX_MEMBERS = 12  # 并排上限；超大组回审阅页 ?full= 逐一查看

    def get_compare(self, qs):
        scan_id = self._qp(qs, "scan")
        gid = self._qp(qs, "gid")
        if not scan_id or not gid:
            self.page("<h1>参数不完整</h1><p class=hint>请从审阅页点击画面进入比较。</p>", status=404, active="review")
            return
        cfg = self.cfg()
        # 真机验收 26.10.14 反馈2：默认并排上限防超大组一屏塞爆，但隐藏成员
        # 会让整组确认停用、提交前校验又要求确认——死锁。?full=1 展开全部
        # 成员并排核对（帧图懒加载），展开后确认恢复可用。
        expand_full = self._qp(qs, "full") == "1"
        with v.state(cfg, exclusive=False) as db:
            groups = v.load_groups(db, scan_id)
            group = next((g for g in groups if g["gid"] == gid), None)
            draft = v.load_draft(db, cfg, scan_id)
            truncated = len(group["members"]) > self.COMPARE_MAX_MEMBERS if group else False
            keys = (group["members"] if expand_full
                    else group["members"][:self.COMPARE_MAX_MEMBERS]) if group else []
            captured = v.load_files(db, cfg, scan_id, set(keys)) if keys else {}
        if group is None:
            self.page("<h1>分组不存在</h1><p class=hint>该组不在本次扫描结果中；请回审阅页重新进入。</p>", status=404, active="review")
            return
        members = [captured[k] for k in keys]
        cmp_data = v.compare_rows(cfg, members)
        ent = draft["groups"].get(gid) or {}
        clean = sorted(ent.get("clean") or [])
        notes = cmp_data["notes"]
        kind_badge = ("<span class='badge b-ok'>内容完全一致</span>" if group["kind"] == "exact"
                      else "<span class='badge b-warn'>画面相似 · 请确认是同一内容</span>")
        parts = [f"<h1>并排比较</h1><p class=lead>{kind_badge} 本组 {len(group['members'])} 个文件——"
                 "这里逐项查看差异，<b>不做勾选</b>；标记待清理请回审阅页。</p>"]
        # §6 拆分「存在差异」与「需额外确认」：前者 = 任一展示行有差异（或成员
        # 元数据读取失败——无法核实就不宣称一致），决定能否显示「参数一致」；
        # 后者 = 音轨/字幕/时长维度差异（notes 非空），决定是否要求确认。两者
        # 独立使用：仅分辨率/编码等展示差异不强制确认；全列读取失败绝不判一致。
        has_display_diff = any(row["diff"] for row in cmp_data["rows"])
        meta_failed = [Path(m["rel"]).name for m in members if (m.get("meta") or {}).get("error")]
        # 大组确认限制：待清理选择里有比较页可见成员之外的键（可见上限
        # COMPARE_MAX_MEMBERS）时整组确认停用——本页核对不到的差异不能被确认。
        hidden_selected = sorted(set(clean) - set(keys))
        if meta_failed:
            parts.append("<div class=card><h3>本组无法完整比较</h3>"
                         f"<p class=hint>{'、'.join(html.escape(n) for n in meta_failed)} 的元数据读取失败"
                         "（下方标注「读取失败」的行），无法确认参数是否一致——本页不据此判定一致或存在差异；"
                         "请回审阅页核对文件是否可读，必要时重新扫描。</p></div>")
        elif has_display_diff:
            diff_labels = "、".join(row["label"] for row in cmp_data["rows"] if row["diff"])
            parts.append(f"<div class=card><h3>本组存在差异：{diff_labels}</h3>"
                         "<p class=hint>下方高亮行是各版本不一致的地方，请逐帧、逐项核对后再决定清理；"
                         "差异只是事实呈现，不代表哪个版本更好。</p></div>")
        else:
            parts.append("<div class=card><h3>本组各版本参数一致</h3>"
                         "<p class=hint>分辨率、时长、编码、帧率、大小、音轨、字幕均相同。</p></div>")
        # 音轨/字幕/时长差异卡（产品决策 2026-10-14：不再强制确认——纯提示，
        # 不阻断清理计划与后续动作；截断大组仍给「展开全部」核对入口）
        if notes:
            detail = " 本组当前没有待清理项。" if not clean else f" 当前待清理 {len(clean)} 项。"
            if hidden_selected:
                detail += (f" 另有 {len(hidden_selected)} 个待清理成员不在本页展示"
                           f"（比较视图最多并排 {self.COMPARE_MAX_MEMBERS} 个）——可"
                           f"<a href='{self.px}/compare?scan={scan_id}&gid={html.escape(gid)}&full=1'>"
                           f"展开全部 {len(group['members'])} 个成员并排核对</a>（帧图懒加载）。")
            parts.append(f"<div class='card' data-gid='{html.escape(gid)}'>"
                         f"<h3>本组存在{'、'.join(notes)}差异</h3>"
                         "<p class=hint>各版本在这些维度上不同（语言/字幕/剪辑版本可能不一样），"
                         "清理前建议逐帧、逐项核对——差异不阻止提交清理清单。"
                         f"{detail}</p></div>")
        # 五帧同步切换（§三.3：10%~90% 五个相对位置 + 各自实际时间）。
        # §四C 生成移出 GET：预览画面不随页面自动生成——缓存缺失的成员给出
        # 显式「生成预览画面」按钮（POST /preview/generate，一次生成五帧）。
        previewable = [item for item in members
                       if not (item.get("meta") or {}).get("error") and (item.get("meta") or {}).get("duration")]
        frames_ready = {v.key(item): bool([f for f in v.cached_preview_frames(cfg, item) if f.get("img")])
                        for item in previewable}
        missing = [item for item in previewable if not frames_ready[v.key(item)]]
        gen_buttons = "".join(
            f" <button type=button class='btn ghost sm gen-preview-btn' onclick='vdGenPreview(this)' data-f='{html.escape(v.key(m))}'>"
            f"生成 {html.escape(Path(m['rel']).name)} 的预览画面</button>" for m in missing)
        if len(missing) > 1:
            gen_buttons = (" <button type=button class='btn sm' id=gen-all-btn onclick='vdGenAllPreviews(this)'>"
                           "一键生成本组全部预览画面</button>") + gen_buttons
        parts.append("<div class=card><h3>画面帧对比</h3>"
                     "<p class=hint>同一相对时间位置并排取样；每个视频时长不同，标注的是各自的"
                     "<b>实际时间</b>。</p>"
                     + (f"<p class=hint>{ICONS_S['clock']} 以下成员的预览画面尚未生成（逐帧抽取需要一点时间，"
                        f"生成期间请勿同时开始扫描）：{gen_buttons}</p>" if missing else "")
                     + "<div class=frametabs>")
        tabs = [f"<button type=button class='ftab{' on' if pos == 0.5 else ''}' data-pos='{pos}'"
                f" onclick='vdFrameTab(this)'>{int(pos * 100)}%</button>" for pos in v.FRAME_POSITIONS]
        parts.append("".join(tabs) + "</div>")
        for pos in v.FRAME_POSITIONS:
            cells = []
            for item in members:
                k = v.key(item)
                meta = item.get("meta") or {}
                who = html.escape(Path(item["rel"]).name)
                if meta.get("error") or not meta.get("duration"):
                    cells.append(f"<div class=framecell><div class=who title='{html.escape(item['rel'])}'>{who}</div>"
                                 "<div class=framefail>元数据读取失败，无法定位帧位置</div></div>")
                    continue
                t = v.fmt_dur(meta["duration"] * pos)
                if not frames_ready[k]:
                    # 时间由元数据即可确定，占位格同样标注实际时间；画面待显式生成
                    cells.append(f"<div class=framecell><div class=who title='{html.escape(item['rel'])}'>{who}</div>"
                                 "<div class=framefail>预览画面尚未生成（见上方生成按钮）</div>"
                                 f"<div class=t>{int(pos * 100)}% 位置 · 实际时间 {t}</div></div>")
                    continue
                cells.append(f"<div class=framecell><div class=who title='{html.escape(item['rel'])}'>{who}</div>"
                             f"<img src='{self.px}/preview?scan={scan_id}&f={html.escape(k)}&p={pos}' loading=lazy "
                             f"onerror='vdThumbFail(this)' alt='{who} 在 {t} 的画面' width=640 height=360>"
                             f"<div class=t>{int(pos * 100)}% 位置 · 实际时间 {t}</div></div>")
            cls = "framerow on" if pos == 0.5 else "framerow"
            parts.append(f"<div class='{cls}' data-row='{pos}'>" + "".join(cells) + "</div>")
        parts.append("</div>")
        # 并排参数表：差异行高亮（rd）
        parts.append("<div class=card><h3>参数对比</h3><div class=cmp-wrap><table class=cmp><tr><th></th>")
        roots = {r["id"]: r for r in cfg["roots"]}
        for item in members:
            root = roots.get(item["root"]) or {"path": "已移除的目录 " + item["root"]}
            folder = str(Path(root["path"]) / Path(item["rel"]).parent)
            parts.append(f"<th>{html.escape(Path(item['rel']).name)}<span class=dir title='{html.escape(folder)}'>"
                         f"{ICONS_S['folder']} {html.escape(folder)}</span></th>")
        parts.append("</tr>")
        for row in cmp_data["rows"]:
            trcls = " class=rd" if row["diff"] else ""
            parts.append(f"<tr{trcls}><th>{row['label']}{' <span class=rd-flag>差异</span>' if row['diff'] else ''}</th>")
            for cell in row["cells"]:
                parts.append(f"<td class='{'rdcell' if row['diff'] else ''}'>{html.escape(cell)}</td>")
            parts.append("</tr>")
        parts.append("</table></div>"
                     "<p class=hint>高亮行表示各版本在该项上不一致。本页不提供质量评分或相似百分比——"
                     "分辨率、码率、算法指纹距离都不能代表哪个版本更好。</p></div>")
        if truncated and not expand_full:
            parts.append(f"<p class=hint>本组共 {len(group['members'])} 个文件，比较视图最多并排 "
                         f"{self.COMPARE_MAX_MEMBERS} 个；"
                         f"<a href='{self.px}/compare?scan={scan_id}&gid={html.escape(gid)}&full=1'>展开全部成员</a>"
                         "（帧图懒加载）。</p>")
        parts.append(f"<p><a class='btn big' href='{self.px}/review?scan={scan_id}'>返回审阅（勾选与已确认的差异都保留）</a> "
                     f"<a class='btn ghost' href='{self.px}/'>返回概览</a></p>")
        # 比较页脚本：帧 tab 切换 + 差异确认写回草稿（与审阅页同一修订协议）
        parts.append("<script>\n"
                     f"var VD_SCAN='{scan_id}',VD_REV={draft['rev']},VD_CSRF='{_CSRF_TOKEN}';\n"
                     "function vdFrameTab(btn){\n"
                     "  document.querySelectorAll('.frametabs .ftab').forEach(b=>b.classList.toggle('on',b===btn));\n"
                     "  document.querySelectorAll('.framerow').forEach(r=>r.classList.toggle('on',r.dataset.row===btn.dataset.pos));\n"
                     "  try{sessionStorage.setItem('vdFramePos',btn.dataset.pos);}catch(e){}\n"
                     "}\n"
                     "(function(){try{var sp=sessionStorage.getItem('vdFramePos');if(sp){var b=document.querySelector('.frametabs .ftab[data-pos=\"'+sp+'\"]');if(b)vdFrameTab(b);}}catch(e){}})();\n"
                     "function vdPostPreview(f){\n"
                     "  var body=new URLSearchParams({csrf:VD_CSRF,scan:VD_SCAN,f:f});\n"
                     "  return fetch('" + self.px + "/preview/generate',{method:'POST',"
                     "headers:{'Content-Type':'application/x-www-form-urlencoded;charset=UTF-8'},body:body.toString()})\n"
                     "    .then(r=>r.json().then(j=>({ok:r.ok,j:j})).catch(()=>({ok:false,j:{error:'响应不是有效的 JSON'}})));\n"
                     "}\n"
                     "function vdGenPreview(btn){  // §四C：预览生成移出 GET——缺缓存时显式点生成\n"
                     "  var orig=btn.textContent,f=btn.dataset.f;\n"
                     "  btn.disabled=true;btn.textContent='正在生成…';\n"
                     "  vdPostPreview(f).then(res=>{\n"
                     "      if(res.ok){location.reload();return;}\n"
                     "      btn.disabled=false;btn.textContent=orig;\n"
                     "      alert(res.j&&res.j.error==='busy'?'另一项后台任务或预览生成正在占用，请稍后再试'\n"
                     "        :'生成失败：'+(res.j&&res.j.error||'请刷新页面后重试'));\n"
                     "    })\n"
                     "    .catch(()=>{btn.disabled=false;btn.textContent=orig;alert('网络错误，未能生成预览');});\n"
                     "}\n"
                     "async function vdGenAllPreviews(btn){\n"
                     "  var btns=Array.from(document.querySelectorAll('.gen-preview-btn'));\n"
                     "  if(!btns.length)return;\n"
                     "  var orig=btn.textContent;\n"
                     "  btn.disabled=true;btns.forEach(b=>b.disabled=true);\n"
                     "  try{\n"
                     "    for(var i=0;i<btns.length;i++){\n"
                     "      btn.textContent='正在生成 ('+(i+1)+'/'+btns.length+')…';\n"
                     "      var res=await vdPostPreview(btns[i].dataset.f);\n"
                     "      if(!res.ok){\n"
                     "        alert(res.j&&res.j.error==='busy'?'另一项后台任务或预览生成正在占用，请稍后再试'\n"
                     "          :'生成失败：'+(res.j&&res.j.error||'请刷新页面后重试'));\n"
                     "        btn.disabled=false;btn.textContent=orig;btns.forEach(b=>b.disabled=false);\n"
                     "        return;\n"
                     "      }\n"
                     "    }\n"
                     "    location.reload();\n"
                     "  }catch(e){\n"
                     "    btn.disabled=false;btn.textContent=orig;btns.forEach(b=>b.disabled=false);\n"
                     "    alert('网络错误，未能生成预览');\n"
                     "  }\n"
                     "}\n"
                     "</script>")
        self.page("".join(parts), active="review")

    _FONTS = {"latin": "outfit-latin-wght.woff2", "latin-ext": "outfit-latin-ext-wght.woff2"}

    def get_font(self, qs):
        """自托管 Outfit 字体（SIL OFL，随包分发）。缺文件时 404，页面回退系统字体。"""
        name = self._FONTS.get((qs.get("f") or [""])[0])
        if not name:
            self.page("<p>无此字体</p>", status=404)
            return
        here = Path(__file__).resolve().parent
        for cand in (here / "fonts" / name, here / "fpk" / "app" / "fonts" / name):
            if cand.is_file():
                data = cand.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "font/woff2")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "public, max-age=604800, immutable")
                self.end_headers()
                if not getattr(self, "_head", False):
                    self._safe_write(data)
                return
        self.page("<p>字体文件缺失</p>", status=404)

    def get_static(self, name):
        """随包静态资源（§四E）：CSS/JS 抽出为本地文件经 /static/ 提供。文件名
        白名单精确匹配（无路径拼接，天然拒绝 ../ 与任意路径）；开发布局与安装
        布局同为 webui.py 同级 static/。缺文件 404，页面功能降级不崩。"""
        ctype = _STATIC_TYPES.get(name)
        if not ctype:
            self.page("<p>无此静态资源</p>", status=404)
            return
        path = Path(__file__).resolve().parent / "static" / name
        try:
            data = path.read_bytes() if path.is_file() else b""
        except OSError:
            data = b""
        if not data:
            self.page("<p>静态资源缺失</p>", status=404)
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        # 页面同策略：无版本化文件名，升级后不得残留旧脚本/样式
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if not getattr(self, "_head", False):
            self._safe_write(data)

    # --- plan / apply ---------------------------------------------------------
    def post_draft(self, qs):
        """审阅草稿保存（Review 26.10.12 §四D）：JSON 应答供页面 fetch。修订冲突
        409 并携带当前修订号——页面提示刷新重新加载，不静默覆盖；保存失败时页面
        选择原样保留、提交按钮保持禁用，直到成功保存。"""
        cfg = self.cfg()
        scan_id = (qs.get("scan") or [""])[0]
        try:
            expect_rev = int((qs.get("rev") or [""])[0])
        except ValueError:
            self.json_out({"error": "rev 参数无效"}, status=400)
            return
        try:
            entries = json.loads((qs.get("draft") or [""])[0])
        except ValueError:
            self.json_out({"error": "draft 不是有效的 JSON"}, status=400)
            return
        try:
            with v.state(cfg, exclusive=False) as db:
                new_rev = v.save_draft(db, cfg, scan_id, entries, expect_rev)
        except v.DraftConflict as e:
            self.json_out({"error": str(e), "conflict": True, "rev": e.current_rev}, status=409)
            return
        except v.Unsafe as e:
            self.json_out({"error": str(e)}, status=400)
            return
        self.json_out({"rev": new_rev})

    def post_plan(self, qs):
        scan_id = (qs.get("scan") or [""])[0]
        if not scan_id:
            self.page(self.error_body("缺少参数", "请求缺少 scan 参数；请从审阅页重新操作。"), status=400, active="home")
            return
        cfg = self.cfg()
        # §3（Review 26.10.12）：提交绑定草稿修订号。draft_rev 与本次读到的草稿
        # 修订不符（另一标签页已保存更新 / 本页修改尚未保存成功 / 缺参的陈旧页面）
        # 一律 409——要求刷新确认最新草稿后再生成，绝不用旧页面认知出计划。
        try:
            draft_rev = int((qs.get("draft_rev") or [""])[0])
        except ValueError:
            draft_rev = None
        # §四B：参数验证完成后原子占用任务；重复提交/其他任务运行中 → 明确忙碌。
        # 忙碌判断先于草稿读取（与既有 503 契约一致）；草稿问题在占用后如实记为
        # 失败任务行，不进后台线程。
        try:
            task = tasks.claim(cfg, "plan", scan_id=scan_id)
        except tasks.Busy as busy:
            self.busy_page(busy)
            return
        # §5A 占用边界：claim 之后、worker 线程接管之前的全部同步校验与线程启动
        # 都包在同一 try 内——任何异常（含 sqlite3.Error、Thread.start 失败）先
        # 终结任务行再呈现错误页并记日志，绝不裸 return 留下悬挂的 running 行；
        # 303 只在线程成功启动之后发出。
        try:
            # §四D：计划输入只来自服务端草稿（表单勾选不再直达计划——保存失败或
            # 未保存的页面选择绝无机会进入计划）；草稿不可读或无待清理选择时拒绝。
            try:
                with v.state(cfg, exclusive=False) as db:
                    draft = v.load_draft(db, cfg, scan_id)
            except v.Unsafe as e:
                tasks.finish(cfg, tasks.FAILED, error=str(e)[:500], task_id=task["id"])
                self.page(self.error_body("无法读取审阅草稿", str(e) + "；请回到审阅页重新操作。"), status=400, active="home")
                return
            if draft_rev != draft["rev"]:
                tasks.finish(cfg, tasks.FAILED,
                             error=f"草稿修订不一致（提交 {draft_rev}，当前 {draft['rev']}）"[:500],
                             task_id=task["id"])
                self.page(self.error_body(
                    "草稿修订不一致",
                    "提交携带的草稿修订号与当前保存的草稿不一致——可能另一标签页已保存更新，"
                    "或本页的修改还没有保存成功。请回到审阅页刷新、确认最新选择后再生成计划；"
                    "本次没有生成任何计划。"), status=409, active="review")
                return
            selections = sorted({k for ent in draft["groups"].values()
                                 if not ent.get("skip") for k in (ent.get("clean") or [])})
            if not selections:
                tasks.finish(cfg, tasks.FAILED, error="草稿中没有待清理选择", task_id=task["id"])
                self.page(self.error_body("草稿中没有勾选任何文件",
                                          "请先在审阅页标记要清理的文件，等状态条显示「草稿已保存」后再生成计划。"),
                          status=400, active="home")
                return
            # §三.3 提交前校验（同步、用扫描记录快速核对；v.plan 逐文件复核仍是权威）：
            # 1) 每个待清理文件必须有仍被保留的直接匹配对象（pair_match 与扫描同口径，
            #    连通组 A≈B≈C 不代表 A≈C）；2) 跳过的组必须已说明原因。
            # 组内音轨/字幕/时长差异的强制确认已按产品决策移除（真机验收
            # 2026-10-14 反馈2：差异保留提示但不阻断清理计划与后续动作；
            # 安全不变量不受影响——受保护副本、每组保留一份、预演默认与
            # 执行终检均在）。
            problems = [gid for gid, ent in draft["groups"].items()
                        if ent.get("skip") and not (ent.get("skip_reason") or "").strip()]
            problems = ["跳过的组需要先说明原因（审阅页「跳过本组」时可填写）: " + "、".join(problems[:5])] if problems else []
            try:
                with v.state(cfg, exclusive=False) as db:
                    groups = v.load_groups(db, scan_id)
                    scan_opts = v.load_scan_options(db, scan_id)
                    max_dist, tol = v.match_params(scan_opts)
                    touched = [g for g in groups if (draft["groups"].get(g["gid"]) or {}).get("clean")]
                    wanted = {k for g in touched for k in g["members"]}
                    captured = v.load_files(db, cfg, scan_id, wanted) if wanted else {}
                for g in touched:
                    ent = draft["groups"][g["gid"]]
                    clean = set(ent.get("clean") or [])
                    members = [captured[k] for k in g["members"]]
                    keepers = [m for m in members if v.key(m) not in clean]
                    for k in sorted(clean):
                        if not any(v.pair_match(captured[k], kept, max_distance=max_dist, tolerance=tol) for kept in keepers):
                            problems.append(f"{g['gid']} 的 {k}: 没有仍被保留的直接匹配对象"
                                            "（画面相似组按链式归组，不保证两两相似），请把它改为保留或另选保留对象")
            except (v.Unsafe, OSError, ValueError, KeyError) as e:
                # 任务已占用：校验途中失败必须终结任务行，不能留下悬挂的 running
                tasks.finish(cfg, tasks.FAILED, error=str(e)[:500], task_id=task["id"])
                self.page(self.error_body("提交前校验无法完成", str(e)), status=400, active="review")
                return
            if problems:
                detail = "<br>".join(html.escape(p) for p in problems[:8])
                if len(problems) > 8:
                    detail += f"<br>…等共 {len(problems)} 项"
                tasks.finish(cfg, tasks.FAILED, error="；".join(problems)[:500], task_id=task["id"])
                self.page(self.error_body("清理清单未通过提交前校验", detail), status=400, active="review")
                return
            # §3：selections 取自本次请求读取并通过 draft_rev 门禁的草稿快照；
            # plan_worker → v.plan 只消费这份显式入参，绝不重读「最新草稿」——
            # 提交之后别的标签页再保存草稿，不影响本计划内容。
            threading.Thread(target=plan_worker, args=(cfg, scan_id, selections), daemon=True).start()
        except Exception as e:
            # 占用后的意外异常（sqlite3.Error / Thread.start 失败等）：先收尾再呈现
            # 错误页；收尾失败时两个异常都进日志，任务行交给启动 reconcile 兜底。
            self._fail_claimed_task(cfg, task["id"], e)
            self.note_exception(e)
            self.page(self.error_body("无法启动计划生成", str(e)), status=500, active="review")
            return
        # §四B（Review 26.10.12 P1）：原先此处返回 200 页面并在 3 秒后
        # location.reload()——刷新会重提 POST、状态跳转不稳定；统一 303 到
        # 绑定任务的计划状态页，进度轮询由该 GET 页承担。
        self.redirect("/plan-status?task=" + task["id"])

    def persisted_plan(self, cfg):
        """应用重启后从 progress.json 恢复已生成的计划。"""
        try:
            progress = v.read_progress(cfg) or {}
            if progress.get("phase") == "plan_ready" and progress.get("plan_id"):
                return progress
        except (OSError, ValueError):
            pass
        return None

    def _plan_listing_html(self, cfg, plan_id):
        """确认页的保留/清理清单（Review 26.10.12 P1/§三.4）：从已签名的计划
        文档直接读回每组 delete/keep，逐组列出文件、所在文件夹、直接匹配依据
        与差异注意点（音轨/字幕/时长）。文档不可读时如实说明，不伪造清单。"""
        try:
            doc = json.loads((Path(cfg["state_dir"]) / f"{plan_id}.plan.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return ("<div class=card><h3>计划文档不可读</h3>"
                    "<p class=hint>签名的计划文件无法读取，分组清单展示不了；上方的数量与大小来自任务记录。"
                    "如需完整核对，请回审阅页重新生成计划。</p></div>")
        roots = {r["id"]: r for r in cfg["roots"]}

        def where(m):
            root = roots.get(m.get("root")) or {"path": "已移除的目录 " + str(m.get("root"))}
            return html.escape(str(Path(root["path"]) / Path(m.get("rel", "")).parent))

        def rel_sub(rel):
            name = Path(rel).name
            return f"<span class=dir title='{html.escape(rel)}'>{html.escape(rel)}</span>" if rel and rel != name else ""

        out = []
        for i, g in enumerate(doc.get("groups", []), 1):
            dels, keeps = g.get("delete", []), g.get("keep", [])
            metas = [m.get("metadata") or {} for m in dels + keeps]
            notes = v.media_diff_notes(metas)
            kind_badge = ("<span class='badge b-ok'>内容完全一致</span>" if g.get("kind") == "exact"
                          else "<span class='badge b-warn'>画面相似</span>")
            note_html = (f"<div class=diffnote>{ICONS_S['bulb']} 注意：本组各版本存在 "
                         f"<b>{ '、'.join(notes) }</b>差异，清理前请再核对一遍。"
                         f"<a href='{self.px}/compare?scan={doc.get('scan_id', '')}&gid={html.escape(g.get('group', ''))}'>并排比较</a></div>"
                         if notes else "")
            rows = []
            for m in dels:
                match = m.get("match") or {}
                if match.get("basis") == "sha256":
                    basis = "与保留副本字节一致"
                elif match.get("basis") == "phash":
                    basis = f"画面指纹直接匹配（距离 {match.get('distance')}）"
                else:
                    basis = "—"
                keep_name = Path((match.get("keep") or ":").split(":", 1)[1]).name if match.get("keep") else "—"
                rel = m.get("rel", "")
                rows.append(f"<tr><td><span class='badge b-err'>清理</span></td>"
                            f"<td><b>{html.escape(Path(rel).name)}</b>{rel_sub(rel)}</td>"
                            f"<td>{where(m)}</td><td>{m.get('stat', {}).get('size', 0) / 2**20:.1f} MB</td>"
                            f"<td>{basis}（保留：{html.escape(keep_name)}）</td></tr>")
            for m in keeps:
                rel = m.get("rel", "")
                rows.append(f"<tr><td><span class='badge b-ok'>保留</span></td>"
                            f"<td>{html.escape(Path(rel).name)}{rel_sub(rel)}</td>"
                            f"<td>{where(m)}</td><td>{m.get('stat', {}).get('size', 0) / 2**20:.1f} MB</td><td>—</td></tr>")
            out.append(f"<div class=card><h3>第 {i} 组 · {kind_badge} 清理 {len(dels)} 个 / 保留 {len(keeps)} 个</h3>"
                       + note_html +
                       "<div class=cmp-wrap><table><tr><th>处理</th><th>文件</th><th>所在文件夹</th><th>大小</th><th>匹配依据</th></tr>"
                       + "".join(rows) + "</table></div></div>")
        return "".join(out) or "<div class=card><p class=hint>计划里没有分组数据。</p></div>"

    def get_plan_review(self, qs=None):
        qs = qs or {}
        mode, task = self._bound_task(qs, "plan")
        if mode == "missing":
            self._task_not_found()
            return
        cfg = self.cfg_or_none()
        if task and task["status"] in tasks.ACTIVE:
            self.page("<h1>清理计划正在生成中</h1><p>完成后本页会自动可用；"
                      f"<a class=btn href='{self.px}/plan-status?task={task['id']}'>查看进度</a></p>", status=503, active="home")
            return
        if task and task["status"] == tasks.INTERRUPTED:
            self.page("<h1>上次计划生成被中断</h1><p>计划已停止或中断，需要回到审阅页重新勾选并生成"
                      "（扫描结果和指纹缓存不受影响）。</p>"
                      f"<p><a class='btn big' href='{self.px}/review'>返回审阅重新生成</a> "
                      f"<a class='btn ghost' href='{self.px}/'>返回概览</a></p>", status=503, active="review")
            return
        if task and task["status"] == tasks.FAILED:
            self.page(self.error_body("生成清理计划失败", task.get("error") or "未知错误") +
                      f"<p><a class='btn ghost' href='{self.px}/review?scan={task.get('scan_id') or ''}'>返回审阅</a></p>", active="home")
            return
        result = self.task_result(task) if task and task["status"] == tasks.SUCCESS else None
        if task and task["status"] == tasks.SUCCESS and not result:
            # §4：任务行说成功但结果不可读（损坏/缺漏）——如实呈现，不回退读旧
            # plan_ready，也不渲染可能误导的成功页。
            self.page("<h1>该任务的结果记录不可读</h1>"
                      "<p class=hint>计划任务已成功结束，但结果记录无法读取；为避免展示错误内容，"
                      "请回审阅页重新生成计划。</p>"
                      f"<p><a class='btn big' href='{self.px}/review'>返回审阅重新生成</a> "
                      f"<a class='btn ghost' href='{self.px}/'>返回概览</a></p>", status=404, active="review")
            return
        persisted = self.persisted_plan(cfg) if cfg and not result else None
        if not result and not persisted:
            phase = ((v.read_progress(cfg) or {}) if cfg else {}).get("phase")
            if phase == "planning":  # CLI 崩溃等无任务记录的残留：如实按中断呈现
                self.page("<h1>上次计划生成被中断</h1><p>计划生成没有完成，需要回到审阅页重新勾选并生成"
                          "（扫描结果和指纹缓存不受影响）。</p>"
                          f"<p><a class='btn big' href='{self.px}/review'>返回审阅重新生成</a> "
                          f"<a class='btn ghost' href='{self.px}/'>返回概览</a></p>", status=503, active="review")
            else:
                self.page("<h1>当前没有待确认的清理计划</h1><p class=hint>到「审阅」页勾选要删除的文件，点「生成清理计划」。</p>"
                          f"<p><a class='btn big' href='{self.px}/review'>去审阅</a> "
                          f"<a class='btn ghost' href='{self.px}/'>返回概览</a></p>", active="review")
            return
        # 任务行是跨重启的事实来源（§四B）；预演状态仅本进程展示，重启后不重放。
        # §5A 计划生成与预演分离：任务 SUCCESS 只代表计划生成成功，预演成败单独
        # 表达——未完成/不在本进程绝不显示为「已核验」。
        if result:
            plan_id = result.get("plan_id", "")
            delete_files = result.get("delete_files", 0)
            logical_bytes = result.get("logical_bytes", 0)
            skipped = result.get("skipped") or {}
            preview = _PLAN_PREVIEW.get(plan_id)  # None=不在本进程（重启后首看）
            scan_id = task.get("scan_id") or ""
        else:
            plan_id = persisted["plan_id"]
            delete_files = persisted.get("delete_files", 0)
            logical_bytes = persisted.get("logical_bytes", 0)
            skipped = persisted.get("skipped") or {}
            preview = None  # 旧版 progress 恢复：预演明细不在本进程，不重放
            scan_id = ""
        done = tasks.completed_apply(cfg, plan_id)
        if done:
            self.page("<h1>此计划已执行完成</h1>"
                      f"<p><a class=btn href='{self.px}/apply-result?task={done['id']}'>查看清理结果</a> "
                      f"<a class='btn ghost' href='{self.px}/'>返回概览重新扫描</a></p>", active="home")
            return
        mb = logical_bytes / 2**20
        # 真机验收 26.10.14：用户自行删改媒体库后未纳入计划的文件/组如实列出
        # （生成计划按单文件降级，不再整轮报错）
        skip_lines = [f"文件 {html.escape(str(s.get('file')))}：{html.escape(str(s.get('reason')))}"
                      for s in (skipped.get("files") or [])] + \
                     [f"整组 {html.escape(str(s.get('group')))}：{html.escape(str(s.get('reason')))}"
                      for s in (skipped.get("groups") or [])]
        skipped_html = ""
        if skip_lines:
            skipped_html = (f"<div class=card><h3>{ICONS_S['bulb']} 有 {len(skip_lines)} 项因文件已不存在或已变化未纳入计划</h3>"
                            "<ul class=plain>" + "".join(f"<li>{line}</li>" for line in skip_lines[:8]) +
                            ("</ul><p class=hint>这些文件无需清理或无法再核对，重新扫描后可重新评估。</p>" if len(skip_lines) <= 8
                             else f"</ul><p class=hint>…等共 {len(skip_lines)} 项；重新扫描后可重新评估。</p>") + "</div>")
        # §三.4/P1 确认页清单：保留/清理文件与所在文件夹、差异注意点直接展示，
        # 不再只给数量与技术预演；用户在最重要的确认环节能看到具体决定。
        listing = self._plan_listing_html(cfg, plan_id) if cfg else ""
        if preview is None:
            preview_html = ("<p class=hint>预演明细只保存在生成计划的进程里（应用重启后不再保留）；"
                            "执行删除前仍会逐文件完整校验。</p>")
            verified_note = "清单已生成；预演核对明细不在本进程"
        elif preview.get("ok"):
            preview_html = f"<pre>{html.escape(json.dumps(preview.get('detail'), ensure_ascii=False, indent=2))}</pre>"
            verified_note = "清单已生成并完成预演核对"
        else:
            preview_html = (f"<p><b>预演未完成</b>：{html.escape(str(preview.get('error') or ''))}</p>"
                            "<p class=hint>计划清单本身已生成；执行删除前仍会逐文件完整校验。</p>")
            verified_note = "清单已生成；预演核对未完成"
        # 执行入口（2026-10-23 产品决策放行）：永久删除、不可恢复——按钮文案
        # 与确认弹窗如实说明；预演/终检/每步 journal 照旧。
        action_html = ("<p><form method=post action='" + self.px + "/apply' data-confirm='再次确认：永久删除这些文件，不可恢复？'>"
                       f"<input type=hidden name=plan value='{plan_id}'>"
                       f"<input type=hidden name=confirm value='{plan_id}'>"
                       "<button class='btn danger big'>确认执行删除</button></form> "
                       f"<span class=hint>{verified_note}；执行时逐文件完整校验。</span></p>")
        self.page(f"<h1>清理计划已生成（尚未删除）</h1>"
                  f"<div class=card><h3>本次计划涉及 <b class=danger-text>{delete_files}</b> 个文件，"
                  f"合计约 {mb:.0f} MB</h3>"
                  "<p class=hint>删除是<strong>永久性的</strong>、不进系统回收站，无法恢复；"
                  "执行时逐文件校验内容哈希，任何不一致立即中止。</p></div>"
                  + skipped_html +
                  "<h2>保留与清理清单</h2>"
                  + listing +
                  f"<details><summary>查看预演结果（技术信息）</summary>{preview_html}</details>"
                  + action_html +
                  "<p class=hint>已生成的计划文档不再变化；回到审阅修改草稿后需重新生成计划（§四D）。</p>"
                  f"<p><a class='btn big' href='{self.px}/review?scan={scan_id}'>返回审阅修改（全部选择保留）</a> "
                  f"<a class='btn ghost' href='{self.px}/'>返回概览</a></p>", active="home")

    def get_plan_status(self, qs=None):
        qs = qs or {}
        mode, task = self._bound_task(qs, "plan")
        if mode == "missing":
            self._task_not_found()
            return
        result = self.task_result(task) if task and task["status"] == tasks.SUCCESS else None
        view = plan_status_view(task, result)
        # 轮询只探测，重扫提交时由 claim 在锁内再次核实。
        view["recoverable"] = view["running"] and tasks.stale(task) and tasks.lock_free(self.cfg())
        # 给前端轮询的是 JSON；人用浏览器直接打开时显示状态页
        if "application/json" not in self.headers.get("Accept", ""):
            # §四B：轮询与完成后的前进都绑定同一任务 ID，不再回落「最近一条」
            task_q = "?task=" + task["id"] if task else ""
            if view["recoverable"]:
                status_html = ("<div class=card><h3>上次任务长时间没有进展</h3>"
                               "<p>可返回概览重新扫描。提交时会再次核对任务状态，不会自动删除文件。</p></div>")
            elif view["running"]:
                done, total = view["done"], view["total"]
                cur_text = (task or {}).get("current") or ""
                init_pct = min(99, int(done * 100 / total)) if total else 0
                status_html = ("<div class=card id=planbox><h3><span class='status-dot d-run'></span>"
                               "正在生成清理计划</h3>"
                               f"<div class=bar><div id=pl-bar style='width:{init_pct}%'></div></div>"
                               f"<p class=hint>已核对 <span id=pl-done>{done}</span> / <span id=pl-total>{total}</span> 个文件"
                               f"（当前：<span id=pl-cur>{html.escape(cur_text)}</span>）。"
                               "完成后本页自动跳到确认页。</p>"
                               + self.plan_controls(task) + "</div>" +
                               """<script>
vdPoll('""" + self.px + """/plan-status""" + task_q + """',st=>{
  const done=st.done||0,total=st.total||0;
  document.getElementById('pl-done').textContent=done.toLocaleString();
  document.getElementById('pl-total').textContent=total.toLocaleString();
  document.getElementById('pl-bar').style.width=(total?Math.min(99,Math.round(done*100/total)):0)+'%';
  const cur=document.getElementById('pl-cur');if(cur)cur.textContent=st.current||'';
},st=>{
  if(st.recoverable||st.error){location.reload();return true;}
  if(!st.running){
    if(st.plan_id){location.href='""" + self.px + """/plan-review""" + task_q + """';}else{location.reload();}
    return true;
  }
  return false;
});
</script>""")
            elif view["status"] == tasks.INTERRUPTED:
                status_html = ("<div class=card><h3><span class='status-dot d-warn'></span>上次生成被中断</h3>"
                               "<p>计划已停止或中断，扫描结果仍保留。</p></div>"
                               f"<p><a class='btn big' href='{self.px}/review'>返回审阅重新生成</a></p>")
            elif view["status"] == tasks.FAILED:
                status_html = ("<div class=card><h3><span class='status-dot d-err'></span>生成失败</h3>"
                               f"<pre>{html.escape(str(view['error'] or ''))}</pre></div>"
                               f"<p><a class='btn' href='{self.px}/review'>返回审阅重新生成</a></p>")
            elif view["plan_id"] and tasks.completed_apply(self.cfg(), view["plan_id"]):
                status_html = ("<div class=card><h3>此计划已执行完成</h3>"
                               f"<a class=btn href='{self.px}/plan-review{task_q}'>查看执行记录</a></div>")
            elif view["plan_id"]:
                status_html = ("<div class=card><h3><span class='status-dot d-ok'></span>计划已生成，等待确认</h3>"
                               "<p>核对已完成。请查看计划内容，确认后再执行。</p></div>"
                               f"<p><a class='btn big' href='{self.px}/plan-review{task_q}'>查看清理清单</a> "
                               f"<a class='btn ghost' href='{self.px}/review'>返回审阅重新勾选</a></p>")
            elif task:
                # §4：success 但结果不可读——如实呈现「结果不可读」，不回退读旧
                # plan_ready，也不串改其他任务的进度。
                status_html = ("<div class=card><h3><span class='status-dot d-warn'></span>结果不可读</h3>"
                               "<p>任务已结束，但结果记录无法读取（可能损坏或缺漏）；为避免展示错误内容，"
                               "请回审阅页重新生成计划。</p></div>"
                               f"<p><a class='btn' href='{self.px}/review'>返回审阅重新生成</a></p>")
            else:
                # 旧版本兼容（§4 收敛到唯一一处）：任务库里查不到任何 plan 任务行
                # （tasks 模块上线前的老版本留下的 progress.json）才允许读历史
                # 进度；现在的状态一律以任务行为准，failed/interrupted/success
                # 都不回退到这里的 plan_ready。
                cfg = self.cfg_or_none()
                progress = (v.read_progress(cfg) or {}) if cfg else {}
                phase = progress.get("phase")
                if phase == "planning":
                    status_html = ("<div class=card><h3><span class='status-dot d-warn'></span>上次生成被中断</h3>"
                                   "<p>计划生成没有完成，需要回到审阅页重新勾选并生成（扫描结果和指纹缓存不受影响）。</p></div>"
                                   f"<p><a class='btn big' href='{self.px}/review'>返回审阅重新生成</a></p>")
                elif phase == "plan_ready" and progress.get("plan_id"):
                    status_html = ("<div class=card><h3><span class='status-dot d-ok'></span>计划已生成，等待确认</h3>"
                                   "<p>核对已完成。请查看计划内容，确认后再执行。</p></div>"
                                   f"<p><a class='btn big' href='{self.px}/plan-review'>查看清理清单</a> "
                                   f"<a class='btn ghost' href='{self.px}/review'>返回审阅重新勾选</a></p>")
                elif phase == "plan_error":
                    status_html = ("<div class=card><h3><span class='status-dot d-err'></span>生成失败</h3>"
                                   f"<pre>{html.escape(str(progress.get('error') or ''))}</pre></div>"
                                   f"<p><a class='btn' href='{self.px}/review'>返回审阅重新生成</a></p>")
                else:
                    status_html = ("<div class=card><h3><span class='status-dot d-idle'></span>当前没有进行中的任务</h3>"
                                   "<p class=hint>请到「审阅」页勾选要删除的文件，然后点「生成清理计划」。</p></div>"
                                   f"<p><a class='btn big' href='{self.px}/review'>去审阅</a> "
                                   f"<a class='btn ghost' href='{self.px}/'>返回概览</a></p>")
            status_html += f"<p><a class='btn ghost' href='{self.px}/'>返回概览重新扫描</a></p>"
            self.page("<h1>清理计划生成状态</h1>" + status_html, active="home")
            return
        out_json = dict(view)
        out_json["current"] = (task or {}).get("current") or ""
        self.json_out(out_json)

    def get_apply(self, qs):
        # §四B：GET 只读取，不触发核验工作。旧实现在此同步跑 v.apply 预演——
        # 长耗时只读校验会占住请求线程，且与任务互斥口径不一致；预演明细由
        # 计划生成流程在后台算好、确认页展示。
        self.page("<h1>请从计划确认页操作</h1>"
                  "<p class=hint>计划的预演信息与执行入口都在计划确认页；本页不再直接执行核对。</p>"
                  f"<p><a class='btn big' href='{self.px}/plan-review'>打开计划确认页</a> "
                  f"<a class='btn ghost' href='{self.px}/'>返回概览</a></p>", active="home")

    def post_apply(self, qs):
        plan_id = (qs.get("plan") or [""])[0]
        confirm = (qs.get("confirm") or [""])[0]
        if plan_id != confirm or not plan_id:
            self.page(self.error_body("确认信息不匹配", "确认值必须与计划编号完全一致；请从计划确认页操作。"), status=400, active="home")
            return
        cfg = self.cfg()
        v.validate_apply_preconditions(cfg, plan_id, execute=True, confirm=confirm)
        # §四B：确认与计划校验通过后原子占用任务；删除执行与扫描/计划共用互斥入口。
        try:
            task = tasks.claim(cfg, "apply", plan_id=plan_id)
        except tasks.Busy as busy:
            self.busy_page(busy)
            return
        try:
            threading.Thread(target=apply_worker, args=(cfg, plan_id, confirm), daemon=True).start()
        except Exception as e:
            self._fail_claimed_task(cfg, task["id"], e)
            self.note_exception(e)
            self.page(self.error_body("无法启动后台任务", str(e)), status=500, active="home")
            return
        # §四B：POST 成功一律 303 → 绑定任务的删除状态页；进度轮询与完成后的
        # 结果页跳转都由该 GET 页承担，POST 响应体不含任何脚本。
        self.redirect("/apply-status?task=" + task["id"])

    def get_apply_status(self, qs=None):
        qs = qs or {}
        mode, task = self._bound_task(qs, "apply")
        if mode == "missing":
            self._task_not_found()
            return
        progress = v.read_progress(self.cfg_or_none()) or {}
        result = self.task_result(task)
        out = {"running": bool(task and task["status"] in tasks.ACTIVE),
               "plan_id": (task or {}).get("plan_id"),
               "result": result if task and task["status"] in (tasks.SUCCESS, tasks.PARTIAL) else None,
               "error": (task or {}).get("error"),
               "phase": progress.get("phase"), "done": progress.get("done", 0),
               "total": progress.get("total", 0), "freed": progress.get("freed", 0)}
        # 前端轮询取 JSON；浏览器直访显示人话状态页。
        # running 只认任务记录（§四B）：progress.json 残留 applying 不再让页面
        # 无限期显示执行中——那正是重启丢状态的老症状。
        if "application/json" not in self.headers.get("Accept", ""):
            task_q = "?task=" + task["id"] if task else ""
            if out["running"]:
                done, total = out["done"], out["total"]
                init_pct = min(100, int(done * 100 / total)) if total else 0
                body = ("<div class=card><h3><span class='status-dot d-run'></span>"
                        "正在执行删除（<span id=a-done>" + str(done) + "</span> / <span id=a-total>" + str(total) + "</span> 个文件）</h3>"
                        "<div class=bar><div id=a-bar style='width:" + str(init_pct) + "%'></div></div>"
                        "<p class=hint>每个文件删除前会做一次完整校验。完成后本页自动显示结果。</p></div>"
                        """<script>
vdPoll('""" + self.px + """/apply-status""" + task_q + """',st=>{
  const done=st.done||0,total=st.total||0;
  document.getElementById('a-done').textContent=done.toLocaleString();
  document.getElementById('a-total').textContent=total.toLocaleString();
  document.getElementById('a-bar').style.width=(total?Math.round(done*100/total):0)+'%';
},st=>{
  if(st.error){location.reload();return true;}
  if(!st.running&&st.result){location.href='""" + self.px + """/apply-result""" + task_q + """';return true;}
  return false;
});
</script>""")
            elif task and task["status"] == tasks.VERIFY:
                summary = result or {}
                # §5B：读不到 journal ≠ 确认没执行——不可读时如实说不可读，
                # 不渲染「已完成 None 项」这种伪计数。
                if summary.get("readable") is False:
                    done_note = "删除日志缺失或不可读，无法确认已执行的范围"
                else:
                    done_note = f"删除日志确认已完成 <b>{summary.get('deleted', 0)}</b> 项"
                pending = "日志中存在未决的暂存项，请先按删除日志核对并人工处理对应文件。" if summary.get("pending") else ""
                body = ("<div class=card><h3><span class='status-dot d-warn'></span>上次清理待核实</h3>"
                        f"<p>清理未正常结束，执行结果不确定，需按删除日志人工核实。{done_note}"
                        f"（日志：<code>{html.escape(str(summary.get('journal', '')))}</code>）。{pending}</p>"
                        "<p class=hint>已删除的部分不会重复删除；对同一计划重新执行时已删项自动跳过，"
                        "结果不确定的操作绝不会自动重放。</p></div>"
                        f"<p><a class='btn big' href='{self.px}/'>返回概览</a></p>")
            elif task and task["status"] == tasks.PARTIAL:
                body = self.error_body("清理部分完成后中止", task.get("error") or "") + \
                    "<p class=hint>已完成的部分记录在删除日志中，不会重复删除；处理问题后可对同一计划重新执行，已删项自动跳过。</p>" + \
                    f"<p><a class='btn big' href='{self.px}/apply-result{task_q}'>查看已完成的部分</a></p>"
            elif task and task["status"] == tasks.FAILED:
                body = self.error_body("删除执行失败", task.get("error") or "") + \
                    "<p class=hint>已完成的部分记录在删除日志中，不会重复删除；处理问题后可重新执行同一计划，已删项自动跳过。</p>" + \
                    f"<p><a class=btn href='{self.px}/'>返回概览</a></p>"
            elif out.get("result"):
                body = ("<div class=card><h3>" + ICONS_S['done'] + " 删除已成功执行</h3></div>"
                        f"<p><a class='btn' href='{self.px}/apply-result{task_q}'>查看结果</a></p>")
            elif progress.get("phase") == "applying":
                # 无任务记录但 progress 停在 applying：CLI 崩溃/旧版本残留，如实按中断呈现
                body = ("<div class=card><h3><span class='status-dot d-warn'></span>上次删除执行被中断</h3>"
                        "<p>删除没有执行完成。已完成的部分记录在删除日志中，不会重复删除；"
                        "处理问题后可对同一计划重新执行，已删项自动跳过。</p></div>"
                        f"<p><a class='btn big' href='{self.px}/'>返回概览</a></p>")
            else:
                body = ("<div class=card><h3>当前没有进行中的删除</h3>"
                        "<p class=hint>删除结果在执行完成后会在此显示。</p></div>"
                        f"<p><a class=btn href='{self.px}/'>返回概览</a></p>")
            self.page("<h1>删除执行状态</h1>" + body, active="home")
            return
        self.json_out(out)

    def get_apply_result(self, qs=None):
        qs = qs or {}
        mode, task = self._bound_task(qs, "apply")
        if mode == "missing":
            self._task_not_found()
            return
        cfg = self.cfg_or_none()
        if task and task["status"] in tasks.ACTIVE:
            self.page("<h1>删除正在执行中</h1><p class=hint>完成后本页会自动显示结果。</p>"
                      f"<p><a class='btn big' href='{self.px}/apply-status?task={task['id']}'>查看进度</a></p>", status=503, active="home")
            return
        if task and task["status"] == tasks.VERIFY:
            summary = self.task_result(task) or {}
            pending = "<p class=hint>日志中存在未决的暂存项：请先按删除日志核对并人工处理对应文件，再考虑重新执行。</p>" if summary.get("pending") else ""
            # §5B：读不到 journal ≠ 确认没执行——不可读时如实说不可读。
            if summary.get("readable") is False:
                done_head = "<h3>删除日志缺失或不可读，无法确认已执行的范围</h3>"
            else:
                done_head = f"<h3>删除日志确认已完成 <b>{summary.get('deleted', 0)}</b> 项</h3>"
            self.page("<h1>上次清理待核实</h1>"
                      f"<div class=card>{done_head}"
                      "<p>清理未正常结束，执行结果不确定，需按删除日志人工核实。"
                      f"日志：<code>{html.escape(str(summary.get('journal', '')))}</code></p>"
                      "<p class=hint>已完成的部分记录在删除日志中，不会重复删除；对同一计划重新执行时已删项自动跳过，"
                      "结果不确定的操作绝不会自动重放。</p></div>" + pending +
                      f"<p><a class='btn big' href='{self.px}/'>返回概览</a></p>", status=503, active="home")
            return
        if task and task["status"] == tasks.PARTIAL:
            summary = self.task_result(task) or {}
            self.page(self.error_body("清理部分完成后中止", task.get("error") or "") +
                      f"<p>删除日志确认已完成 <b>{summary.get('deleted', 0)}</b> 项"
                      f"（日志：<code>{html.escape(str(summary.get('journal', '')))}</code>）；"
                      "不会重复删除，处理后可对同一计划重新执行。</p>"
                      f"<p><a class='btn big' href='{self.px}/'>返回概览</a></p>", status=503, active="home")
            return
        if task and task["status"] == tasks.FAILED:
            self.page(self.error_body("删除执行失败", task.get("error") or "") +
                      "<p class=hint>已完成的部分记录在删除日志中，不会重复删除；处理问题后可对同一计划重新执行，已删项自动跳过。</p>" +
                      f"<p><a class=btn href='{self.px}/'>返回概览</a></p>", active="home")
            return
        # 引擎的 free_bytes_before/after 是 {root_id: 剩余字节}（free_space 按授权目录组织）；
        # 没有结果时先如实分流（处理中/被中断/无结果），绝不渲染「已删除 0 个」的成功页。
        r = self.task_result(task) if task and task["status"] == tasks.SUCCESS else None
        if task and task["status"] == tasks.SUCCESS and not r:
            # §四B「结果读取必须存在对应结果」：任务行在、终态成功，但完整结果
            # 没有落盘——如实说结果记录缺失，指向删除日志，不伪造成功页。
            self.page("<h1>该任务的结果记录缺失</h1>"
                      "<p class=hint>任务已结束，但完整结果没有保存下来；删除明细仍可按删除日志核对。</p>"
                      f"<p><a class='btn big' href='{self.px}/'>返回概览</a></p>", status=404, active="home")
            return
        if not r:
            progress = (v.read_progress(cfg) or {}) if cfg else {}
            if progress.get("phase") == "applying":
                self.page("<h1>上次删除执行被中断</h1>"
                          "<p>应用重启时删除没有执行完成。已完成的部分记录在删除日志中，不会重复删除；"
                          "处理问题后可对同一计划重新执行，已删项自动跳过。</p>"
                          f"<p><a class='btn big' href='{self.px}/'>返回概览</a></p>", status=503, active="home")
            else:
                self.page("<h1>当前没有删除结果</h1>"
                          "<p class=hint>尚未执行过清理，或执行记录已被清理；完成的清理会保留在任务记录中可随时回看。</p>"
                          f"<p><a class='btn big' href='{self.px}/'>返回概览</a></p>", active="home")
            return
        freed = r.get("logical_bytes", 0) / 2**20
        before = r.get("free_bytes_before") or {}
        after = r.get("free_bytes_after") or {}
        roots = {rt["id"]: rt for rt in (cfg or {}).get("roots", [])}
        devs = {}
        for rid, rt in roots.items():
            try:
                devs[rid] = os.stat(rt["path"]).st_dev
            except OSError:
                devs[rid] = rid  # 所在文件系统识别失败时按目录独立计入合计
        rows, delta, seen = [], 0, set()
        for rid in sorted(set(before) | set(after)):
            b, a = before.get(rid, 0), after.get(rid, 0)
            dev = devs.get(rid, rid)
            if dev not in seen:  # 同一文件系统的多个授权目录在合计里只计一次
                seen.add(dev)
                delta += a - b
            name = (roots.get(rid) or {"path": "已移除的目录 " + rid})["path"]
            rows.append(f"<tr><td>{html.escape(name)}</td><td>{b / 2**30:.1f} GB</td><td>{a / 2**30:.1f} GB</td>"
                        f"<td>{a - b:+,.0f} MB</td></tr>")
        self.page("<h1>" + ICONS_S['done'] + " 清理完成</h1>"
                  f"<div class=card><h3>已删除 <b>{r.get('deleted_files', 0)}</b> 个文件，释放约 {freed:.0f} MB</h3>"
                  "<table><thead><tr><th>授权目录</th><th>删除前剩余</th><th>删除后剩余</th><th>变化</th></tr></thead><tbody>"
                  + "".join(rows) +
                  f"<tr><td colspan=3>合计（同一文件系统只计一次）</td><td>{delta / 2**20:+,.0f} MB</td></tr></tbody></table>"
                  "<p>删除日志（每一步的详细记录）：<code>" + html.escape(str(r.get("journal", ""))) + "</code></p>"
                  + (f"<p>共享目录删除明细（文件管理器随时可查）：<code>{html.escape(str(r['export_report']))}</code></p>"
                     if r.get("export_report") else "")
                  + (f"<p class=hint>{html.escape(str(r['export_error']))}</p>" if r.get("export_error") else "")
                  + "<p class=hint>释放量按文件大小累计估算；剩余空间以各文件系统回报为准（快照等机制可能延迟释放）。"
                  "之后再次扫描，这些文件不会再出现。</p></div>"
                  f"<p><a class=btn href='{self.px}/'>返回概览</a></p>", active="home")


_TOOL_VERSIONS = None


def tool_versions(cfg):
    global _TOOL_VERSIONS
    if _TOOL_VERSIONS is not None:
        return _TOOL_VERSIONS
    try:
        ffmpeg, ffprobe = v.resolve_tools(cfg)
        out = subprocess.run([ffmpeg, "-version"], capture_output=True, text=True, timeout=10)
        first = (out.stdout or "").splitlines()[0]
        _TOOL_VERSIONS = first.split("version")[0].strip() or "ffmpeg"
        return _TOOL_VERSIONS
    except Exception as e:
        _TOOL_VERSIONS = "ffmpeg 不可用（" + str(e)[:80] + "）"
        return _TOOL_VERSIONS


def plan_worker(cfg, scan_id, selections):
    """计划复核（逐文件哈希校验）对大库可能持续数十分钟，放后台跑。

    任务占用在 post_plan（请求线程）完成；v.plan 内部收养并终结任务行
    （成功/失败/完整结果持久化）。§5A 计划生成与预演分离：任务 SUCCESS 只代表
    计划生成成功；预演（只读干跑）单独执行并记录成败，失败不回写 plan_error
    （那是生成失败的相位，任务行已 SUCCESS 时不串改），确认页据预演状态如实
    展示「已核验 / 未完成」。progress.json 的 plan_ready/plan_error 继续服务
    顶栏胶囊与旧状态兼容。"""
    try:
        result = v.plan(cfg, scan_id, selections)
    except v.Cancelled:
        v.write_progress(cfg, {"phase": "interrupted", "scan_id": scan_id})
        return
    except Exception as e:
        import traceback
        traceback.print_exc(file=sys.stderr)
        sys.stderr.flush()
        if cfg.get("_task_id"):
            tasks.finish(cfg, tasks.FAILED, error=str(e)[:500])
        v.write_progress(cfg, {"phase": "plan_error", "error": str(e)[:500],
                               "done": 0, "total": 0, "current": "", "started": ""})
        return
    v.write_progress(cfg, {"phase": "plan_ready", "plan_id": result["plan_id"],
                           "delete_files": result["delete_files"], "logical_bytes": result["logical_bytes"],
                           "done": 1, "total": 1, "current": "", "started": ""})
    preview = {"ok": True, "detail": None}
    try:
        preview["detail"] = v.apply(cfg, result["plan_id"])  # 预演明细仅本进程确认页展示
    except Exception as e:
        import traceback
        traceback.print_exc(file=sys.stderr)
        sys.stderr.flush()
        preview = {"ok": False, "error": str(e)[:500]}
    _PLAN_PREVIEW[result["plan_id"]] = preview


def apply_worker(cfg, plan_id, confirm):
    """执行删除可能持续较久（逐文件全量终检+原子暂存），放后台跑并上报进度。

    任务占用在 post_apply 完成；v.apply 内部收养并终结任务行：成功/完整结果，
    中途结束结合 journal 经 tasks.apply_outcome 定级 verify/partial/failed
    （§5B：不可证未执行一律 verify 待核实）。"""
    task_id = cfg.get("_task_id")
    try:
        result = v.apply(cfg, plan_id, execute=True, confirm=confirm)
        v.write_progress(cfg, {"phase": "apply_done", "task": task_id, "done": result.get("deleted_files", 0),
                               "total": result.get("deleted_files", 0), "current": "",
                               "freed": result.get("logical_bytes", 0), "started": ""})
    except Exception as e:
        import traceback
        traceback.print_exc(file=sys.stderr)
        sys.stderr.flush()
        # 二次前置校验可能在 tasks.run 收养之前失败。
        if cfg.get("_task_id"):
            tasks.finish(cfg, tasks.FAILED, error=str(e)[:500])
        v.write_progress(cfg, {"phase": "apply_error", "error": str(e)[:500],
                               "done": 0, "total": 0, "current": "", "started": ""})


def scan_worker(cfg):
    """扫描在后台线程跑；任务占用在 post_scan 完成，v.inventory 收养并终结
    （成功/用户停止=部分完成/失败），此处仅兜底记录异常供诊断页展示。"""
    try:
        v.inventory(cfg)
    except Exception as e:  # surface into progress + stderr (webui.log) for diagnosis
        import traceback
        traceback.print_exc(file=sys.stderr)
        sys.stderr.flush()
        v.write_progress(cfg, {"phase": "error", "error": str(e)[:500], "scan_id": "", "done": 0, "total": 0, "current": "", "started": ""})


def _reconcile_on_start(config_path):
    """webui 启动时核对未完成任务（§四B）。

    tasks.reconcile 内部先探测操作锁：仍有活进程在干活（如 CLI 引擎）时整体
    跳过，绝不误判。随后把 progress.json 残留的运行中相位落定为 interrupted，
    消灭「重启后页面长期显示执行中」的假运行。"""
    try:
        cfg = v.read_config(config_path)
    except (OSError, ValueError):
        return  # 配置不可读：首页呈现引导，不阻断启动
    settled = tasks.reconcile(cfg)
    if (settled or tasks.lock_free(cfg)) and tasks.active(cfg) is None:
        progress = v.read_progress(cfg) or {}
        if progress.get("phase") in {"discover", "fingerprint", "grouping", "planning", "applying"}:
            progress["phase"] = "interrupted"
            v.write_progress(cfg, progress)


if hasattr(socket, "AF_UNIX"):
    class UnixHTTPServer(ThreadingHTTPServer):
        address_family = socket.AF_UNIX

        def server_bind(self):
            socketserver.TCPServer.server_bind(self)
            self.server_name = "videodedupe"
            self.server_port = 0
else:  # Windows 开发机：走 --tcp
    UnixHTTPServer = None


def build_server(cfg_path, socket_path=None, tcp_port=None):
    Handler.config = cfg_path
    if socket_path:
        if UnixHTTPServer is None:
            raise v.Unsafe("此平台不支持 AF_UNIX socket；请使用 --tcp 开发模式")
        path = Path(socket_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            path.unlink()
        server = UnixHTTPServer(str(path), Handler)
        server.gateway = True
        os.chmod(path, 0o660)
        return server
    server = ThreadingHTTPServer(("127.0.0.1", tcp_port or 18099), Handler)
    server.gateway = False
    return server


def main():
    parser = argparse.ArgumentParser(description="视频查重 Web UI（飞牛统一网关）")
    parser.add_argument("--config", required=True)
    parser.add_argument("--socket", help="AF_UNIX socket 路径（fnOS 网关模式）")
    parser.add_argument("--tcp", type=int, help="开发/测试用 TCP 端口")
    args = parser.parse_args()
    # 空授权目录（roots=[]）是合法启动状态：首页呈现引导；这里不 fail fast。
    _reconcile_on_start(args.config)  # 重启核对（§四B）：终结陈旧任务行、落定假运行相位
    server = build_server(args.config, socket_path=args.socket, tcp_port=args.tcp)
    mode = args.socket or f"tcp://{server.server_address[0]}:{server.server_address[1]}"
    print(f"videodedupe webui listening on {mode}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    sys.exit(main())
