"""網頁後台：查看收集的訊息、各群組統計、問題分析、公告與報告。

登入：/admin/login 輸入密碼（.env 的 ADMIN_WEB_PASSWORD），以 cookie「__session」保持登入
（Firebase Hosting 只會轉送這個名稱的 cookie）。沒設密碼時後台關閉。請務必走 HTTPS。
"""
from __future__ import annotations

import csv
import hashlib
import io
import logging
import re
import hmac
import json
import secrets
import time
from collections import Counter
from datetime import date as date_cls, datetime, timedelta
from pathlib import Path
from typing import Callable
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlparse

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from markupsafe import Markup, escape

from . import fixreport, pipeline
from .db import CLOSED
from .pipeline import KIND_ZH, STATUS_ZH

log = logging.getLogger(__name__)
TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
TEMPLATES.env.globals.update(KIND_ZH=KIND_ZH, STATUS_ZH=STATUS_ZH)
PAGE_SIZE = 100
MESSAGES_PER_CARD = 15
COOKIE = "__session"


def _fmt_time(iso: str | None) -> str:
    if not iso:
        return ""
    try:
        if len(iso) == 10:   # 只有日期
            return datetime.fromisoformat(iso).strftime("%m/%d")
        return datetime.fromisoformat(iso).strftime("%m/%d %H:%M")
    except ValueError:
        return iso


TEMPLATES.env.filters["t"] = _fmt_time
# 系統名稱只取括號前的主要名稱（列表比較不擠），完整名稱放在滑鼠提示
TEMPLATES.env.filters["shortname"] = lambda n: re.split(r"[（(]", n or "", maxsplit=1)[0].strip() or n


def _linkify(text: str) -> Markup:
    """跳脫後把 http(s) 網址變成可點的連結（新分頁開啟）。"""
    out = str(escape(text or ""))
    return Markup(re.sub(r"https?://[^\s<>\"']+",
                         lambda m: f'<a href="{m.group(0)}" target="_blank" rel="noopener noreferrer">{m.group(0)}</a>', out))


TEMPLATES.env.filters["linkify"] = _linkify
TEMPLATES.env.filters["fromjson"] = lambda s: json.loads(s) if s else None


class LoginRequired(Exception):
    """未登入：轉到登入頁（expired＝閒置太久自動登出）。"""

    def __init__(self, next_url: str, expired: bool = False):
        self.next_url = next_url
        self.expired = expired


# ============================================================ 登入 cookie


def _secret(settings) -> bytes:
    base = settings.session_secret or ("pw:" + settings.admin_web_password)
    return hashlib.sha256(base.encode()).digest()


def _idle_seconds(settings) -> int:
    return int(getattr(settings, "admin_idle_minutes", 60) or 60) * 60


def make_session(settings) -> str:
    """登入 cookie：到期時間＝現在＋閒置時間；每次使用後台都會往後延（refresh_session）。"""
    exp = int(time.time()) + _idle_seconds(settings)
    sig = hmac.new(_secret(settings), str(exp).encode(), hashlib.sha256).hexdigest()
    return f"{exp}.{sig}"


def valid_session(settings, value: str | None) -> bool:
    if not value or "." not in value:
        return False
    exp, sig = value.split(".", 1)
    if not exp.isdigit() or int(exp) < time.time():
        return False
    good = hmac.new(_secret(settings), exp.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(good, sig)


def _set_session(resp, request: Request, settings):
    # cookie 本身留 7 天：真正的登入期限是 cookie 裡簽名的到期時間（閒置時間）。若 cookie 跟著到期，
    # 瀏覽器會自己刪掉，伺服器就分不出「閒置太久登出」和「從沒登入」（無法提示、POST 會變成 401 錯誤頁）
    resp.set_cookie(COOKIE, make_session(settings), max_age=7 * 86400, httponly=True,
                    secure=_is_https(request, settings), samesite="lax", path="/")
    return resp


def refresh_session(request: Request, resp, settings) -> None:
    """有在使用後台就把登入往後延；閒置超過 admin_idle_minutes 才會登出（middleware 呼叫）。"""
    path = request.url.path
    if not path.startswith("/admin") or path in ("/admin/login", "/admin/logout") or resp.status_code in (401, 403):
        return
    value = request.cookies.get(COOKIE)
    if not valid_session(settings, value):
        return
    if int(value.split(".", 1)[0]) - time.time() < _idle_seconds(settings) - 60:   # 最多每分鐘更新一次
        _set_session(resp, request, settings)


def _allowed_hosts(request: Request, settings) -> set[str]:
    hosts = {request.url.netloc}
    fwd = request.headers.get("x-forwarded-host")
    if fwd:
        hosts.add(fwd.split(",")[0].strip())
    if settings.public_base_url:
        hosts.add(urlparse(settings.public_base_url).netloc)
    return hosts


def _check_same_origin(request: Request, settings) -> None:
    """防止其他網站利用瀏覽器的登入狀態送出表單（CSRF）。"""
    src = request.headers.get("origin") or request.headers.get("referer")
    if not src or urlparse(src).netloc not in _allowed_hosts(request, settings):
        raise HTTPException(403, "來源不符")


def _is_https(request: Request, settings) -> bool:
    return (settings.public_base_url.startswith("https://") or request.url.scheme == "https"
            or request.headers.get("x-forwarded-proto", "").startswith("https"))


# ============================================================ 路由


def build_router(get_bot: Callable) -> APIRouter:
    def auth(request: Request):
        bot = get_bot()
        if not bot.s.admin_web_password:
            raise HTTPException(503, "後台未啟用：請在設定中填入 ADMIN_WEB_PASSWORD")
        cookie = request.cookies.get(COOKIE)
        if not valid_session(bot.s, cookie):
            if request.method == "GET":
                raise LoginRequired(str(request.url.path) + (f"?{request.url.query}" if request.url.query else ""),
                                    expired=bool(cookie))
            if cookie:      # 閒置太久登出後才按按鈕：回登入頁，登入後回到原本的頁面
                ref = urlparse(request.headers.get("referer") or "")
                raise LoginRequired(_safe_next(ref.path + (f"?{ref.query}" if ref.query else "")), expired=True)
            raise HTTPException(401, "請先登入")
        if request.method == "POST":
            _check_same_origin(request, bot.s)
        return bot

    public = APIRouter(prefix="/admin")
    r = APIRouter(prefix="/admin", dependencies=[Depends(auth)])

    def render(request: Request, template: str, **ctx) -> HTMLResponse:
        systems = get_bot().systems
        return TEMPLATES.TemplateResponse(request, template, {
            "nav": template.split(".")[0], "sysname": systems.name, "sys_options": systems.options(),
            "code_analysis": get_bot().s.code_analysis, "idle_minutes": get_bot().s.admin_idle_minutes, **ctx})

    def back(url: str) -> RedirectResponse:
        return RedirectResponse(url, status_code=303)

    # ------------------------------------------------------------ 登入／登出
    @public.get("/login", response_class=HTMLResponse)
    def login_page(request: Request, next: str = "/admin/daily", error: str = "", expired: int = 0):
        if not get_bot().s.admin_web_password:
            raise HTTPException(503, "後台未啟用：請在設定中填入 ADMIN_WEB_PASSWORD")
        resp = render(request, "login.html", next=_safe_next(next), error=error, expired=expired)
        if expired:
            resp.delete_cookie(COOKIE, path="/")
        return resp

    @public.post("/login")
    def login(request: Request, password: str = Form(...), next: str = Form("/admin/daily")):
        bot = get_bot()
        pw = bot.s.admin_web_password
        if not pw:
            raise HTTPException(503, "後台未啟用")
        _check_same_origin(request, bot.s)
        if not secrets.compare_digest(password.encode(), pw.encode()):
            time.sleep(1)  # 減緩暴力猜測
            return back(f"/admin/login?error=1&next={quote(_safe_next(next))}")
        return _set_session(back(_safe_next(next)), request, bot.s)

    @public.post("/logout")
    def logout():
        resp = back("/admin/login")
        resp.delete_cookie(COOKIE, path="/")
        return resp

    # ------------------------------------------------------------ 總覽
    @r.get("", response_class=HTMLResponse)
    def overview(request: Request, group: str = "", days: int = 14):
        bot = get_bot()
        db = bot.db
        days = days if days in (7, 14, 30, 90) else 14
        now = bot.now()
        data = Snapshot(db)
        return render(request, "overview.html", groups=group_stats(data, db, now), group=group, days=days,
                      tiles=overview_tiles(data, db, now, group), series=daily_feedback(data, db, now, days, group),
                      kinds=kind_breakdown(data, group), group_label=db.group_label(group) if group else "",
                      by_system=system_breakdown(data, bot.systems, group))

    # ------------------------------------------------------------ 負責單位
    @r.get("/units", response_class=HTMLResponse)
    def units(request: Request):
        bot = get_bot()
        db = bot.db
        rows = group_stats(Snapshot(db), db, bot.now())
        active = [g for g in rows if g.get("active") and not g.get("excluded")]
        excluded = [g for g in rows if g.get("active") and g.get("excluded")]
        left = [g for g in rows if not g.get("active")]
        unset = [g for g in active if not g.get("center_set")]
        return render(request, "units.html", profile=bot.bot_profile(), active=active, left=left, unset=unset,
                      excluded=excluded, accounts=db.all_group_accounts())

    # ------------------------------------------------------------ 群組
    @r.get("/groups/{gid}", response_class=HTMLResponse)
    def group_detail(request: Request, gid: str, page: int = 1):
        bot = get_bot()
        db = bot.db
        g = db.group(gid)
        if not g:
            raise HTTPException(404)
        data = Snapshot(db)
        stats = next((x for x in group_stats(data, db, bot.now()) if x["id"] == gid), None)
        my_fb = [f for f in data.feedback if f["group_id"] == gid]
        counts = Counter(f["issue_id"] for f in my_fb if f.get("issue_id"))
        issues = sorted((dict(i, n=counts[i["id"]]) for i in data.issues if i["id"] in counts),
                        key=lambda i: (i["status"] in CLOSED, -i["id"]))
        msgs, total = db.messages_page(gid, "", page, PAGE_SIZE)
        _mark_used(msgs, data.feedback)
        return render(request, "group.html", g=g, stats=stats, issues=issues, feedback=list(reversed(my_fb))[:100],
                      msgs=msgs, page=page, pages=max(1, -(-total // PAGE_SIZE)), label=db.group_label(gid),
                      shared=lambda iid: len(data.issue_groups(iid)), accounts=db.group_accounts(gid))

    @r.post("/groups/{gid}/systems")
    async def set_systems(gid: str, request: Request):
        bot = get_bot()
        form = await request.form()
        chosen = [x for x in form.getlist("systems") if bot.systems.valid(x)]
        bot.db.set_group_systems(gid, chosen)
        return back(f"/admin/groups/{gid}")

    @r.post("/groups/{gid}/accounts")
    async def set_accounts(gid: str, request: Request):
        """各系統的登入帳號密碼（每列：系統、帳號、密碼、備註；帳號密碼都空白＝刪除這列）。"""
        bot = get_bot()
        form = await request.form()
        cols = [form.getlist(k) for k in ("acc_sys", "acc_user", "acc_pw", "acc_note")]
        items = [{"system_id": sid if bot.systems.valid(sid) else "", "account": user, "password": pw, "note": note}
                 for sid, user, pw, note in zip(*cols)]
        if not bot.db.set_group_accounts(gid, items, bot.now()):
            raise HTTPException(404)
        nxt = str(form.get("next") or "")
        return back(_safe_next(nxt) if nxt else f"/admin/groups/{gid}#accounts")

    @r.post("/groups/{gid}/mode")
    def set_mode(gid: str, mode: str = Form(...)):
        get_bot().db.set_group_mode(gid, mode)
        return back(f"/admin/groups/{gid}")

    @r.post("/groups/{gid}/exclude")
    def set_exclude(gid: str, action: str = Form(...)):
        get_bot().db.set_group_excluded(gid, action == "exclude")
        return back(f"/admin/groups/{gid}")

    @r.post("/groups/{gid}/center")
    def set_center(gid: str, center: str = Form(...)):
        get_bot().db.set_group_company(gid, center.strip())
        return back(f"/admin/groups/{gid}")

    # ------------------------------------------------------------ 訊息
    @r.get("/messages", response_class=HTMLResponse)
    def messages(request: Request, center: str = "", group: str = "", q: str = "", page: int = 1, month: str = ""):
        bot = get_bot()
        db = bot.db
        month = month if re.fullmatch(r"\d{4}-\d{2}", month or "") else ""
        # 分頁標籤：每個中心單位一個（同一個中心的多個 LINE 群組合併）；新加入的群組會自動出現
        centers: dict[str, dict] = {}
        for g in db.groups():
            label = db.group_label(g["id"])
            c = centers.setdefault(label, {"label": label, "group_ids": [], "count": 0, "last": "",
                                           "active": False, "unset": False, "off": True, "summary": True})
            c["group_ids"].append(g["id"])
            c["count"] += g.get("msg_count") or 0
            c["last"] = max(c["last"], g.get("last_msg_at") or "")
            c["active"] = c["active"] or bool(g.get("active"))
            c["unset"] = c["unset"] or (bool(g.get("active")) and not g.get("center_set"))
            mode = db.group_mode(g)
            c["off"] = c["off"] and mode == "off"
            c["summary"] = c["summary"] and mode == "summary"
        tabs = sorted(centers.values(), key=lambda c: c["last"], reverse=True)
        tabs.sort(key=lambda c: not c["active"])
        if group and db.group(group):            # 舊連結：?group=… → 對應的中心分頁
            center = db.group_label(group)
        if month:   # 選了月份：分頁上的數字改成那個月的訊息數
            for t in tabs:
                t["count"] = db.count_messages_in_month(t["group_ids"], month)
        current = centers.get(center)
        msgs, total = db.messages_page(current["group_ids"] if current else "", q.strip(), page, PAGE_SIZE, month=month)
        _mark_used(msgs, db.all_feedback())
        return render(request, "messages.html", tabs=tabs, current=current, msgs=msgs, q=q, page=page,
                      pages=max(1, -(-total // PAGE_SIZE)), total=total, label=db.group_label,
                      month=month, months=_month_options(db, bot.now()))

    @r.get("/messages.csv")
    def messages_csv(center: str = "", month: str = ""):
        bot = get_bot()
        db = bot.db
        if not re.fullmatch(r"\d{4}-\d{2}", month or ""):
            raise HTTPException(400, "請選擇月份")
        ids = [g["id"] for g in db.groups() if db.group_label(g["id"]) == center] if center else []
        if center and not ids:
            raise HTTPException(404)
        rows = db.messages_in_month(ids, month)
        _mark_used(rows, db.all_feedback())
        base = bot.s.public_base_url
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["時間", "中心", "LINE 群組", "發言者", "類型", "內容", "截圖", "整理成回饋"])
        kind_zh = {"text": "文字", "image": "截圖", "file": "檔案"}
        for m in rows:
            g = db.group(m["group_id"]) or {}
            w.writerow([m["created_at"][:16].replace("T", " "), db.group_label(m["group_id"]), g.get("name") or "",
                        m.get("display_name") or "", kind_zh.get(m["kind"], m["kind"]), m.get("text") or "",
                        f"{base}/admin/images/{m['id']}" if m.get("image_ref") else "",
                        f"#{m['feedback_id']}" if m.get("feedback_id") else ""])
        name = f"messages-{month}{'-' + center if center else ''}.csv"
        return Response("\ufeff" + buf.getvalue(), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}"})

    @r.get("/images/{mid}")
    def image(mid: int):
        bot = get_bot()
        m = bot.db.message(mid)
        got = bot.files.read(m.get("image_ref")) if m and m.get("image_ref") else None
        if not got:
            raise HTTPException(404)
        data, ctype = got
        return Response(data, media_type=ctype, headers={"Cache-Control": "private, max-age=3600"})

    # ------------------------------------------------------------ 問題
    @r.get("/issues", response_class=HTMLResponse)
    def issues(request: Request, stage: str = "all", kind: str = "", group: str = "", system: str = "",
               days: str = "30", scope: str = "", checked: int = 0, keep: str = ""):
        bot = get_bot()
        pipeline.dedupe_drafts(bot.db, bot.now())
        board = issue_board(bot.db, bot.systems, bot.now(), stage, kind, group, system, days, scope,
                            keep={int(x) for x in keep.split(",") if x.isdigit()})
        here = str(request.url.path) + (f"?{request.url.query}" if request.url.query else "")
        return render(request, "issues.html", board=board, stage=board["stage"], kind=kind, group=group,
                      system=system, scope=scope, days=board["days"], groups=board["groups"], label=board["label"], here=here,
                      STAGES=STAGES, RESULTS=fixreport.RESULTS, checked=checked,
                      author=unquote(request.cookies.get("fbot_author", "")))

    @r.get("/issues/{iid}", response_class=HTMLResponse)
    def issue_detail(request: Request, iid: int):
        db = get_bot().db
        author = unquote(request.cookies.get("fbot_author", ""))
        others = [x for x in db.all_issues() if x["id"] != iid and x["status"] != "merged"]
        i = db.issue(iid)
        if not i:
            raise HTTPException(404)
        fb = db.issue_feedback(iid)
        by_group: dict[str, list] = {}
        for f in fb:
            by_group.setdefault(f["group_id"], []).append(f)
        msg_ids = [m for f in fb for m in json.loads(f["message_ids"])]
        anns = [a for a in db.announcements() if iid in json.loads(a["issue_ids"])]
        return render(request, "issue.html", i=i, by_group=by_group, source=db.messages_by_ids(msg_ids), anns=anns,
                      analysis=json.loads(i["analysis"]) if i.get("analysis") else None,
                      commits=json.loads(i.get("fix_commits") or "[]"), label=db.group_label, all_groups=db.groups(),
                      fix_prompt=pipeline.fix_prompt(db, get_bot().systems, iid),
                      notes=json.loads(i.get("notes") or "[]"), author=author, others=others)

    @r.post("/issues/{iid}/edit")
    def issue_edit(iid: int, title: str = Form(...), summary: str = Form(""), kind: str = Form(...),
                   system: str = Form(...), priority: str = Form(""), module: str = Form(""),
                   assignee: str = Form("")):
        bot = get_bot()
        i = bot.db.issue(iid)
        if not i:
            raise HTTPException(404)
        if kind not in KIND_ZH or not bot.systems.valid(system):
            raise HTTPException(400, "欄位內容不正確")
        fields = {"title": title.strip()[:200] or i["title"], "summary": summary.strip(), "kind": kind,
                  "module": module.strip() or None}
        if system != i.get("system_id"):
            fields["system_id"] = system
            for f in bot.db.issue_feedback(iid):
                bot.db.s.update("feedback", f["id"], {"system_id": system})
        bot.db.update_issue(iid, bot.now(), **fields)
        return back(f"/admin/issues/{iid}")

    @r.post("/issues/{iid}/note")
    def issue_note(iid: int, request: Request, author: str = Form(""), text: str = Form(...)):
        bot = get_bot()
        if not bot.db.issue(iid):
            raise HTTPException(404)
        if text.strip():
            bot.db.add_issue_note(iid, author.strip()[:40] or "（未署名）", text.strip()[:2000], bot.now())
        return remember_author(back(f"/admin/issues/{iid}#notes"), request, author)

    @r.post("/issues/{iid}/merge")
    def issue_merge(iid: int, target: int = Form(...), author: str = Form("")):
        bot = get_bot()
        err = pipeline.merge_issues(bot.db, iid, target, bot.now(), author)
        if err:
            raise HTTPException(400, err)
        return back(f"/admin/issues/{target}")

    @r.post("/feedback/{fid}/move")
    def feedback_move(fid: int, target: str = Form(...)):
        bot = get_bot()
        f = bot.db.s.get("feedback", fid)
        if not f:
            raise HTTPException(404)
        if target == "new":
            new_id = pipeline.split_feedback(bot.db, fid, bot.now())
            return back(f"/admin/issues/{new_id}")
        if not target.isdigit() or not bot.db.issue(int(target)) or bot.db.issue(int(target))["status"] == "merged":
            raise HTTPException(400, "目標問題編號不正確")
        bot.db.move_feedback(fid, int(target))
        return back(f"/admin/issues/{int(target)}")

    # ------------------------------------------------------------ 修改回報（貼上 md）
    @r.get("/fixes/new", response_class=HTMLResponse)
    def fix_new(request: Request, issues: str = ""):
        bot = get_bot()
        picked = [bot.db.issue(int(x)) for x in re.findall(r"\d+", issues)]
        picked = [i for i in picked if i]
        sid = picked[0].get("system_id") if picked else ""
        tpl = fixreport.template(picked, sid or "系統代號", bot.systems.name(sid) if sid else "系統名稱",
                                 bot.now().strftime("%Y-%m-%d"))
        return render(request, "fix_new.html", md=tpl if picked else "", blank=tpl, check=None, upd=None)

    @r.post("/fixes/check", response_class=HTMLResponse)
    def fix_check(request: Request, md: str = Form(...)):
        bot = get_bot()
        heads = fixreport.report_headers(md)
        others = [h for h in heads if h != fixreport.DAILY_HEADER]
        if len(others) > 1 or (others and fixreport.DAILY_HEADER in heads):
            # 每日更新報告可以好幾份一起套用；其他種類一次只能一份
            return render(request, "fix_new.html", md=md, blank="", check=None, upd=None, mixed=heads)
        if fixreport.has_daily_report(md):     # 可以一次貼好幾個系統的報告
            reps = [fixreport.parse_daily(x) for x in fixreport.split_daily(md)]
            dailies = [{"rep": r, "sid": pipeline._match_system(bot.systems, r.system)} for r in reps]
            return render(request, "fix_new.html", md=md, blank="", check=None, upd=None, dailies=dailies,
                          daily_ok=all(not d["rep"].errors and d["sid"] for d in dailies))
        if fixreport.is_check_report(md):
            return render(request, "fix_new.html", md=md, blank="", check=None, upd=None,
                          chk=pipeline.check_issue_check(bot.db, bot.systems, md), RESULTS=fixreport.RESULTS)
        if fixreport.is_update_report(md):
            return render(request, "fix_new.html", md=md, blank="", check=None,
                          upd=pipeline.check_update_report(bot.db, bot.systems, md))
        return render(request, "fix_new.html", md=md, blank="", upd=None,
                      check=pipeline.check_fix_report(bot.db, bot.systems, md))

    @r.post("/updates/apply")
    async def update_apply(request: Request):
        bot = get_bot()
        form = await request.form()
        md = str(form.get("md") or "")
        ids = [int(x) for x in form.getlist("resolve") if str(x).isdigit()]
        res = pipeline.apply_update_report(bot.db, bot.systems, md, bot.now(),
                                           unquote(request.cookies.get("fbot_author", "")), resolve_ids=ids)
        if not res.ok:
            raise HTTPException(400, "；".join(res.errors))
        return back(f"/admin/systems/{res.system_id}?applied={res.change_id}")

    @r.post("/checks/apply")
    async def check_apply(request: Request):
        bot = get_bot()
        form = await request.form()
        md = str(form.get("md") or "")
        ids = [int(x) for x in form.getlist("resolve") if str(x).isdigit()]
        res = pipeline.apply_issue_check(bot.db, bot.systems, md, bot.now(),
                                         unquote(request.cookies.get("fbot_author", "")), resolve_ids=ids)
        if not res.ok:
            raise HTTPException(400, "；".join(res.errors))
        return back(f"/admin/issues?stage=all&system={res.system_id}&checked=1")

    @r.post("/fixes/apply")
    def fix_apply(request: Request, md: str = Form(...), author: str = Form("")):
        bot = get_bot()
        res = pipeline.apply_fix_report(bot.db, bot.systems, md, bot.now(),
                                        author or unquote(request.cookies.get("fbot_author", "")))
        if not res.ok:
            raise HTTPException(400, "；".join(res.errors))
        return back(f"/admin/systems/{res.system_id}?applied={res.change_id}")

    # ------------------------------------------------------------ 系統（修改紀錄、現況摘要）
    @r.get("/systems", response_class=HTMLResponse)
    def systems_list(request: Request):
        bot = get_bot()
        rows = []
        for sid, name in bot.systems.options():
            ch = bot.db.changes(sid)
            rows.append({"id": sid, "name": name, "changes": len(ch), "last": ch[0]["date"] if ch else "",
                         "synced": bot.db.get_kv(f"last_update_commit:{sid}") or ""})
        return render(request, "systems.html", rows=rows)

    @r.get("/systems/{sid}", response_class=HTMLResponse)
    def system_detail(request: Request, sid: str, applied: int = 0):
        bot = get_bot()
        if not bot.systems.valid(sid):
            raise HTTPException(404)
        db = bot.db
        return render(request, "system.html", sid=sid, name=bot.systems.name(sid), changes=db.changes(sid),
                      update_prompt=pipeline.update_prompt(db, bot.systems, sid, bot.now()),
                      last_commit=db.get_kv(f"last_update_commit:{sid}") or "",
                      last_update_at=db.get_kv(f"last_update_at:{sid}") or "",
                      applied=applied, summary=db.get_kv(f"system_summary:{sid}") or "",
                      summary_at=db.get_kv(f"system_summary_at:{sid}") or "",
                      pending=db.get_kv(f"system_summary_pending:{sid}") == "1")

    @r.get("/systems/{sid}/check-prompt.txt")
    def system_check_prompt(sid: str):
        """問題頁「用最新程式比對問題」按鈕：取得給 Claude Code 的比對指令（按下才產生）。"""
        bot = get_bot()
        if not bot.systems.valid(sid):
            raise HTTPException(404)
        return Response(pipeline.check_prompt(bot.db, bot.systems, sid, bot.now()),
                        media_type="text/plain; charset=utf-8")

    @r.get("/systems/{sid}/changelog.md")
    def system_changelog(sid: str):
        bot = get_bot()
        if not bot.systems.valid(sid):
            raise HTTPException(404)
        md = pipeline.system_changelog_md(bot.db, bot.systems, sid)
        return Response(md, media_type="text/markdown; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{sid}-changelog.md"'})

    @r.post("/systems/{sid}/summary")
    def system_summary(sid: str):
        bot = get_bot()
        if not bot.systems.valid(sid):
            raise HTTPException(404)
        bot.db.set_kv(f"system_summary_pending:{sid}", "1")

        def job():
            try:
                pipeline.system_summary(bot.db, bot.llm, bot.systems, sid, bot.now())
            except Exception:  # noqa: BLE001
                log.exception("系統現況摘要失敗")
            finally:
                bot.db.set_kv(f"system_summary_pending:{sid}", "0")

        from .app import _spawn
        _spawn(job)
        return back(f"/admin/systems/{sid}")

    # ------------------------------------------------------------ 行事曆（拜訪、已排事情）
    @r.get("/calendar", response_class=HTMLResponse)
    def calendar_page(request: Request, month: str = ""):
        bot = get_bot()
        cal = calendar_month(bot.db, bot.now(), month)
        return render(request, "calendar.html", cal=cal, EVENT_KINDS=EVENT_KINDS,
                      author=unquote(request.cookies.get("fbot_author", "")))

    def _event_fields(kind: str, date: str, start: str, end: str, title: str, note: str, author: str) -> dict:
        if kind not in EVENT_KINDS:
            raise HTTPException(400, "請選擇事項類型")
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date or ""):
            raise HTTPException(400, "請填日期")
        for t in (start, end):
            if t and not re.fullmatch(r"\d{2}:\d{2}", t):
                raise HTTPException(400, "時間格式不對")
        if start and end and end < start:
            raise HTTPException(400, "結束時間比開始時間早")
        if not title.strip():
            raise HTTPException(400, "請填事項")
        return {"kind": kind, "date": date, "start": start or "", "end": end or "", "title": title.strip()[:100],
                "note": note.strip()[:1000], "author": author.strip()[:40] or "（未署名）"}

    @r.post("/calendar/events")
    def event_add(request: Request, kind: str = Form(...), date: str = Form(...), start: str = Form(""),
                  end: str = Form(""), title: str = Form(...), note: str = Form(""), author: str = Form("")):
        bot = get_bot()
        bot.db.add_event(_event_fields(kind, date, start, end, title, note, author), bot.now())
        return remember_author(back(f"/admin/calendar?month={date[:7]}#d{date}"), request, author)

    @r.post("/calendar/events/{eid}")
    def event_edit(request: Request, eid: int, kind: str = Form(...), date: str = Form(...), start: str = Form(""),
                   end: str = Form(""), title: str = Form(...), note: str = Form(""), author: str = Form("")):
        bot = get_bot()
        if not bot.db.event(eid):
            raise HTTPException(404)
        bot.db.update_event(eid, _event_fields(kind, date, start, end, title, note, author), bot.now())
        return remember_author(back(f"/admin/calendar?month={date[:7]}#d{date}"), request, author)

    @r.post("/calendar/events/{eid}/delete")
    def event_delete(eid: int):
        bot = get_bot()
        e = bot.db.event(eid)
        if not e:
            raise HTTPException(404)
        bot.db.delete_event(eid)
        return back(f"/admin/calendar?month={e['date'][:7]}")

    # ------------------------------------------------------------ 單位報表（每天／每月）
    @r.get("/daily", response_class=HTMLResponse)
    def daily(request: Request, month: str = "", system: str = ""):
        bot = get_bot()
        board = daily_board(bot.db, bot.systems, bot.now(), month, system)
        return render(request, "daily.html", board=board, system=system, months=_month_options(bot.db, bot.now()))

    @r.get("/daily/issues.md")
    def daily_issues_md(system: str = ""):
        """下載給協作夥伴的檔案：未解決的問題＋給 Claude 的比對指示。"""
        bot = get_bot()
        sids = [sid for sid, _ in bot.systems.options() if not system or sid == system]
        if not sids:
            raise HTTPException(404)
        name = f"david-open-issues-{bot.now().strftime('%Y%m%d')}{'-' + system if system else ''}.md"
        return Response(pipeline.team_prompt(bot.db, bot.systems, sids, bot.now()), media_type="text/markdown; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"})

    @r.post("/daily/apply")
    def daily_apply(request: Request, md: str = Form(...)):
        bot = get_bot()
        results = pipeline.apply_daily_reports(bot.db, bot.systems, md, bot.now(),
                                               unquote(request.cookies.get("fbot_author", "")))
        bad = [e for res in results for e in res.errors]
        if not results or bad:
            raise HTTPException(400, "；".join(bad) or "沒有每日更新報告")
        date = max(res.date for res in results)
        return back(f"/admin/daily?month={date[:7]}#d{date}")

    @r.get("/unit-report", response_class=HTMLResponse)
    def unit_report(request: Request, period: str = "month", date: str = "", group: str = ""):
        bot = get_bot()
        rep = build_unit_report(bot.db, bot.systems, bot.now(), period, date, group)
        return render(request, "unit_report.html", rep=rep, groups=bot.db.groups(), group=group,
                      label=bot.db.group_label)

    @r.get("/unit-report.csv")
    def unit_report_csv(period: str = "month", date: str = "", group: str = ""):
        bot = get_bot()
        rep = build_unit_report(bot.db, bot.systems, bot.now(), period, date, group)
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["區塊", "單位", "日期", "問題編號", "系統", "類型", "標題", "內容／怎麼改", "提出者／位置", "目前狀態"])
        for u in rep["units"]:
            lab = u["label"] + ("（不收集，不統計）" if u.get("excluded") else "")
            for x in u["asked"]:
                w.writerow(["詢問", lab, x["date"], x["issue_id"] or "", x["system"], x["kind"], x["title"],
                            x["detail"], x["reporter"], x["status"]])
            for x in u["solved"]:
                w.writerow(["已解決", lab, x["date"], x["id"], x["system"], x["kind"], x["title"],
                            x["note"], x["where"], "已完成"])
        name = f"unit-report-{rep['key']}.csv"
        return Response("\ufeff" + buf.getvalue(), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{name}"'})

    @r.post("/issues/{iid}/analyze")
    def issue_analyze(iid: int):
        bot = get_bot()
        if not bot.s.code_analysis:
            raise HTTPException(400, "目前是手動模式，沒有開啟程式分析（CODE_ANALYSIS）")
        err = pipeline.request_analysis(bot.db, iid, bot.now())
        if err:
            raise HTTPException(400, err)
        bot.start_job("analyze")
        return back(f"/admin/issues/{iid}")

    @r.post("/issues/{iid}/system")
    def issue_system(iid: int, system: str = Form(...)):
        bot = get_bot()
        if not bot.systems.valid(system):
            raise HTTPException(400, "系統代號不正確")
        if not pipeline.set_issue_system(bot.db, iid, system, bot.now()):
            raise HTTPException(404)
        return back(f"/admin/issues/{iid}")

    @r.post("/issues/{iid}/resolve")
    def issue_resolve(request: Request, iid: int, note: str = Form(...), location: str = Form(""),
                      next: str = Form("")):
        bot = get_bot()
        if not bot.db.issue(iid):
            raise HTTPException(404)
        pipeline.resolve_issue(bot.db, iid, note.strip(), location.strip(), bot.now())
        pipeline.record_resolution(bot.db, iid, bot.now(), unquote(request.cookies.get("fbot_author", "")))
        return back(_safe_next(next) if next else f"/admin/issues/{iid}")

    @r.post("/issues/{iid}/announce")
    def issue_announce(iid: int, next: str = Form("")):
        """立即替這個問題產生公告草稿（會使用少量 AI 額度）。"""
        bot = get_bot()
        if not bot.db.issue(iid):
            raise HTTPException(404)
        pipeline.announce_issue(bot.db, bot.llm, bot.systems, iid, bot.now())
        return back(_safe_next(next) if next else f"/admin/issues/{iid}")

    @r.post("/issues/new")
    def issue_new(request: Request, systems: list[str] = Form([]), title: str = Form(...), detail: str = Form(""),
                  kind: str = Form("bug"), group: str = Form(""), next: str = Form("")):
        """手動新增要處理的問題（可勾選多個系統，每個系統一個問題；可指定提出的單位）。"""
        bot = get_bot()
        title = title.strip()[:200]
        sids = [x for x in systems if bot.systems.valid(x)]
        if not title or not sids or kind not in KIND_ZH:
            raise HTTPException(400, "請輸入問題並勾選系統")
        if group and not bot.db.group(group):
            raise HTTPException(400, "單位不正確")
        now = bot.now()
        author = unquote(request.cookies.get("fbot_author", "")) or "管理者"
        made = []
        for sid in sids:
            iid = bot.db.create_issue(title, kind, detail.strip(), None, now, sid)
            bot.db.update_issue(iid, now, manual=1, created_by=author)
            if group:
                fid = bot.db.add_feedback(group_id=group, message_ids=[], reporter=author, kind=kind, title=title,
                                          detail=detail.strip() or title, severity=None,
                                          digest_date=now.strftime("%Y-%m-%d"), now=now, system_id=sid)
                bot.db.link_feedback(fid, iid)
            bot.db.add_issue_note(iid, author, "手動新增的問題", now)
            made.append(iid)
        if len(made) == 1 and not next:
            return back(f"/admin/issues/{made[0]}")
        return back(_safe_next(next) if next else "/admin/issues")

    @r.post("/issues/{iid}/manual")
    def issue_manual(request: Request, iid: int, action: str = Form("on"), group: str = Form("")):
        """把群組收集來的問題改為「手動新增」（從原本的單位移出）、改回群組提出，或改手動新增問題的提出單位。"""
        bot = get_bot()
        if not bot.db.issue(iid):
            raise HTTPException(404)
        author = unquote(request.cookies.get("fbot_author", "")) or "管理者"
        if action == "unit":
            if not pipeline.set_manual_unit(bot.db, iid, group, bot.now(), author):
                raise HTTPException(400, "只能修改手動新增的問題")
        elif action == "off":
            pipeline.unmake_manual(bot.db, iid, bot.now(), author)
        else:
            pipeline.make_manual(bot.db, iid, bot.now(), author)
        return back(f"/admin/issues/{iid}")

    def remember_author(resp, request: Request, author: str):
        """記住署名（cookie），下次不用再打。"""
        if author.strip():
            resp.set_cookie("fbot_author", quote(author.strip()[:40]), max_age=365 * 86400, httponly=True,
                            secure=_is_https(request, get_bot().s), samesite="lax", path="/admin")
        return resp

    def log_status(iid: int, before: str, action: str, note: str, author: str) -> None:
        """改狀態記一則協作備註：誰、從什麼改成什麼、為什麼。"""
        bot = get_bot()
        after = _stage_label(bot.db.issue(iid))
        if after == before and not note.strip():
            return
        text = f"🔄 狀態：{before} → {after}" + (f"\n{note.strip()[:2000]}" if note.strip() else "")
        bot.db.add_issue_note(iid, author.strip()[:40] or "（未署名）", text, bot.now())

    @r.post("/issues/bulk")
    def issues_bulk(request: Request, ids: list[int] = Form([]), action: str = Form(...), next: str = Form(""),
                    note: str = Form(""), author: str = Form("")):
        """問題頁勾選多個問題，一次標記「不處理」「處理中」或「已完成（不用公告）」，可附備註。"""
        bot = get_bot()
        for iid in ids:
            i = bot.db.issue(iid)
            if not i or i["status"] in CLOSED:
                continue
            before = _stage_label(i)
            if action == "wontfix":
                pipeline.resolve_issue(bot.db, iid, note.strip(), "", bot.now(), status="wontfix")
            elif action == "start" and i["status"] != "in_progress":
                bot.db.update_issue(iid, bot.now(), status="in_progress")
            elif action == "done":
                pipeline.finish_quietly(bot.db, iid, bot.now(), note.strip())
            log_status(iid, before, action, note, author)
        return remember_author(back(_keep_next(_safe_next(next), ids) if next else "/admin/issues"), request, author)

    @r.post("/issues/{iid}/status")
    def issue_status(request: Request, iid: int, action: str = Form(...), note: str = Form(""), next: str = Form(""),
                     author: str = Form("")):
        bot = get_bot()
        if not bot.db.issue(iid):
            raise HTTPException(404)
        i = bot.db.issue(iid)
        before = _stage_label(i)
        if action == "reopen":
            pipeline.reopen_issue(bot.db, iid, bot.now())
        elif action == "start":
            if i["status"] in ("resolved", "wontfix"):     # 從已完成／不處理改回處理中：先清掉結案資料
                pipeline.reopen_issue(bot.db, iid, bot.now())
            bot.db.update_issue(iid, bot.now(), status="in_progress")
        elif action == "wontfix":
            pipeline.resolve_issue(bot.db, iid, note.strip(), "", bot.now(), status="wontfix")
        elif action == "done":                            # 已完成、不用公告
            if i["status"] == "wontfix":
                pipeline.reopen_issue(bot.db, iid, bot.now())
            pipeline.finish_quietly(bot.db, iid, bot.now(), note.strip())
        elif action == "fixed" and i["status"] == "resolved":   # 已完成 → 改回待公告
            bot.db.update_issue(iid, bot.now(), announced_at=None)
        log_status(iid, before, action, note, author)
        return remember_author(back(_keep_next(_safe_next(next), [iid]) if next else f"/admin/issues/{iid}"),
                               request, author)

    # ------------------------------------------------------------ 公告
    @r.get("/announcements", response_class=HTMLResponse)
    def announcements(request: Request):
        bot = get_bot()
        db = bot.db
        pipeline.dedupe_drafts(db, bot.now())
        pipeline.backfill_marked(db, bot.systems, bot.now())     # 舊版標記已公告時沒留紀錄 → 補記
        board = issue_board(db, bot.systems, bot.now(), "fixed", "", "", "", "all")
        pending = [x for d in board["day_list"] for x in d["items"]]
        for x in pending:
            x["product"] = pipeline.issue_product(db, bot.systems, x)
        feats = pipeline.pending_features(db, bot.now())
        for f in feats:
            f["product"] = pipeline.feature_product(bot.systems, f)
        # 依系統／子系統排在一起，方便核對
        def order(x):
            ps = bot.systems.products(x.get("system_id"))
            return (bot.systems.name(x.get("system_id")), ps.index(x["product"]) if x["product"] in ps else 99)
        pending.sort(key=order)
        # 「歸屬」選單：每個系統一組，有子系統的再分子系統
        places = []
        for sid, name in bot.systems.options():
            short = re.sub(r"[（(].*$", "", name)
            ps = bot.systems.products(sid)
            places.append({"label": short, "opts": [(sid, f"{short}（不分子系統）" if ps else short)]
                           + [(f"{sid}|{p}", p) for p in ps]})
        return render(request, "announcements.html", rows=db.announcements()[:200], label=db.group_label,
                      pending=pending, features=feats, places=places)

    @r.post("/announcements/compose", response_class=HTMLResponse)
    async def announcements_compose(request: Request):
        """公告頁勾選多個待公告問題／新功能：依系統／子系統整理成一則公告，或直接整批標記已公告。"""
        bot = get_bot()
        form = await request.form()
        ids = [int(x) for x in form.getlist("ids") if str(x).isdigit()]
        features = [str(x) for x in form.getlist("features")]
        action = str(form.get("action") or "compose")
        products: dict[str, str] = {}
        now = bot.now()
        for iid in ids:                 # 頁面上選的「系統｜子系統」：記到問題上，下次不用再選
            i = bot.db.issue(iid)
            v = str(form.get(f"prod_{iid}") or "")
            if not i or not v:
                continue
            sid, _, prod = v.partition("|")
            if not bot.systems.valid(sid) or (prod and prod not in bot.systems.products(sid)):
                continue
            if sid != i.get("system_id"):                       # 系統判斷錯：改到正確的系統
                bot.db.update_issue(iid, now, system_id=sid)
                for f in bot.db.issue_feedback(iid):
                    bot.db.s.update("feedback", f["id"], {"system_id": sid})
            if (i.get("product") or "") != prod or sid != i.get("system_id"):
                bot.db.update_issue(iid, now, product=prod or None, product_set=1)
            products[f"i:{iid}"] = prod
        for k in features:
            v = str(form.get(f"fprod:{k}") or "")
            if v:
                products[f"f:{k}"] = v
        if not ids and not features:
            return back("/admin/announcements")
        if action == "mark":           # 公告頁直接標記：也留紀錄（附上當時整理出的公告文字）
            text = pipeline.compose_announcement(bot.db, bot.systems, ids, features, products)
            pipeline.record_marked(bot.db, bot.now(), text, ids, features, [],
                                   unquote(request.cookies.get("fbot_author", "")))
            pipeline.mark_announced(bot.db, ids, features, bot.now())
            return back("/admin/announcements")
        text = pipeline.compose_announcement(bot.db, bot.systems, ids, features, products)
        picked = set(pipeline.default_announce_groups(bot.db, ids, features))
        groups = [g for g in bot.db.groups(active_only=True) if not g.get("excluded") and not g.get("summary_only")]
        groups.sort(key=lambda g: (g["id"] not in picked, bot.db.group_label(g["id"])))
        return render(request, "announce_compose.html", text=text, ids=ids, features=features, picked=picked,
                      groups=groups, label=bot.db.group_label,
                      issues=[i for i in (bot.db.issue(x) for x in ids) if i],
                      feats=pipeline.pending_features_by_key(bot.db, features))

    @r.post("/announcements/send-batch")
    def announcements_send_batch(request: Request, text: str = Form(""), groups: list[str] = Form([]),
                                 ids: list[int] = Form([]), features: list[str] = Form([]), action: str = Form("send")):
        bot = get_bot()
        author = unquote(request.cookies.get("fbot_author", ""))
        valid = {g["id"] for g in bot.db.groups(active_only=True)}
        picked = [g for g in groups if g in valid]
        if action == "mark":
            if ids or features:
                pipeline.record_marked(bot.db, bot.now(), text.strip(), ids, features, picked, author)
                pipeline.mark_announced(bot.db, ids, features, bot.now())
        else:
            if not text.strip() or not picked:
                raise HTTPException(400, "請輸入公告內容並勾選至少一個群組")
            pipeline.send_combined(bot.db, bot.line, bot.now(), picked, text.strip(), ids, features, author)
        return back("/admin/announcements")

    @r.post("/announcements/{aid}/text")
    def announcement_text(aid: int, text: str = Form(...), next: str = Form("")):
        """手動修改還沒發送的公告文字。"""
        bot = get_bot()
        a = bot.db.announcement(aid)
        if not a or a["status"] not in ("draft", "failed") or not text.strip():
            raise HTTPException(400, "只能修改還沒發送的草稿")
        bot.db.s.update("announcements", aid, {"text": text.strip()})
        return back(_safe_next(next) if next else "/admin/announcements")

    @r.post("/announcements/{aid}/{action}")
    def announcement_action(aid: int, action: str, next: str = Form("")):
        bot = get_bot()
        if action == "approve":
            pipeline.send_announcements(bot.db, bot.line, bot.now(), [aid])
        elif action == "skip":
            bot.db.set_announcement_status(aid, "skipped", bot.now())
            pipeline.dedupe_drafts(bot.db, bot.now())
        elif action == "rewrite":
            pipeline.rewrite_announcement(bot.db, bot.llm, aid)
        elif action == "restore":
            a = bot.db.announcement(aid)
            if a and a["status"] == "skipped":
                bot.db.set_announcement_status(aid, "draft", bot.now())
        return back(_safe_next(next) if next else "/admin/announcements")

    # ------------------------------------------------------------ 報告
    @r.get("/reports")
    def reports():
        # 「報告」頁已移除；舊連結導到單位報表
        return back("/admin/unit-report")

    router = APIRouter()
    router.include_router(public)
    router.include_router(r)
    return router


def _keep_next(url: str, ids) -> str:
    """改完狀態回到問題列表時，帶上 keep=剛改的問題：就算不符合目前的篩選也照樣列出、不會不見。"""
    if not url.startswith("/admin/issues?") and url.split("#")[0] != "/admin/issues":
        return url
    base, _, frag = url.partition("#")
    path, _, query = base.partition("?")
    qs = [(k, v) for k, v in parse_qsl(query, keep_blank_values=True) if k != "keep"]
    old = [x for k, v in parse_qsl(query) if k == "keep" for x in v.split(",") if x.isdigit()]
    keep = list(dict.fromkeys(old + [str(i) for i in ids]))[-50:]
    return f"{path}?{urlencode(qs + [('keep', ','.join(keep))], safe=',')}" + (f"#{frag}" if frag else "")


def _safe_next(url: str) -> str:
    """登入後只能導回本站的後台頁面。"""
    return url if url.startswith("/admin") and not url.startswith("//") else "/admin"


async def login_redirect_handler(request: Request, exc: LoginRequired):
    return RedirectResponse(f"/admin/login?next={quote(exc.next_url)}" + ("&expired=1" if exc.expired else ""),
                            status_code=303)


# ====================================================================== 統計（在記憶體中計算；回饋與問題數量不大）


class Snapshot:
    """一次載入群組、回饋、問題，避免每個統計重複查資料庫。"""

    def __init__(self, db):
        self.groups = db.groups()
        self.feedback = db.all_feedback()
        self.issues = db.all_issues()
        self._issue_groups: dict[int, set[str]] = {}
        for f in self.feedback:
            if f.get("issue_id"):
                if f.get("group_id"):
                    self._issue_groups.setdefault(f["issue_id"], set()).add(f["group_id"])

    def issue_groups(self, iid: int) -> list[str]:
        return sorted(self._issue_groups.get(iid, set()))

    def issue_feedback(self, iid: int) -> list[dict]:
        if not hasattr(self, "_fb_by_issue"):
            self._fb_by_issue: dict[int, list[dict]] = {}
            for f in self.feedback:
                if f.get("issue_id"):
                    self._fb_by_issue.setdefault(f["issue_id"], []).append(f)
        return self._fb_by_issue.get(iid, [])


EVENT_KINDS = {"visit": "🚗 拜訪", "scheduled": "📌 已排事情"}


def calendar_month(db, now: datetime, month: str) -> dict:
    """行事曆月檢視：從星期一開始的週格子，每格是一天與當天的行程；另附當月清單。"""
    month = month if re.fullmatch(r"\d{4}-\d{2}", month or "") else now.strftime("%Y-%m")
    y, m = int(month[:4]), int(month[5:])
    if not 1 <= m <= 12:
        y, m, month = now.year, now.month, now.strftime("%Y-%m")
    first = date_cls(y, m, 1)
    nxt = date_cls(y + (m == 12), m % 12 + 1, 1)
    start = first - timedelta(days=first.weekday())
    end = nxt + timedelta(days=(7 - nxt.weekday()) % 7)
    events = db.events(start.isoformat(), end.isoformat())
    by_day: dict[str, list[dict]] = {}
    for e in events:
        by_day.setdefault(e["date"], []).append(e)
    today = now.strftime("%Y-%m-%d")
    weeks, d = [], start
    while d < end:
        week = []
        for _ in range(7):
            ds = d.isoformat()
            week.append({"date": ds, "day": d.day, "in_month": d.month == m, "today": ds == today,
                         "events": by_day.get(ds, [])})
            d += timedelta(days=1)
        weeks.append(week)
    prev = (first - timedelta(days=1)).strftime("%Y-%m")
    items = [dict(e, wd=_WEEKDAY[date_cls.fromisoformat(e["date"]).weekday()])
             for e in events if e["date"][:7] == month]
    return {"month": month, "label": f"{y} 年 {m} 月", "prev": prev, "next": nxt.strftime("%Y-%m"),
            "this": now.strftime("%Y-%m"), "today": today, "weeks": weeks, "items": items,
            "upcoming": sum(1 for e in items if e["date"] >= today and e["kind"] == "visit")}


class ReadCache:
    """唯讀頁面用的資料庫外殼：群組、問題、回饋從 Snapshot（一次載入）取，其他照常查資料庫。
    問題頁原本每個問題各查一次回饋與群組（80 個問題約 600 次查詢，正式環境要 4～5 秒）。"""

    def __init__(self, db, data: Snapshot):
        self._db, self._data = db, data
        self._groups = {g["id"]: g for g in data.groups}
        self._issues = {i["id"]: i for i in data.issues}
        self._fb: dict[int, list[dict]] = {}
        for f in sorted(data.feedback, key=lambda f: f["id"]):
            if f.get("issue_id"):
                self._fb.setdefault(f["issue_id"], []).append(f)

    def __getattr__(self, name):
        return getattr(self._db, name)

    def group(self, group_id: str) -> dict | None:
        return self._groups.get(group_id)

    def group_label(self, group_id: str) -> str:
        g = self._groups.get(group_id) if group_id else None
        if not g:
            return (group_id or "")[-6:]
        return g.get("company") or g.get("name") or group_id[-6:]

    def issue(self, issue_id) -> dict | None:
        return self._issues.get(int(issue_id)) if issue_id else None

    def issue_feedback(self, issue_id: int) -> list[dict]:
        return self._fb.get(int(issue_id), [])

    def issue_groups(self, issue_id: int) -> list[str]:
        return self._data.issue_groups(int(issue_id))


def group_stats(data: Snapshot, db, now: datetime) -> list[dict]:
    week = (now - timedelta(days=7)).isoformat()
    issue_status = {i["id"]: i["status"] for i in data.issues}
    out = []
    for g in sorted(data.groups, key=lambda g: (not g.get("active"), g.get("joined_at") or "")):
        fb = [f for f in data.feedback if f["group_id"] == g["id"]]
        my_issues = {f["issue_id"] for f in fb if f.get("issue_id")}
        kinds = {k: 0 for k in KIND_ZH}
        for f in fb:
            kinds[f["kind"]] = kinds.get(f["kind"], 0) + 1
        out.append(dict(
            g, label=g.get("company") or g.get("name") or g["id"][-6:],
            msgs=g.get("msg_count") or 0, msgs7=db.count_messages(since=week, group_id=g["id"]),
            last_msg=g.get("last_msg_at"), fb=len(fb), kinds=kinds,
            open_issues=sum(1 for i in my_issues if issue_status.get(i) not in CLOSED),
            resolved=sum(1 for i in my_issues if issue_status.get(i) == "resolved"),
        ))
    return out


def overview_tiles(data: Snapshot, db, now: datetime, group: str = "") -> dict:
    week = (now - timedelta(days=7)).isoformat()
    week_date = (now - timedelta(days=7)).strftime("%Y-%m-%d")
    open_issues = issue_list(data, db, "open", "", "", group)
    common = sum(1 for i in open_issues if i["n_groups"] >= 2)
    unannounced = 0
    for g in ([group] if group else [x["id"] for x in data.groups if x.get("active")]):
        done = db.announced_issue_ids(g)
        mine = {f["issue_id"] for f in data.feedback if f["group_id"] == g and f.get("issue_id")}
        unannounced += sum(1 for i in data.issues if i["id"] in mine and i["status"] == "resolved"
                           and not i.get("announced_at") and i["id"] not in done)
    fb = [f for f in data.feedback if not group or f["group_id"] == group]
    return {
        "groups": sum(1 for g in data.groups if g.get("active") and not g.get("excluded")),
        "msgs7": db.count_messages(since=week, group_id=group or None),
        "fb7": sum(1 for f in fb if f["digest_date"] >= week_date),
        "open": len(open_issues), "common": common, "single": len(open_issues) - common,
        "unannounced": unannounced,
        "pending_msgs": db.count_messages(group_id=group or None, unprocessed=True),
    }


def daily_feedback(data: Snapshot, db, now: datetime, days: int, group: str = "") -> list[dict]:
    start = (now - timedelta(days=days - 1)).date()
    counts = Counter(f["digest_date"] for f in data.feedback
                     if f["digest_date"] >= start.isoformat() and (not group or f["group_id"] == group))
    msgs = Counter(t[:10] for t in db.message_times(start.isoformat(), group or None))
    out = []
    for k in range(days):
        d = (start + timedelta(days=k)).isoformat()
        out.append({"date": d, "label": d[5:].replace("-", "/"), "n": counts.get(d, 0), "msgs": msgs.get(d, 0)})
    return out


def system_breakdown(data: Snapshot, systems, group: str = "") -> list[dict]:
    """各系統的回饋數與未完成問題數。"""
    fb = [f for f in data.feedback if not group or f["group_id"] == group]
    mine = {f["issue_id"] for f in fb if f.get("issue_id")}
    out = []
    for sid, name in systems.options() + [("unknown", "未分類")]:
        n_fb = sum(1 for f in fb if (f.get("system_id") or "unknown") == sid)
        issues = [i for i in data.issues if (i.get("system_id") or "unknown") == sid and (not group or i["id"] in mine)]
        open_n = sum(1 for i in issues if i["status"] not in CLOSED)
        common = sum(1 for i in issues if i["status"] not in CLOSED and len(data.issue_groups(i["id"])) >= 2)
        if sid == "unknown" and not n_fb and not issues:
            continue
        out.append({"id": sid, "name": name, "feedback": n_fb, "open": open_n, "common": common,
                    "resolved": sum(1 for i in issues if i["status"] == "resolved")})
    return out


def kind_breakdown(data: Snapshot, group: str = "") -> list[dict]:
    got = Counter(f["kind"] for f in data.feedback if not group or f["group_id"] == group)
    total = sum(got.values()) or 1
    return [{"kind": k, "label": v, "n": got.get(k, 0), "pct": round(got.get(k, 0) * 100 / total)}
            for k, v in KIND_ZH.items()]


def issue_list(data: Snapshot, db, status: str, kind: str, scope: str, group: str, system: str = "") -> list[dict]:
    rows = []
    for i in data.issues:
        if system and (i.get("system_id") or "unknown") != system:
            continue
        if status == "open":                    # 未完成（全部）
            if i["status"] in CLOSED:
                continue
        elif status == "status_open":           # 狀態剛好是「待處理」
            if i["status"] != "open":
                continue
        elif status in STATUS_ZH and i["status"] != status:
            continue
        if kind and i["kind"] != kind:
            continue
        gids = data.issue_groups(i["id"])
        if group and group not in gids:
            continue
        if scope == "common" and len(gids) < 2 or scope == "single" and len(gids) >= 2:
            continue
        fb = data.issue_feedback(i["id"])
        rows.append(dict(i, n_feedback=len(fb), n_groups=len(gids), groups=[db.group_label(g) for g in gids],
                         last_at=max(((f.get("asked_at") or f["digest_date"]) for f in fb), default="")))
    for r in rows:
        r["last_date"] = r["last_at"][:16].replace("T", " ") if len(r["last_at"]) > 10 else r["last_at"]
        # 狀態調整時間；舊資料沒有記錄時，用完成時間或建立時間推估
        r["status_at"] = (r.get("status_changed_at")
                          or (r.get("resolved_at") if r["status"] in ("resolved", "wontfix") else None)
                          or r.get("created_at") or "")
    # 最近回報的排在最前面（同時間時，新的問題在前）
    rows.sort(key=lambda i: (i["last_at"] or i.get("created_at") or "", i["id"]), reverse=True)
    return rows


def _mark_used(msgs: list[dict], feedback: list[dict]) -> None:
    used: dict[int, int] = {}
    for f in feedback:
        for m in json.loads(f["message_ids"]):
            used[m] = f["id"]
    for m in msgs:
        m["feedback_id"] = used.get(m["id"])


# ====================================================================== 單位報表


def _month_options(db, now: datetime) -> list[str]:
    """從最早加入的群組到這個月，新到舊。"""
    first = min((g.get("joined_at") or now.isoformat())[:7] for g in db.groups()) if db.groups() else now.strftime("%Y-%m")
    y, m = now.year, now.month
    out = []
    while f"{y:04d}-{m:02d}" >= first and len(out) < 60:
        out.append(f"{y:04d}-{m:02d}")
        y, m = (y - 1, 12) if m == 1 else (y, m - 1)
    return out


def _period(now: datetime, period: str, date: str) -> tuple[str, str, str, str]:
    """回傳 (period, key, 開始日, 結束日)；日期都是 YYYY-MM-DD，結束日不含。"""
    if period == "day":
        try:
            d = datetime.strptime(date, "%Y-%m-%d").date() if date else now.date()
        except ValueError:
            d = now.date()
        return "day", d.isoformat(), d.isoformat(), (d + timedelta(days=1)).isoformat()
    try:
        y, m = (int(x) for x in (date or now.strftime("%Y-%m"))[:7].split("-"))
        datetime(y, m, 1)
    except ValueError:
        y, m = now.year, now.month
    ny, nm = (y + 1, 1) if m == 12 else (y, m + 1)
    return "month", f"{y:04d}-{m:02d}", f"{y:04d}-{m:02d}-01", f"{ny:04d}-{nm:02d}-01"


MANUAL_UNIT = "_manual"


def build_unit_report(db, systems, now: datetime, period: str, date: str, group: str = "") -> dict:
    """各單位在某一天／某個月：詢問了哪些問題、解決了哪些問題。"""
    period, key, start, end = _period(now, period, date)
    issues = {i["id"]: i for i in db.all_issues()}

    def final(iid):  # 合併過的問題，追到最後的那一個
        seen = set()
        while iid in issues and issues[iid]["status"] == "merged" and iid not in seen:
            seen.add(iid)
            iid = issues[iid].get("merged_into")
        return issues.get(iid)

    feedback = db.all_feedback()
    units = []
    for g in db.groups():
        if group and g["id"] != group:
            continue
        mine = [f for f in feedback if f["group_id"] == g["id"]]
        asked = []
        for f in mine:
            d = (f.get("asked_at") or f["digest_date"])[:10]
            if start <= d < end:
                iss = final(f.get("issue_id")) if f.get("issue_id") else None
                asked.append({
                    "date": d, "issue_id": iss["id"] if iss else None, "system": systems.name(f.get("system_id")),
                    "kind": KIND_ZH.get(f["kind"], f["kind"]), "title": f["title"], "detail": f["detail"],
                    "reporter": f.get("reporter") or "", "status": STATUS_ZH.get(iss["status"], "") if iss else "",
                    "assignee": (iss or {}).get("assignee") or "",
                    "manual": not json.loads(f.get("message_ids") or "[]") and bool((iss or {}).get("manual")),
                })
        my_issue_ids = {final(f["issue_id"])["id"] for f in mine if f.get("issue_id") and final(f["issue_id"])}
        solved = []
        for iid in sorted(my_issue_ids):
            i = issues[iid]
            d = (i.get("resolved_at") or "")[:10]
            if i["status"] == "resolved" and start <= d < end:
                solved.append({"id": iid, "date": d, "system": systems.name(i.get("system_id")),
                               "kind": KIND_ZH.get(i["kind"], i["kind"]), "title": i["title"],
                               "note": i.get("resolution_note") or "", "where": i.get("resolution_location") or "",
                               "assignee": i.get("assignee") or ""})
        still_open = sum(1 for iid in my_issue_ids if issues[iid]["status"] not in CLOSED)
        excluded = bool(g.get("excluded"))
        collecting = bool(g.get("active")) and not excluded
        # 收集中的單位一律列（沒提問也列，才看得出「有訊息但沒整理出問題」）；不收集的放最後、標記不統計
        if asked or solved or group or excluded or collecting:
            msgs = db.count_messages_between(g["id"], start, end) if not excluded else 0
            pending = db.count_messages(group_id=g["id"], unprocessed=True) if msgs and not asked else 0
            units.append({"id": g["id"], "label": db.group_label(g["id"]), "asked": sorted(asked, key=lambda x: x["date"]),
                          "solved": solved, "open": still_open, "excluded": excluded, "msgs": msgs, "pending": pending})
    # 問題頁「➕ 新增問題」沒有指定單位的：另列一個「手動新增」
    if not group or group == MANUAL_UNIT:
        asked, solved = [], []
        for i in issues.values():
            if not i.get("manual") or i["status"] == "merged" or db.issue_groups(i["id"]):
                continue
            d = (i.get("created_at") or "")[:10]
            if start <= d < end:
                asked.append({"date": d, "issue_id": i["id"], "system": systems.name(i.get("system_id")),
                              "kind": KIND_ZH.get(i["kind"], i["kind"]), "title": i["title"], "detail": i.get("summary") or "",
                              "reporter": i.get("created_by") or "", "status": STATUS_ZH.get(i["status"], ""),
                              "assignee": i.get("assignee") or "", "manual": True})
            rd = (i.get("resolved_at") or "")[:10]
            if i["status"] == "resolved" and start <= rd < end:
                solved.append({"id": i["id"], "date": rd, "system": systems.name(i.get("system_id")),
                               "kind": KIND_ZH.get(i["kind"], i["kind"]), "title": i["title"],
                               "note": i.get("resolution_note") or "", "where": i.get("resolution_location") or "",
                               "assignee": i.get("assignee") or ""})
        still_open = sum(1 for i in issues.values() if i.get("manual") and i["status"] not in CLOSED
                         and not db.issue_groups(i["id"]))
        if asked or solved or group:
            units.append({"id": MANUAL_UNIT, "label": "手動新增（未指定單位）", "asked": sorted(asked, key=lambda x: x["date"]),
                          "solved": solved, "open": still_open, "excluded": False, "msgs": None, "pending": 0})
    units.sort(key=lambda u: (u["excluded"], -len(u["asked"]), u["label"]))
    counted = [u for u in units if not u["excluded"]]
    return {"period": period, "key": key, "start": start, "end": end, "units": units,
            "n_units": sum(1 for u in counted if u["asked"] or u["solved"]),
            "total_asked": sum(len(u["asked"]) for u in counted), "total_solved": sum(len(u["solved"]) for u in counted)}


# ====================================================================== 問題看板（以日期為主）

STAGES = {
    "all": "全部", "need": "需要處理", "todo": "待處理", "doing": "處理中", "fixed": "待公告",
    "announced": "已完成", "wontfix": "不處理",
}
_WEEKDAY = "一二三四五六日"


def _stage_label(i: dict | None) -> str:
    """協作備註用的狀態名稱（不查公告，所以已解決但沒整批標記的都算「待公告」）。"""
    st = (i or {}).get("status")
    if st == "wontfix":
        return STAGES["wontfix"]
    if st == "resolved":
        return STAGES["announced"] if i.get("announced_at") else STAGES["fixed"]
    return STAGES["doing"] if st == "in_progress" else STAGES["todo"]


def issue_board(db, systems, now: datetime, stage: str, kind: str, group: str, system: str, days: str,
                scope: str = "", keep: set[int] | None = None) -> dict:
    """問題依「最近回報日期」分組；每個問題算出目前在哪個階段（待處理→處理中→待公告→已完成）。
    keep：剛改過狀態的問題，就算不符合目前的階段篩選也照樣列出（標示新狀態），不會從畫面消失。"""
    stage = stage if stage in STAGES else "all"
    keep = keep or set()
    days = days if days in ("7", "30", "all") else "30"
    since = "" if days == "all" else (now - timedelta(days=int(days) - 1)).strftime("%Y-%m-%d")
    data = Snapshot(db)
    db = ReadCache(db, data)        # 每個問題的群組、回饋都從一次載入的資料取，不再逐筆查資料庫
    anns_by_issue: dict[int, list[dict]] = {}
    for a in db.announcements():
        for iid in json.loads(a["issue_ids"]):
            anns_by_issue.setdefault(iid, []).append(a)
    rows = issue_list(data, db, "all", kind, scope, group, system)
    counts = {k: 0 for k in STAGES}
    out = []
    for r in rows:
        if r["status"] == "merged":
            continue
        eligible = {g["id"] for g in pipeline.announcement_groups(db, r["id"])}
        anns = anns_by_issue.get(r["id"], [])
        r["drafts"] = [a for a in anns if a["status"] in ("draft", "failed") and a["group_id"] in eligible]
        handled = {a["group_id"] for a in anns if a["status"] in ("sent", "skipped", "marked")}
        r["sent_groups"] = [db.group_label(a["group_id"]) for a in anns if a["status"] == "sent"]
        if r["status"] == "wontfix":
            r["stage"] = "wontfix"
        elif r["status"] == "resolved":
            if r.get("announced_at"):                 # 公告頁整批標記「已公告」
                r["stage"] = "announced"
            elif r.get("manual") and not eligible:    # 手動新增、沒有相關群組：等公告頁整批公告
                r["stage"] = "fixed"
            else:
                r["stage"] = "announced" if eligible <= handled else "fixed"
        elif r["status"] == "in_progress":
            r["stage"] = "doing"
        else:
            r["stage"] = "todo"
        r["day"] = (r["last_at"] or r.get("created_at") or "")[:10]
        try:
            r["check"] = json.loads(r.get("code_check") or "null")
        except ValueError:
            r["check"] = None
        if since and r["day"] < since:
            continue
        counts[r["stage"]] += 1
        counts["all"] += 1
        if r["stage"] in ("todo", "doing", "fixed"):
            counts["need"] += 1
        if (stage == "all" or r["stage"] == stage or r["id"] in keep
                or (stage == "need" and r["stage"] in ("todo", "doing", "fixed"))):
            out.append(r)
    for r in out:
        r["brief"] = pipeline.fix_prompt(db, systems, r["id"]) if r["stage"] in ("todo", "doing") else ""
    by_day: dict[str, list[dict]] = {}
    for r in out:
        by_day.setdefault(r["day"], []).append(r)
    day_list = []
    for d in sorted(by_day, reverse=True):
        items = by_day[d]
        try:
            dt = datetime.strptime(d, "%Y-%m-%d")
            label = f"{dt.month}/{dt.day}（{_WEEKDAY[dt.weekday()]}）"
        except ValueError:
            label = d or "未知日期"
        day_list.append({"date": d, "label": label, "items": items,
                         "need": sum(1 for x in items if x["stage"] in ("todo", "doing", "fixed"))})
    return {"stage": stage, "days": days, "counts": counts, "day_list": day_list, "total": len(out),
            "groups": data.groups, "label": db.group_label}


# ====================================================================== 每日更新


def daily_board(db, systems, now: datetime, month: str, system: str) -> dict:
    """某個月每一天的更新紀錄（新到舊）；沒有執行比對的日子也列出來。"""
    today = now.strftime("%Y-%m-%d")
    month = month if re.match(r"^\d{4}-\d{2}$", month or "") else today[:7]
    start, end = db.month_range(month)
    rows = [d for d in db.dailies(start, end) if not system or d["system_id"] == system]
    by_day: dict[str, list[dict]] = {}
    for d in rows:
        by_day.setdefault(d["date"], []).append(d)
    days = []
    d = datetime.strptime(min(end, (now + timedelta(days=1)).strftime("%Y-%m-%d")), "%Y-%m-%d") - timedelta(days=1)
    first = datetime.strptime(start, "%Y-%m-%d")
    total = {"resolved": 0, "features": 0, "others": 0, "runs": 0}
    # 有設定 Bitbucket 程式庫的系統：那天有執行比對、卻沒有它的結果 → 標「沒有比對結果」（工具在這套失敗了）
    tracked = [sid for sid, _ in systems.options()
               if (not system or sid == system) and systems.get(sid) and systems.get(sid).repo]
    while d >= first:
        key = d.strftime("%Y-%m-%d")
        items = sorted(by_day.get(key, []), key=lambda x: systems.name(x["system_id"]))
        sums = {k: sum(len(x.get(k) or []) for x in items) for k in ("resolved", "partial", "features", "others")}
        for k in ("resolved", "features", "others"):
            total[k] += sums[k]
        total["runs"] += 1 if items else 0
        have = {x["system_id"] for x in items}
        missing = [sid for sid in tracked if sid not in have] if items else []
        days.append({"date": key, "label": f"{d.month}/{d.day}（{_WEEKDAY[d.weekday()]}）", "items": items, "missing": missing,
                     "ran": bool(items), "updated": sum(1 for x in items if not x.get("no_update")), **sums})
        d -= timedelta(days=1)
    return {"month": month, "days": days, "total": total}
