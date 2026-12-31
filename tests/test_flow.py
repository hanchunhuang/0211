"""端到端測試：用假的 LINE 與假的 Claude 跑完一整天的循環。"""
import base64
import hashlib
import hmac
import json
import re
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from feedbackbot import pipeline
from feedbackbot.admin import _keep_next
from feedbackbot.app import Bot, create_app
from feedbackbot.config import Settings
from feedbackbot.db import DB
from feedbackbot.line_api import split_text, verify_signature
import os
import subprocess
import uuid

from feedbackbot.llm import (Analysis, Assignment, Clustering, CommitMatch, CommitMatching, Evaluation,
                             EvaluationReport, Extraction, ExtractedFeedback, NewIssue)
from feedbackbot.repo import CodeRepo

TZ = ZoneInfo("Asia/Taipei")
SECRET = "test-secret"
ADMIN = "Uadmin"
GA, GB = "Cgroup_aaaaaaaa", "Cgroup_bbbbbbbb"


class FakeLine:
    def __init__(self):
        self.pushes, self.replies = [], []

    def reply(self, token, text): self.replies.append(text)
    def push(self, to, text): self.pushes.append((to, text))
    def group_name(self, gid): return {GA: "甲公司-系統群", GB: "乙公司-系統群"}[gid]
    def member_name(self, gid, uid): return {"U1": "小王", "U2": "阿美", "U3": "老李"}.get(uid)
    def download_content(self, mid, dest): return None


class FakeLLM:
    RULES = [("匯出", "bug", "匯出缺出貨日期"), ("庫存", "feature", "低庫存提醒")]

    def extract(self, company, transcript, images, systems_catalog=""):
        self.transcripts.append(transcript)
        self.catalogs.append(systems_catalog)
        ids = re.findall(r"^- (\w+)：", systems_catalog, re.M)
        guess = ids[0] if ids else "unknown"
        items = []
        for line in transcript.splitlines():
            m = re.match(r"#(\d+) \[[^\]]+\] (\S+?)(?:（[^）]*）)?: (.*)", line)
            for kw, kind, title in self.RULES:
                if m and kw in m.group(3):
                    sys_id = self.system_for.get(kw, guess)
                    items.append(ExtractedFeedback(message_ids=[int(m.group(1))], reporter=m.group(2), kind=kind,
                                                   title=title, detail=m.group(3), severity="medium", system=sys_id))
        return Extraction(items=items)

    def cluster(self, open_issues, new_feedback):
        assignments, new, keys = [], [], {}
        for f in new_feedback:
            existing = next((i["id"] for i in open_issues if i["title"] == f["title"]), 0)
            if existing:
                assignments.append(Assignment(feedback_id=f["feedback_id"], issue_id=existing, new_issue_key=""))
                continue
            if f["title"] not in keys:
                keys[f["title"]] = f"N{len(keys) + 1}"
                new.append(NewIssue(key=keys[f["title"]], title=f["title"], kind=f["kind"],
                                    summary=f["detail"], module="訂單管理"))
            assignments.append(Assignment(feedback_id=f["feedback_id"], issue_id=0, new_issue_key=keys[f["title"]]))
        return Clustering(assignments=assignments, new_issues=new)

    def __init__(self):
        self.transcripts = []
        self.catalogs = []
        self.system_for = {}          # 關鍵字 → 指定的系統代號（測試多系統用）
        self.analyzed = []            # (issue 標題, 系統, 有沒有程式庫)
        self.analyze_had_repo = None

    def analyze(self, issue, feedback, system_context, repo=None, knowledge_file=None):
        self.analyze_had_repo = repo is not None
        self.analyzed.append((issue["title"], issue.get("system"), repo is not None))
        return Analysis(understanding="u", root_cause="匯出欄位未包含", proposed_changes=["加欄位"],
                        affected_area="訂單匯出", effort="S", priority="P1", risks=[], questions_to_confirm=[],
                        acceptance_checks=["匯出後有出貨日期"], files_to_change=[], user_path="訂單管理 → 匯出")

    def match_commits(self, open_issues, commits, system_context, repo=None, knowledge_file=None):
        matches = []
        for c in commits:
            for i in open_issues:
                if "出貨日期" in c["subject"] and i["title"] == "匯出缺出貨日期":
                    matches.append(CommitMatch(issue_id=i["id"], commit_hashes=[c["hash"]], how_fixed="匯出加上出貨日期",
                                               where="訂單管理 → 匯出 Excel", confidence="high", reason="r"))
                if "庫存" in c["subject"] and i["title"] == "低庫存提醒":
                    matches.append(CommitMatch(issue_id=i["id"], commit_hashes=[c["hash"]], how_fixed="x",
                                               where="y", confidence="medium", reason="只做了一部分"))
        return CommitMatching(matches=matches)

    def evaluate(self, resolved):
        return EvaluationReport(overview="整體良好", evaluations=[
            Evaluation(issue_id=r["issue_id"], addresses_feedback="yes", comment="ok") for r in resolved],
            follow_ups=[])

    def summarize_system(self, system_name, changes_md, open_issues):
        return f"### {system_name} 現況\n- 修改回報 {changes_md.count('## #')} 份"

    def announcement(self, company, items):
        return f"{company} 您好：" + "；".join(f"{i['problem']} 已修正（{i['where']}）" for i in items)


def sign(body: bytes) -> str:
    return base64.b64encode(hmac.new(SECRET.encode(), body, hashlib.sha256).digest()).decode()


def _make_db():
    if not os.getenv("FIRESTORE_EMULATOR_HOST"):
        pytest.fail("測試要用 Firestore 模擬器：先啟動模擬器，再設定 FIRESTORE_EMULATOR_HOST=127.0.0.1:8085")
    from feedbackbot.store import FirestoreStore
    return DB(FirestoreStore("demo-test", prefix=f"t{uuid.uuid4().hex[:8]}_"))


@pytest.fixture
def env(tmp_path):
    s = Settings()
    s.line_channel_secret = SECRET
    s.admin_user_ids = [ADMIN]
    s.data_dir = tmp_path / "data"
    s.system_context_file = tmp_path / "none.md"
    s.auto_push = False
    s.staff_user_ids = ["Ustaff"]
    s.systems_file = str(tmp_path / "no-systems.json")   # 預設單一系統；多系統另有測試
    s.repo_auto_update = False
    s.auto_analyze = True   # 原本的測試假設自動分析；手動分析另有測試
    s.code_analysis = True  # 原本的測試假設會讀程式碼；手動模式另有測試
    s.evaluation_report = True
    line = FakeLine()
    bot = Bot(settings=s, db=_make_db(), line=line, llm=FakeLLM())
    # 測試資料大多在 2026-11 下旬：固定「現在」，避免真實日期往後走，問題頁「最近 30 天」就看不到這些資料
    bot.now = lambda: datetime(2026, 11, 25, 12, 0, tzinfo=TZ)
    client = TestClient(create_app(bot, start_scheduler=False))
    return bot, line, client


_n = [0]


def issue_by_title(bot, title):
    return next(i for i in bot.db.all_issues() if i["title"] == title)


def post(client, *events):
    body = json.dumps({"events": list(events)}).encode()
    r = client.post("/callback", content=body, headers={"x-line-signature": sign(body)})
    assert r.status_code == 200


def text_ev(src, uid, text, ts=datetime(2026, 11, 21, 10, 0, tzinfo=TZ)):
    _n[0] += 1
    source = {"type": "user", "userId": uid} if src is None else {"type": "group", "groupId": src, "userId": uid}
    return {"type": "message", "replyToken": "r", "timestamp": int(ts.timestamp() * 1000), "source": source,
            "message": {"type": "text", "id": f"m{_n[0]}", "text": text}}


def test_signature(env):
    _, _, client = env
    r = client.post("/callback", content=b"{}", headers={"x-line-signature": "bad"})
    assert r.status_code == 400
    assert verify_signature(SECRET, b"x", sign(b"x"))


def test_split_text():
    parts = split_text("a\n" * 4000, limit=1000)
    assert all(len(p) <= 1000 for p in parts) and "".join(parts).count("a") == 4000


def test_full_daily_cycle(env):
    bot, line, client = env
    ts = int(datetime(2026, 11, 21, 9, 0, tzinfo=TZ).timestamp() * 1000)
    post(client, {"type": "join", "timestamp": ts, "source": {"type": "group", "groupId": GA}},
         {"type": "join", "timestamp": ts, "source": {"type": "group", "groupId": GB}})
    post(client,
         text_ev(GA, "U1", "訂單匯出 Excel 沒有出貨日期，很不方便"),
         text_ev(GA, "U1", "大家中午吃什麼？"),
         text_ev(GA, "U3", "可以加庫存不足提醒嗎"),
         text_ev(GB, "U2", "匯出報表少了出貨日"),
         text_ev(GA, "Ustaff", "這個我們確認一下"),
         text_ev(GA, ADMIN, "/center 甲公司"))  # 管理者指令不會被收進回饋
    assert bot.db.group_label(GA) == "甲公司"
    assert bot.db.count_messages() == 5

    # ---- 晚上：整理 ----
    res = pipeline.digest(bot.db, bot.llm, bot.s, datetime(2026, 11, 21, 23, 30, tzinfo=TZ))
    assert res.new_feedback == 3
    assert any("（客服）" in t for t in bot.llm.transcripts)
    report = bot.db.report(res.report_name)["content"]
    common = report.split("### 共同問題")[1].split("### 單一單位問題")[0]
    single = report.split("### 單一單位問題")[1].split("## 待處理清單")[0]
    assert "匯出缺出貨日期" in common and "甲公司" in common and "乙公司" in common
    assert "低庫存提醒" in single
    assert "大家中午吃什麼" not in report
    export_issue = issue_by_title(bot, "匯出缺出貨日期")["id"]

    # 隔天又有人回報同一問題 → 歸入既有問題，不新增
    post(client, text_ev(GB, "U2", "匯出還是沒有出貨日期喔", ts=datetime(2026, 11, 22, 10, 0, tzinfo=TZ)))
    pipeline.digest(bot.db, bot.llm, bot.s, datetime(2026, 11, 22, 23, 30, tzinfo=TZ))
    assert len(bot.db.all_issues()) == 2

    # ---- 開發者改完：私訊機器人標記 ----
    post(client, text_ev(None, ADMIN, f"/resolve {export_issue} 匯出檔新增出貨日期欄位 | 訂單管理 > 匯出 Excel"))
    assert "已標記完成" in line.replies[-1]

    # ---- 隔天早上：評估 + 公告草稿 ----
    ann = pipeline.prepare_announcements(bot.db, bot.llm, bot.s, datetime(2026, 11, 23, 9, 0, tzinfo=TZ))
    assert len(ann.draft_ids) == 2  # 甲、乙都反映過
    assert "訂單管理 > 匯出 Excel" in bot.db.report(ann.evaluation_name)["content"]
    assert not line.pushes or all(to == ADMIN for to, _ in line.pushes)  # 尚未推播到群組

    post(client, text_ev(None, ADMIN, "/approve"))
    group_pushes = [to for to, _ in line.pushes if to in (GA, GB)]
    assert sorted(group_pushes) == [GA, GB]

    # 已公告過不會重複
    ann2 = pipeline.prepare_announcements(bot.db, bot.llm, bot.s, datetime(2026, 11, 24, 9, 0, tzinfo=TZ))
    assert ann2.draft_ids == []


def test_non_admin_dm_gets_notice(env):
    _, line, client = env
    post(client, text_ev(None, "U1", "/issues"))
    assert "僅供管理者使用" in line.replies[-1] and "沒有未完成" not in line.replies[-1]
    post(client, text_ev(None, "U1", "/whoami"))
    assert "U1" in line.replies[-1]


def _git(repo, *args):
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


@pytest.fixture
def code_repo(tmp_path):
    path = tmp_path / "system"
    path.mkdir()
    _git(path, "init", "-q", "-b", "master")
    _git(path, "config", "user.email", "t@example.com")
    _git(path, "config", "user.name", "t")
    (path / "a.php").write_text("<?php // 訂單匯出\n", encoding="utf-8")
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "feat: 初始")
    return CodeRepo(path)


def test_repo_tools(code_repo):
    assert "a.php:1" in code_repo.search("訂單匯出")
    assert "（檔案不存在或不在專案內）" == code_repo.read("../../etc/passwd")
    (code_repo.path / "b.php").write_text("x\n")
    _git(code_repo.path, "add", "-A")
    _git(code_repo.path, "commit", "-q", "-m", "fix: 第二個", "-m", "說明內文")
    cs = code_repo.commits_since(None)
    assert [c.subject for c in cs] == ["feat: 初始", "fix: 第二個"]
    assert cs[-1].files == ["b.php"] and cs[-1].body == "說明內文"
    assert [c.subject for c in code_repo.commits_since(cs[0].hash)] == ["fix: 第二個"]


def test_commit_sync_resolves_issues(env, code_repo):
    bot, line, client = env
    bot.repo = code_repo
    post(client, text_ev(GA, "U1", "訂單匯出沒有出貨日期"), text_ev(GA, "U3", "希望有庫存提醒"))
    pipeline.digest(bot.db, bot.llm, bot.s, datetime(2026, 11, 21, 23, 30, tzinfo=TZ), repo=code_repo)
    assert bot.llm.analyze_had_repo is True
    # 第一次同步：只記錄基準（初始 commit 不配對到問題）
    pipeline.sync_commits(bot.db, bot.llm, bot.s, code_repo, datetime(2026, 11, 22, 8, 0, tzinfo=TZ))
    (code_repo.path / "a.php").write_text("<?php // 訂單匯出 出貨日期\n", encoding="utf-8")
    _git(code_repo.path, "commit", "-qam", "fix: 訂單匯出加入出貨日期欄位")
    (code_repo.path / "c.php").write_text("x")
    _git(code_repo.path, "add", "-A")
    _git(code_repo.path, "commit", "-qm", "feat: 庫存頁面調整")
    res = pipeline.sync_commits(bot.db, bot.llm, bot.s, code_repo, datetime(2026, 11, 23, 8, 0, tzinfo=TZ))
    assert res.commits == 2
    export = issue_by_title(bot, "匯出缺出貨日期")
    stock = issue_by_title(bot, "低庫存提醒")
    assert export["status"] == "resolved" and export["auto_resolved"] == 1
    assert export["resolution_location"] == "訂單管理 → 匯出 Excel"
    assert stock["status"] != "resolved" and any(f"/resolve {stock['id']}" in t for t in res.suggestions)
    # 再跑一次不會重複處理
    assert pipeline.sync_commits(bot.db, bot.llm, bot.s, code_repo).commits == 0
    # 配錯可以 /reopen
    post(client, text_ev(None, ADMIN, f"/reopen {export['id']}"))
    assert bot.db.issue(export["id"])["status"] == "analyzed"


def test_admin_web(env):
    bot, line, client = env
    ts = int(datetime(2026, 11, 21, 9, 0, tzinfo=TZ).timestamp() * 1000)
    post(client, {"type": "join", "timestamp": ts, "source": {"type": "group", "groupId": GA}},
         {"type": "join", "timestamp": ts, "source": {"type": "group", "groupId": GB}})
    post(client, text_ev(GA, "U1", "訂單匯出沒有出貨日期 <script>alert(1)</script>"),
         text_ev(GB, "U2", "匯出少了出貨日"), text_ev(GA, "U3", "希望有庫存提醒"))
    pipeline.digest(bot.db, bot.llm, bot.s, datetime(2026, 11, 21, 23, 30, tzinfo=TZ))

    # 沒設密碼 → 後台關閉；設了密碼 → 需要登入
    assert client.get("/admin/login").status_code == 503
    bot.s.admin_web_password = "pw"
    r = client.get("/admin/issues?status=all", follow_redirects=False)
    assert r.status_code == 303 and "/admin/login?next=" in r.headers["location"]
    assert client.post("/admin/issues/1/resolve", data={"note": "x"}).status_code == 401
    origin = {"origin": "http://testserver"}
    r = client.post("/admin/login", data={"password": "wrong"}, headers=origin, follow_redirects=False)
    assert "error=1" in r.headers["location"]
    assert client.post("/admin/login", data={"password": "pw"}, follow_redirects=False).status_code == 403  # 沒有來源
    r = client.post("/admin/login", data={"password": "pw", "next": "//evil.example"}, headers=origin,
                    follow_redirects=False)
    assert r.headers["location"] == "/admin" and "__session" in r.cookies

    r = client.get("/admin")
    assert r.status_code == 200 and "甲公司-系統群" in r.text and "每日新回饋" in r.text
    r = client.get(f"/admin?group={GA}&days=30")
    assert r.status_code == 200

    r = client.get(f"/admin/groups/{GA}")
    assert r.status_code == 200 and "匯出缺出貨日期" in r.text and "共同（2 家）" in r.text
    assert "<script>alert(1)</script>" not in r.text and "&lt;script&gt;" in r.text  # 群組訊息會被跳脫

    r = client.get("/admin/issues?scope=common")
    assert "匯出缺出貨日期" in r.text and "低庫存提醒" not in r.text
    iid = issue_by_title(bot, "匯出缺出貨日期")["id"]
    r = client.get(f"/admin/issues/{iid}")
    assert r.status_code == 200 and "乙公司-系統群" in r.text and "訂單管理 → 匯出" in r.text

    r = client.get("/admin/messages?q=庫存")
    assert "希望有庫存提醒" in r.text and "訂單匯出" not in r.text

    # 跨站表單會被擋；同源才可以
    assert client.post(f"/admin/issues/{iid}/resolve", data={"note": "x"}).status_code == 403
    r = client.post(f"/admin/issues/{iid}/resolve", data={"note": "匯出加上出貨日期", "location": "訂單管理 → 匯出"},
                    headers={"origin": "http://testserver"}, follow_redirects=False)
    assert r.status_code == 303 and bot.db.issue(iid)["status"] == "resolved"

    # 公告：從網頁發送
    pipeline.prepare_announcements(bot.db, bot.llm, bot.s, datetime(2026, 11, 22, 9, 0, tzinfo=TZ))
    r = client.get("/admin/announcements")
    assert "發送到群組" in r.text
    aid = bot.db.drafts()[0]["id"]
    client.post(f"/admin/announcements/{aid}/approve", headers={"origin": "http://testserver"})
    assert any(to in (GA, GB) for to, _ in line.pushes)
    r = client.get("/admin/reports", follow_redirects=False)        # 「報告」頁已移除 → 導到單位報表
    assert r.status_code == 303 and r.headers["location"] == "/admin/unit-report"
    assert "/admin/reports" not in client.get("/admin").text
    assert client.get("/admin/images/1").status_code == 404


def test_task_endpoints(env):
    bot, line, client = env
    assert client.post("/tasks/digest").status_code == 403  # 沒設 TASK_TOKEN 一律拒絕
    bot.s.task_token = "tok"
    assert client.post("/tasks/digest", headers={"x-task-token": "bad"}).status_code == 403
    assert client.post("/tasks/nope", headers={"x-task-token": "tok"}).status_code == 404
    post(client, text_ev(GA, "U1", "訂單匯出沒有出貨日期"))
    r = client.post("/tasks/digest", headers={"x-task-token": "tok"})
    assert r.status_code == 200 and "回饋日報" in r.json()["summary"]
    assert r.headers["cache-control"] == "private, no-store"
    assert bot.db.report_names()


def test_admin_behind_firebase_hosting(env):
    """經過 Firebase Hosting 轉送時，Origin 是對外網域、Host 是 Cloud Run 網址。"""
    bot, line, client = env
    bot.s.admin_web_password = "pw"
    hosting = {"origin": "https://feedback.example.com", "x-forwarded-host": "feedback.example.com",
               "x-forwarded-proto": "https"}
    r = client.post("/admin/login", data={"password": "pw"}, headers=hosting, follow_redirects=False)
    assert r.status_code == 303 and "secure" in r.headers["set-cookie"].lower()
    assert "httponly" in r.headers["set-cookie"].lower() and "samesite=lax" in r.headers["set-cookie"].lower()
    other = {"origin": "https://evil.example"}
    assert client.post("/admin/login", data={"password": "pw"}, headers=other).status_code == 403


def test_line_api_failures_do_not_lose_messages(env):
    bot, line, client = env

    def boom(*a, **k):
        raise RuntimeError("LINE 暫時連不上")

    line.group_name = boom
    line.download_content = boom
    ts = int(datetime(2026, 11, 21, 9, 0, tzinfo=TZ).timestamp() * 1000)
    post(client, {"type": "join", "timestamp": ts, "source": {"type": "group", "groupId": GA}})
    img = text_ev(GA, "U1", "")
    img["message"] = {"type": "image", "id": "img1"}
    post(client, img)
    assert bot.db.group(GA) is not None
    m = bot.db.messages_page(GA)[0][0]
    assert m["kind"] == "image" and m["image_ref"] is None


def test_units_page(env):
    bot, line, client = env
    ts = int(datetime(2026, 11, 21, 9, 0, tzinfo=TZ).timestamp() * 1000)
    post(client, {"type": "join", "timestamp": ts, "source": {"type": "group", "groupId": GA}},
         {"type": "join", "timestamp": ts, "source": {"type": "group", "groupId": GB}})
    line.bot_info = lambda: {"displayName": "福氣工程師 David", "basicId": "@abc"}
    bot.s.admin_web_password = "pw"
    client.post("/admin/login", data={"password": "pw"}, headers={"origin": "http://testserver"})
    r = client.get("/admin/units")
    assert "福氣工程師 David" in r.text and "2</div><div class=\"k\">未設定中心名稱" in r.text
    client.post(f"/admin/groups/{GA}/center", data={"center": "椰子園"}, headers={"origin": "http://testserver"})
    assert bot.db.group(GA)["center_set"] is True
    post(client, {"type": "leave", "timestamp": ts, "source": {"type": "group", "groupId": GB}})
    r = client.get("/admin/units")
    assert "已離開的群組" in r.text and "椰子園" in r.text
    assert "1</div><div class=\"k\">收集中的單位" in r.text
    assert any("開始收集" in t for _, t in line.pushes)


def test_group_system_accounts(env):
    """單位頁可以填各系統的帳號密碼：存在獨立集合、單位列表只顯示帳號、空白列＝刪除。"""
    bot, line, client = env
    ts = int(datetime(2026, 11, 21, 9, 0, tzinfo=TZ).timestamp() * 1000)
    post(client, {"type": "join", "timestamp": ts, "source": {"type": "group", "groupId": GA}})
    sid = bot.systems.ids()[0]
    bot.db.set_group_systems(GA, [sid])
    bot.s.admin_web_password = "pw"
    h = {"origin": "http://testserver"}
    client.post("/admin/login", data={"password": "pw"}, headers=h)
    r = client.get(f"/admin/groups/{GA}")
    assert "系統帳號密碼" in r.text and f'<option value="{sid}" selected' in r.text
    assert "＋ 填寫" in client.get("/admin/units").text
    r = client.post(f"/admin/groups/{GA}/accounts", headers=h, follow_redirects=False, data={
        "acc_sys": [sid, "no-such", sid], "acc_user": ["center01", "x", ""], "acc_pw": ["S3cret!", "y", ""],
        "acc_note": ["主管帳號", "", ""]})
    assert r.status_code == 303 and r.headers["location"].endswith("#accounts")
    accs = bot.db.group_accounts(GA)
    assert accs == [{"system_id": sid, "account": "center01", "password": "S3cret!", "note": "主管帳號"},
                    {"system_id": "", "account": "x", "password": "y", "note": ""}]
    assert "password" not in bot.db.group(GA) and "S3cret" not in json.dumps(bot.db.group(GA), ensure_ascii=False)
    units = client.get("/admin/units").text
    assert "center01" in units and "S3cret!" in units and "主管帳號" in units   # 列表直接看得到帳號密碼備註
    assert '<dialog class="acc"' in units and 'name="next" value="/admin/units"' in units
    # 在單位列表直接編輯：存完回到單位列表；備註裡的網址變成連結、其他內容要跳脫
    r = client.post(f"/admin/groups/{GA}/accounts", headers=h, follow_redirects=False, data={
        "next": "/admin/units", "acc_sys": [sid, ""], "acc_user": ["center01", "x"], "acc_pw": ["S3cret!", "y"],
        "acc_note": ["主管帳號 https://care.example.com/login?a=1 <b>", ""]})
    assert r.headers["location"] == "/admin/units"
    units = client.get("/admin/units").text
    assert '<a href="https://care.example.com/login?a=1" target="_blank"' in units and "&lt;b&gt;" in units
    r = client.post(f"/admin/groups/{GA}/accounts", headers=h, follow_redirects=False, data={
        "next": "https://evil.example.com", "acc_user": ["center01"], "acc_pw": ["S3cret!"], "acc_sys": [sid],
        "acc_note": ["主管帳號"]})
    assert r.headers["location"] == "/admin"
    assert 'value="S3cret!"' in client.get(f"/admin/groups/{GA}").text
    client.post(f"/admin/groups/{GA}/accounts", headers=h, data={
        "acc_sys": [sid, ""], "acc_user": ["center01", ""], "acc_pw": ["S3cret!", ""], "acc_note": ["", ""]})
    assert [a["account"] for a in bot.db.group_accounts(GA)] == ["center01"]
    assert client.post("/admin/groups/nope/accounts", headers=h, data={"acc_user": ["a"]}).status_code == 404


def test_multiple_systems(env, tmp_path):
    """回饋依系統分類：只在同系統內合併、用該系統的程式碼分析、改系統後重新分析、各系統分別配對 commit。"""
    from feedbackbot.systems import Systems
    bot, line, client = env
    repos = {}
    for sid in ("daycare", "pharma"):
        p = tmp_path / sid
        p.mkdir()
        _git(p, "init", "-q", "-b", "master")
        _git(p, "config", "user.email", "t@example.com")
        _git(p, "config", "user.name", "t")
        (p / "README.md").write_text(f"# {sid}\n", encoding="utf-8")
        _git(p, "add", "-A")
        _git(p, "commit", "-q", "-m", "feat: 初始")
        repos[sid] = p
    (tmp_path / "systems.json").write_text(json.dumps([
        {"id": "daycare", "name": "日照系統", "description": "長照", "path": str(repos["daycare"])},
        {"id": "pharma", "name": "藥師雜誌", "description": "雜誌", "path": str(repos["pharma"])},
        {"id": "hcare", "name": "Hcare", "repo": "someone/hcare"},       # 沒有權杖：不查程式碼
    ], ensure_ascii=False), encoding="utf-8")
    bot.s.systems_file = str(tmp_path / "systems.json")
    bot.systems = Systems.from_settings(bot.s)
    assert bot.systems.repo("hcare") is None

    ts = int(datetime(2026, 11, 21, 9, 0, tzinfo=TZ).timestamp() * 1000)
    post(client, {"type": "join", "timestamp": ts, "source": {"type": "group", "groupId": GA}},
         {"type": "join", "timestamp": ts, "source": {"type": "group", "groupId": GB}})
    bot.db.set_group_systems(GA, ["daycare"])          # 甲只用日照系統
    bot.llm.system_for = {"匯出": "daycare", "庫存": "pharma"}
    post(client, text_ev(GA, "U1", "訂單匯出沒有出貨日期"), text_ev(GB, "U2", "匯出少了出貨日"),
         text_ev(GB, "U3", "可以加庫存提醒嗎"))
    res = pipeline.digest(bot.db, bot.llm, bot.s, datetime(2026, 11, 21, 23, 30, tzinfo=TZ), systems=bot.systems)
    assert "- daycare：日照系統" in bot.llm.catalogs[0] and "pharma" not in bot.llm.catalogs[0]  # 甲只給日照
    export, stock = issue_by_title(bot, "匯出缺出貨日期"), issue_by_title(bot, "低庫存提醒")
    assert export["system_id"] == "daycare" and stock["system_id"] == "pharma"
    assert len(bot.db.issue_groups(export["id"])) == 2                     # 同系統、跨單位 → 共同問題
    assert ("低庫存提醒", "藥師雜誌", True) in bot.llm.analyzed            # 用藥師雜誌的程式碼分析
    report = bot.db.report(res.report_name)["content"]
    assert "## 日照系統" in report and "## 藥師雜誌" in report

    # AI 判斷錯 → 改系統：清掉分析，下次整理用新系統重新分析
    post(client, text_ev(None, ADMIN, f"/system {stock['id']} hcare"))
    assert "Hcare" in line.replies[-1]
    assert bot.db.issue(stock["id"])["analysis"] is None
    pipeline.digest(bot.db, bot.llm, bot.s, datetime(2026, 11, 22, 23, 30, tzinfo=TZ), systems=bot.systems)
    assert bot.llm.analyzed[-1] == ("低庫存提醒", "Hcare", False)        # Hcare 沒權杖：不查程式碼
    assert bot.db.issue(stock["id"])["status"] == "analyzed"

    # commit 配對：各系統分別讀取，只配對該系統的問題
    pipeline.sync_commits(bot.db, bot.llm, bot.s, systems=bot.systems)
    (repos["daycare"] / "a.php").write_text("x")
    _git(repos["daycare"], "add", "-A")
    _git(repos["daycare"], "commit", "-qm", "fix: 訂單匯出加入出貨日期")
    sync = pipeline.sync_commits(bot.db, bot.llm, bot.s, systems=bot.systems)
    assert sync.commits == 1 and sync.resolved == [export["id"]]
    assert "Hcare" in sync.admin_summary  # 讀不到程式碼的系統會提示

    # 後台：依系統篩選、各系統統計、改系統
    bot.s.admin_web_password = "pw"
    origin = {"origin": "http://testserver"}
    client.post("/admin/login", data={"password": "pw"}, headers=origin)
    r = client.get("/admin/issues?status=all&system=hcare")
    assert "低庫存提醒" in r.text and "匯出缺出貨日期" not in r.text
    assert "各系統" in client.get("/admin").text
    client.post(f"/admin/issues/{stock['id']}/system", data={"system": "pharma"}, headers=origin)
    assert bot.db.issue(stock["id"])["system_id"] == "pharma"
    client.post(f"/admin/groups/{GB}/systems", data={"systems": ["pharma", "nope"]}, headers=origin)
    assert bot.db.group(GB)["systems"] == ["pharma"]


def test_direct_message_feedback(env):
    """私訊時一定有回應：非管理者會被告知、管理者打錯會提示，全形斜線也能用。"""
    bot, line, client = env
    post(client, text_ev(None, "Ustranger", "/sync"))
    assert "僅供管理者使用" in line.replies[-1]
    post(client, text_ev(None, ADMIN, "早安"))
    assert "/help" in line.replies[-1]
    post(client, text_ev(None, ADMIN, " ／issues "))
    assert "沒有未完成的問題" in line.replies[-1]


def test_long_command_runs_through_task_endpoint(env, monkeypatch):
    """在 Cloud Run 上，/sync 等長時間指令改呼叫自己的 /tasks/*，避免機器中途被關掉。"""
    import feedbackbot.app as appmod
    bot, line, client = env
    bot.s.task_token = "tok"
    bot.self_url = "https://feedbackbot-x.a.run.app"
    called = []

    def fake_post(url, headers=None, timeout=None, **kw):
        called.append(url)
        job = url.rsplit("/", 1)[1]
        return client.post(f"/tasks/{job}", headers=headers)

    monkeypatch.setattr(appmod.httpx, "post", fake_post)
    monkeypatch.setattr(appmod, "_spawn", lambda fn, *args: fn(*args))
    post(client, text_ev(None, ADMIN, "/sync"))
    assert "處理中" in line.replies[-1]
    assert called == ["https://feedbackbot-x.a.run.app/tasks/sync"]
    assert any("commit" in t for _, t in line.pushes)   # /tasks/sync 完成後通知管理者


def test_excluded_group_is_not_collected(env):
    bot, line, client = env
    ts = int(datetime(2026, 11, 21, 9, 0, tzinfo=TZ).timestamp() * 1000)
    post(client, {"type": "join", "timestamp": ts, "source": {"type": "group", "groupId": GA}})
    post(client, text_ev(GA, "U1", "匯出報表沒有出貨日期"))           # 設定前已收集
    bot.s.admin_web_password = "pw"
    origin = {"origin": "http://testserver"}
    client.post("/admin/login", data={"password": "pw"}, headers=origin)
    client.post(f"/admin/groups/{GA}/exclude", data={"action": "exclude"}, headers=origin)
    post(client, text_ev(GA, "U1", "匯出又壞了"))                     # 設定後不收集
    assert bot.db.count_messages(group_id=GA) == 1
    res = pipeline.digest(bot.db, bot.llm, bot.s, datetime(2026, 11, 21, 23, 30, tzinfo=TZ))
    assert res.new_feedback == 0 and bot.db.count_messages(unprocessed=True) == 0
    r = client.get("/admin/units")
    assert "不收集的群組" in r.text
    client.post(f"/admin/groups/{GA}/exclude", data={"action": "include"}, headers=origin)
    post(client, text_ev(GA, "U1", "匯出還是沒有出貨日期"))
    assert bot.db.count_messages(group_id=GA) == 2


def test_fix_prompt(env):
    bot, line, client = env
    post(client, text_ev(GA, "U1", "訂單匯出沒有出貨日期"))
    pipeline.digest(bot.db, bot.llm, bot.s, datetime(2026, 11, 21, 23, 30, tzinfo=TZ))
    iid = issue_by_title(bot, "匯出缺出貨日期")["id"]
    post(client, text_ev(None, ADMIN, f"/fix {iid}"))
    text = line.replies[-1]
    assert f"#{iid}" in text and "訂單匯出沒有出貨日期" in text and f"fix: <中文說明> (#{iid})" in text
    assert "不要自行 push" in text
    bot.s.admin_web_password = "pw"
    client.post("/admin/login", data={"password": "pw"}, headers={"origin": "http://testserver"})
    r = client.get(f"/admin/issues/{iid}")
    assert "複製問題說明" in r.text and "初步分析" in r.text


def test_summary_only_group(env):
    """「只歸納不分析」：收集並整理成問題，但不讀程式碼分析；有完整模式的群組也反映時才分析。"""
    bot, line, client = env
    ts = int(datetime(2026, 11, 21, 9, 0, tzinfo=TZ).timestamp() * 1000)
    post(client, {"type": "join", "timestamp": ts, "source": {"type": "group", "groupId": GA}},
         {"type": "join", "timestamp": ts, "source": {"type": "group", "groupId": GB}})
    bot.s.admin_web_password = "pw"
    origin = {"origin": "http://testserver"}
    client.post("/admin/login", data={"password": "pw"}, headers=origin)
    client.post(f"/admin/groups/{GA}/mode", data={"mode": "summary"}, headers=origin)
    post(client, text_ev(GA, "U1", "訂單匯出沒有出貨日期"))
    pipeline.digest(bot.db, bot.llm, bot.s, datetime(2026, 11, 21, 23, 30, tzinfo=TZ))
    export = issue_by_title(bot, "匯出缺出貨日期")
    assert export["status"] == "collected" and not export.get("analysis") and bot.llm.analyzed == []
    assert "只歸納" in client.get("/admin/units").text
    # 完整模式的群組也反映同一問題 → 這時才分析
    post(client, text_ev(GB, "U2", "匯出少了出貨日"))
    pipeline.digest(bot.db, bot.llm, bot.s, datetime(2026, 11, 22, 23, 30, tzinfo=TZ))
    assert bot.db.issue(export["id"])["status"] == "analyzed"
    # 切到不收集
    client.post(f"/admin/groups/{GA}/mode", data={"mode": "off"}, headers=origin)
    assert bot.db.is_excluded(GA)


def test_manual_analysis(env, monkeypatch):
    """預設不自動分析：每晚只歸納；管理者私訊 /analyze 或在後台按按鈕才讀程式碼分析。"""
    import feedbackbot.app as appmod
    bot, line, client = env
    bot.s.auto_analyze = False
    monkeypatch.setattr(appmod, "_spawn", lambda fn, *args: fn(*args))
    post(client, text_ev(GA, "U1", "訂單匯出沒有出貨日期"), text_ev(GA, "U3", "希望有庫存提醒"))
    res = pipeline.digest(bot.db, bot.llm, bot.s, datetime(2026, 11, 21, 23, 30, tzinfo=TZ))
    assert bot.llm.analyzed == []
    export, stock = issue_by_title(bot, "匯出缺出貨日期"), issue_by_title(bot, "低庫存提醒")
    assert export["status"] == "open"
    # LINE：/analyze 編號
    post(client, text_ev(None, ADMIN, f"/analyze {export['id']}"))
    assert "開始分析" in line.replies[-1]
    assert bot.db.issue(export["id"])["status"] == "analyzed" and len(bot.llm.analyzed) == 1
    assert any("分析完成" in t for _, t in line.pushes)
    assert bot.db.issue(stock["id"])["status"] == "open"            # 沒要求的不分析
    # 後台按鈕
    bot.s.admin_web_password = "pw"
    origin = {"origin": "http://testserver"}
    client.post("/admin/login", data={"password": "pw"}, headers=origin)
    assert "分析這個問題" in client.get(f"/admin/issues/{stock['id']}").text
    client.post(f"/admin/issues/{stock['id']}/analyze", headers=origin)
    assert bot.db.issue(stock["id"])["status"] == "analyzed"
    # 不存在的編號
    post(client, text_ev(None, ADMIN, "/analyze 999"))
    assert "找不到" in line.replies[-1]


def test_manual_mode_collaboration_and_unit_report(env):
    """手動模式：不讀程式碼；可編輯、合併、拆分問題、留備註；單位報表列出每天／每月的提問與解決。"""
    bot, line, client = env
    bot.s.code_analysis = False
    bot.s.auto_analyze = False
    ts = int(datetime(2026, 11, 21, 9, 0, tzinfo=TZ).timestamp() * 1000)
    post(client, {"type": "join", "timestamp": ts, "source": {"type": "group", "groupId": GA}},
         {"type": "join", "timestamp": ts, "source": {"type": "group", "groupId": GB}})
    post(client, text_ev(GA, "U1", "訂單匯出沒有出貨日期", ts=datetime(2026, 11, 21, 10, 0, tzinfo=TZ)),
         text_ev(GA, "U3", "可以加庫存提醒嗎", ts=datetime(2026, 11, 21, 10, 5, tzinfo=TZ)),
         text_ev(GB, "U2", "匯出少了出貨日", ts=datetime(2026, 11, 21, 11, 0, tzinfo=TZ)))
    res = pipeline.digest(bot.db, bot.llm, bot.s, datetime(2026, 11, 21, 23, 30, tzinfo=TZ))
    assert bot.llm.analyzed == []
    assert "【甲公司-系統群】" in res.admin_summary and "【乙公司-系統群】" in res.admin_summary
    post(client, text_ev(None, ADMIN, "/sync"))
    assert "手動模式" in line.replies[-1]
    post(client, text_ev(None, ADMIN, "/analyze 1"))
    assert "手動模式" in line.replies[-1]

    bot.s.admin_web_password = "pw"
    origin = {"origin": "http://testserver"}
    client.post("/admin/login", data={"password": "pw"}, headers=origin)
    export, stock = issue_by_title(bot, "匯出缺出貨日期"), issue_by_title(bot, "低庫存提醒")
    page = client.get(f"/admin/issues/{export['id']}").text
    assert "分析這個問題" not in page and "編輯問題" in page and "協作備註" in page

    # 編輯：標題、負責人、優先級
    client.post(f"/admin/issues/{export['id']}/edit", headers=origin, data={
        "title": "匯出報表缺出貨日期", "summary": "兩家都反映", "kind": "bug", "system": export["system_id"],
        "priority": "P1", "module": "訂單", "assignee": "Becca"})
    e = bot.db.issue(export["id"])
    assert e["title"] == "匯出報表缺出貨日期" and e["module"] == "訂單"
    # 備註（記住署名）
    r = client.post(f"/admin/issues/{export['id']}/note", headers=origin, data={"author": "Eva", "text": "已和 Becca 討論"},
                    follow_redirects=False)
    assert "fbot_author" in r.headers["set-cookie"]
    assert json.loads(bot.db.issue(export["id"])["notes"])[0]["author"] == "Eva"
    assert 'value="Eva"' in client.get(f"/admin/issues/{export['id']}").text
    # 把一筆回饋拆成新問題，再合併回去
    fb_b = next(f for f in bot.db.issue_feedback(export["id"]) if f["group_id"] == GB)
    r = client.post(f"/admin/feedback/{fb_b['id']}/move", data={"target": "new"}, headers=origin, follow_redirects=False)
    new_id = int(r.headers["location"].rsplit("/", 1)[1])
    assert len(bot.db.issue_feedback(export["id"])) == 1 and len(bot.db.issue_feedback(new_id)) == 1
    client.post(f"/admin/issues/{new_id}/merge", data={"target": export["id"], "author": "Eva"}, headers=origin)
    assert bot.db.issue(new_id)["status"] == "merged" and len(bot.db.issue_feedback(export["id"])) == 2
    assert new_id not in [i["id"] for i in bot.db.open_issues()]

    # 解決後，單位報表
    post(client, text_ev(None, ADMIN, f"/resolve {export['id']} 匯出加上出貨日期 | 訂單 → 匯出"))
    bot.db.update_issue(export["id"], datetime(2026, 11, 22, 9, 0, tzinfo=TZ), resolved_at="2026-11-22T09:00:00+08:00")
    r = client.get("/admin/unit-report?period=month&date=2026-11")
    assert "甲公司-系統群" in r.text and "乙公司-系統群" in r.text and "匯出加上出貨日期" in r.text
    r = client.get(f"/admin/unit-report?period=day&date=2026-11-21&group={GA}")
    assert "訂單匯出沒有出貨日期" in r.text and "可以加庫存提醒嗎" in r.text and "匯出少了出貨日" not in r.text
    r = client.get("/admin/unit-report?period=day&date=2026-11-22")
    assert "匯出加上出貨日期" in r.text and "訂單匯出沒有出貨日期" not in r.text   # 22 日：只有解決，沒有新提問
    csv_text = client.get("/admin/unit-report.csv?period=month&date=2026-11").content.decode("utf-8-sig")
    assert "詢問" in csv_text and "已解決" in csv_text and "負責人" not in csv_text
    assert client.get("/admin/unit-report?period=month&date=bad").status_code == 200


def test_issue_status_filter(env):
    bot, line, client = env
    post(client, text_ev(GA, "U1", "訂單匯出沒有出貨日期"), text_ev(GA, "U3", "可以加庫存提醒嗎"))
    pipeline.digest(bot.db, bot.llm, bot.s, datetime(2026, 11, 21, 23, 30, tzinfo=TZ))   # 測試預設會自動分析
    stock = issue_by_title(bot, "低庫存提醒")
    bot.db.update_issue(stock["id"], datetime(2026, 11, 22, tzinfo=TZ), status="open")
    bot.s.admin_web_password = "pw"
    client.post("/admin/login", data={"password": "pw"}, headers={"origin": "http://testserver"})
    export = issue_by_title(bot, "匯出缺出貨日期")
    bot.db.update_issue(export["id"], datetime(2026, 11, 22, tzinfo=TZ), status="in_progress")
    bot.now = lambda: datetime(2026, 11, 22, 10, 0, tzinfo=TZ)
    need = client.get("/admin/issues").text                         # 預設：需要處理
    todo = client.get("/admin/issues?stage=todo").text
    doing = client.get("/admin/issues?stage=doing").text
    assert "匯出缺出貨日期" in need and "低庫存提醒" in need
    assert "低庫存提醒" in todo and "匯出缺出貨日期" not in todo
    assert "匯出缺出貨日期" in doing and "低庫存提醒" not in doing


def test_fix_report_flow(env, monkeypatch):
    """處理完問題 → 貼上修改回報 md → 問題標記完成、記入系統修改紀錄 → 可下載紀錄、整理現況摘要。"""
    import feedbackbot.app as appmod
    from feedbackbot import fixreport
    bot, line, client = env
    monkeypatch.setattr(appmod, "_spawn", lambda fn, *args: fn(*args))
    bot.s.code_analysis = False
    post(client, text_ev(GA, "U1", "訂單匯出沒有出貨日期"), text_ev(GA, "U3", "可以加庫存提醒嗎"))
    pipeline.digest(bot.db, bot.llm, bot.s, datetime(2026, 11, 21, 23, 30, tzinfo=TZ))
    export, stock = issue_by_title(bot, "匯出缺出貨日期"), issue_by_title(bot, "低庫存提醒")
    sid = export["system_id"]
    assert fixreport.HEADER in pipeline.fix_prompt(bot.db, bot.systems, export["id"])   # 問題說明附上回報格式

    bot.s.admin_web_password = "pw"
    origin = {"origin": "http://testserver"}
    client.post("/admin/login", data={"password": "pw"}, headers=origin)
    page = client.get(f"/admin/fixes/new?issues={export['id']}").text
    assert f"## #{export['id']}" in page

    bad = "# 修改回報\n- 問題：#999\n"
    assert "找不到問題 #999" in client.post("/admin/fixes/check", data={"md": bad}, headers=origin).text
    md = f"""# 修改回報
- 系統：{sid}
- 問題：#{export['id']}
- 日期：2026-11-28
- 修改者：Eva
- commit：abc1234

## #{export['id']} 匯出缺出貨日期
- 怎麼改的：匯出 Excel 新增「出貨日期」欄位
- 在哪裡：訂單管理 → 匯出 Excel

## 技術說明
- 修改檔案：app/Exports/OrderExport.php
"""
    r = client.post("/admin/fixes/check", data={"md": md}, headers=origin)
    assert "確認套用" in r.text and "匯出 Excel 新增「出貨日期」欄位" in r.text
    r = client.post("/admin/fixes/apply", data={"md": md}, headers=origin, follow_redirects=False)
    assert r.status_code == 303 and f"/admin/systems/{sid}" in r.headers["location"]
    e = bot.db.issue(export["id"])
    assert e["status"] == "resolved" and e["resolution_location"] == "訂單管理 → 匯出 Excel"
    ch = bot.db.changes(sid)
    assert len(ch) == 1 and "OrderExport.php" in ch[0]["md"] and ch[0]["author"] == "Eva"

    # LINE 直接貼修改回報
    md2 = f"# 修改回報\n- 問題：#{stock['id']}\n\n## 怎麼改的\n新增低庫存提醒\n\n## 在哪裡\n- 庫存 → 提醒設定\n"
    post(client, text_ev(None, ADMIN, md2))
    assert "已套用修改回報" in line.replies[-1] and bot.db.issue(stock["id"])["status"] == "resolved"
    # 手動 /resolve 也會記入紀錄
    post(client, text_ev(GA, "U1", "排班頁很慢"))
    bot.db.create_issue("排班頁很慢", "bug", "慢", None, datetime(2026, 11, 28, tzinfo=TZ), system_id=sid)
    slow = issue_by_title(bot, "排班頁很慢")
    post(client, text_ev(None, ADMIN, f"/resolve {slow['id']} 加快排班頁 | 人員排班"))
    assert len(bot.db.changes(sid)) == 3

    r = client.get(f"/admin/systems/{sid}")
    assert "OrderExport.php" in r.text and "新增低庫存提醒" in r.text
    log_md = client.get(f"/admin/systems/{sid}/changelog.md").text
    assert "修改紀錄" in log_md and "匯出 Excel 新增「出貨日期」欄位" in log_md
    client.post(f"/admin/systems/{sid}/summary", headers=origin)
    assert "現況" in bot.db.get_kv(f"system_summary:{sid}")
    assert "系統現況摘要" in client.get(f"/admin/systems/{sid}/changelog.md").text
    assert "系統" in client.get("/admin/systems").text


def test_ignored_groups_get_no_announcement_and_messages_by_group(env):
    bot, line, client = env
    ts = int(datetime(2026, 11, 21, 9, 0, tzinfo=TZ).timestamp() * 1000)
    post(client, {"type": "join", "timestamp": ts, "source": {"type": "group", "groupId": GA}},
         {"type": "join", "timestamp": ts, "source": {"type": "group", "groupId": GB}})
    bot.db.set_group_mode(GA, "summary")                    # 甲：只歸納不分析（視為忽略公告）
    post(client, text_ev(GA, "U1", "訂單匯出沒有出貨日期"), text_ev(GB, "U2", "匯出少了出貨日"))
    pipeline.digest(bot.db, bot.llm, bot.s, datetime(2026, 11, 21, 23, 30, tzinfo=TZ))
    iid = issue_by_title(bot, "匯出缺出貨日期")["id"]
    pipeline.resolve_issue(bot.db, iid, "匯出加上出貨日期", "訂單 → 匯出", datetime(2026, 11, 22, tzinfo=TZ))
    ann = pipeline.prepare_announcements(bot.db, bot.llm, bot.s, datetime(2026, 11, 23, 9, 0, tzinfo=TZ))
    groups = [bot.db.announcement(a)["group_id"] for a in ann.draft_ids]
    assert groups == [GB]                                    # 只發給乙
    assert "預覽全文" in ann.admin_summary and "您好" not in ann.admin_summary   # 通知不貼全文

    bot.s.admin_web_password = "pw"
    client.post("/admin/login", data={"password": "pw"}, headers={"origin": "http://testserver"})
    page = client.get("/admin/messages").text
    assert "甲公司-系統群" in page and "乙公司-系統群" in page and "訂單匯出沒有出貨日期" in page
    assert 'class="ctabs"' in page and '<select name="group"' not in page
    one = client.get(f"/admin/messages?group={GB}").text
    assert "匯出少了出貨日" in one and "訂單匯出沒有出貨日期" not in one
    assert "只歸納不分析" in client.get(f"/admin/messages?group={GA}").text


def test_skipped_announcement_is_not_proposed_again(env):
    bot, line, client = env
    ts = int(datetime(2026, 11, 21, 9, 0, tzinfo=TZ).timestamp() * 1000)
    post(client, {"type": "join", "timestamp": ts, "source": {"type": "group", "groupId": GA}})
    post(client, text_ev(GA, "U1", "訂單匯出沒有出貨日期"))
    pipeline.digest(bot.db, bot.llm, bot.s, datetime(2026, 11, 21, 23, 30, tzinfo=TZ))
    iid = issue_by_title(bot, "匯出缺出貨日期")["id"]
    pipeline.resolve_issue(bot.db, iid, "匯出加上出貨日期", "訂單 → 匯出", datetime(2026, 11, 22, tzinfo=TZ))
    # 已有待發草稿 → 再跑一次不會重複產生
    ann = pipeline.prepare_announcements(bot.db, bot.llm, bot.s, datetime(2026, 11, 23, 9, 0, tzinfo=TZ))
    assert len(ann.draft_ids) == 1
    assert pipeline.prepare_announcements(bot.db, bot.llm, bot.s, datetime(2026, 11, 23, 9, 5, tzinfo=TZ)).draft_ids == []
    assert len(bot.db.drafts()) == 1
    # 管理者略過 → 隔天不再產生
    post(client, text_ev(None, ADMIN, f"/skip {ann.draft_ids[0]}"))
    assert "不會再" in line.replies[-1]
    assert pipeline.prepare_announcements(bot.db, bot.llm, bot.s, datetime(2026, 11, 24, 9, 0, tzinfo=TZ)).draft_ids == []
    # 按錯可以改回草稿
    bot.s.admin_web_password = "pw"
    origin = {"origin": "http://testserver"}
    client.post("/admin/login", data={"password": "pw"}, headers=origin)
    client.post(f"/admin/announcements/{ann.draft_ids[0]}/restore", headers=origin)
    assert bot.db.announcement(ann.draft_ids[0])["status"] == "draft"


def test_new_group_without_join_event_is_registered_everywhere(env):
    """錯過「加入」通知的群組：一收到訊息就自動登記，並出現在各功能；群組名稱缺少或改名會自動更新。"""
    bot, line, client = env
    names = {GA: None}
    line.group_name = lambda gid: names.get(gid)
    post(client, text_ev(GA, "U1", "訂單匯出沒有出貨日期"))          # 沒有 join 事件
    g = bot.db.group(GA)
    assert g and g["active"] and any("自動補登記" in t for _, t in line.pushes)
    assert bot.db.count_messages(group_id=GA) == 1
    # 之前沒抓到名稱 → 下一則訊息補上
    names[GA] = "新群組A"
    post(client, text_ev(GA, "U1", "還有一個問題"))
    assert bot.db.group(GA)["name"] == "新群組A" and bot.db.group_label(GA) == "新群組A"
    # 在 LINE 改名（一天後）→ 自動更新（尚未設定中心名稱時，中心名稱也跟著改）
    names[GA] = "新群組A（改名）"
    post(client, text_ev(GA, "U1", "第三則", ts=datetime(2026, 11, 23, 10, 0, tzinfo=TZ)))
    assert bot.db.group_label(GA) == "新群組A（改名）"
    bot.db.set_group_company(GA, "甲中心")
    names[GA] = "又改名"
    post(client, text_ev(GA, "U1", "第四則", ts=datetime(2026, 11, 25, 10, 0, tzinfo=TZ)))
    assert bot.db.group(GA)["name"] == "又改名" and bot.db.group_label(GA) == "甲中心"   # 已設定的中心名稱不動

    bot.s.admin_web_password = "pw"
    client.post("/admin/login", data={"password": "pw"}, headers={"origin": "http://testserver"})
    for url in ("/admin/messages", "/admin/units", "/admin", "/admin/issues", "/admin/unit-report"):
        assert "甲中心" in client.get(url).text, url


def test_message_tabs_by_center_and_nav_order(env):
    """原始訊息依中心分頁：同一個中心的多個群組合併成一個分頁。選單順序：每日更新…單位、統計報表在最後。"""
    bot, line, client = env
    gc = "Cgroup_cccccccc"
    for gid in (GA, GB, gc):
        bot.db.upsert_group(gid, datetime(2026, 11, 20, tzinfo=TZ), gid[-4:])
    bot.db.set_group_company(GA, "椰子園")
    bot.db.set_group_company(gc, "椰子園")          # 同一個中心的第二個群組
    bot.db.set_group_company(GB, "南老")
    post(client, text_ev(GA, "U1", "A群組的訊息"), text_ev(gc, "U2", "C群組的訊息"), text_ev(GB, "U3", "B群組的訊息"))
    bot.s.admin_web_password = "pw"
    client.post("/admin/login", data={"password": "pw"}, headers={"origin": "http://testserver"})
    page = client.get("/admin/messages").text
    assert page.count('class="ctab ') == 3                     # 全部、椰子園、南老
    yz = client.get("/admin/messages?center=椰子園").text
    assert "A群組的訊息" in yz and "C群組的訊息" in yz and "B群組的訊息" not in yz and "2 個 LINE 群組" in yz
    assert "B群組的訊息" in client.get(f"/admin/messages?group={GB}").text   # 舊連結仍可用
    nav = page.split("<nav>")[1].split("</nav>")[0]
    names = (">每日更新<", ">問題<", ">問題單位報表<", ">公告<", ">統計報表<", ">原始訊息<", ">單位<")
    order = sorted((nav.index(x), x) for x in names)
    assert [x for _, x in order] == list(names)
    assert ">總覽<" not in nav and ">系統紀錄<" not in nav               # 總覽、系統紀錄整合成「統計報表」（頁內分頁）
    for url in ("/admin", "/admin/systems"):
        page = client.get(url).text
        tabs = page.split('class="stabs"')[1].split("</div>")[0]
        assert ">總覽</a>" in tabs and ">系統紀錄</a>" in tabs and "單位報表" not in tabs
        assert 'class="on">統計報表</a>' in page.split("<nav>")[1].split("</nav>")[0]


def test_update_report_from_dev_team(env):
    """開發團隊修改後：David 產生給 Claude Code 的指令 → 上傳系統更新報告 → 預覽、勾選 → 標記完成並記錄同步到的 commit。"""
    bot, line, client = env
    bot.s.code_analysis = False
    post(client, text_ev(GA, "U1", "訂單匯出沒有出貨日期"), text_ev(GA, "U3", "可以加庫存提醒嗎"))
    pipeline.digest(bot.db, bot.llm, bot.s, datetime(2026, 11, 21, 23, 30, tzinfo=TZ))
    export, stock = issue_by_title(bot, "匯出缺出貨日期"), issue_by_title(bot, "低庫存提醒")
    sid = export["system_id"]
    prompt = pipeline.update_prompt(bot.db, bot.systems, sid, datetime(2026, 12, 4, tzinfo=TZ))
    assert "最近 30 天" in prompt and f"#{export['id']} 匯出缺出貨日期" in prompt and "# 系統更新報告" in prompt

    md = f"""# 系統更新報告
- 系統：{sid}
- 期間：2026-11-28 ~ 2026-12-04
- commit 範圍：abc1234..def5678
- 整理者：Becca

## 變更項目

### 1. 匯出 Excel 新增出貨日期欄位
- 類型：修正
- 說明：匯出 Excel 多了「出貨日期」欄位
- 位置：訂單管理 → 匯出 Excel
- 相關問題：#{export['id']}
- commit：abc1234

### 2. 庫存提醒（部分完成）
- 類型：新功能
- 說明：先做了庫存提醒的設定畫面
- 位置：庫存 → 提醒設定
- 相關問題：#{stock['id']}
- commit：bcd2345

### 3. 排班頁載入加速
- 類型：內部
- 說明：排班頁開啟變快
- commit：def5678
"""
    bot.s.admin_web_password = "pw"
    origin = {"origin": "http://testserver"}
    client.post("/admin/login", data={"password": "pw"}, headers=origin)
    r = client.post("/admin/fixes/check", data={"md": md}, headers=origin)
    assert "共 3 項變更" in r.text and "這次會標記為「已完成」的問題" in r.text
    # 只勾選 #export（庫存提醒只做了一部分，不勾）
    r = client.post("/admin/updates/apply", data={"md": md, "resolve": [str(export["id"])]}, headers=origin,
                    follow_redirects=False)
    assert r.status_code == 303 and f"/admin/systems/{sid}" in r.headers["location"]
    assert bot.db.issue(export["id"])["status"] == "resolved"
    assert bot.db.issue(export["id"])["resolution_location"] == "訂單管理 → 匯出 Excel"
    assert bot.db.issue(stock["id"])["status"] != "resolved"
    assert bot.db.get_kv(f"last_update_commit:{sid}") == "def5678"
    ch = bot.db.changes(sid)[0]
    assert "3 項變更" in ch["title"] and ch["issue_ids"] == [export["id"]] and "排班頁載入加速" in ch["md"]
    # 下次的指令從上次同步的 commit 之後開始
    prompt2 = pipeline.update_prompt(bot.db, bot.systems, sid, datetime(2026, 12, 10, tzinfo=TZ))
    assert "git log def5678..HEAD" in prompt2 and f"#{export['id']}" not in prompt2.split("目前未解決的問題：")[1]
    page = client.get(f"/admin/systems/{sid}").text
    assert "def5678" in page and "複製給 Claude Code 的指令" in page
    # 錯誤：沒有系統、沒有說明
    bad = "# 系統更新報告\n- 系統：不存在\n\n## 變更項目\n\n### 1. 某變更\n- 類型：修正\n"
    r = client.post("/admin/fixes/check", data={"md": bad}, headers=origin)
    assert "看不懂系統" in r.text and "沒有寫「說明」" in r.text
    # LINE 直接貼
    md2 = md.replace("abc1234..def5678", "eee1111..fff2222").replace("相關問題：#" + str(export["id"]), "相關問題：")
    post(client, text_ev(None, ADMIN, md2))
    assert "已套用系統更新報告" in line.replies[-1] and bot.db.issue(stock["id"])["status"] == "resolved"
    assert bot.db.get_kv(f"last_update_commit:{sid}") == "fff2222"


def test_issues_sorted_by_latest_report(env):
    bot, line, client = env
    post(client, text_ev(GA, "U3", "可以加庫存提醒嗎", ts=datetime(2026, 11, 20, 9, 0, tzinfo=TZ)),
         text_ev(GA, "U1", "訂單匯出沒有出貨日期", ts=datetime(2026, 11, 21, 15, 30, tzinfo=TZ)))
    pipeline.digest(bot.db, bot.llm, bot.s, datetime(2026, 11, 21, 23, 30, tzinfo=TZ))
    bot.s.admin_web_password = "pw"
    client.post("/admin/login", data={"password": "pw"}, headers={"origin": "http://testserver"})
    page = client.get("/admin/issues").text
    assert page.index("匯出缺出貨日期") < page.index("低庫存提醒")      # 11/21 比 11/20 新，排前面
    assert "11/21 15:30" in page
    # 庫存提醒又有人回報 → 跑到最前面
    post(client, text_ev(GB, "U2", "庫存提醒什麼時候會有", ts=datetime(2026, 11, 22, 8, 0, tzinfo=TZ)))
    pipeline.digest(bot.db, bot.llm, bot.s, datetime(2026, 11, 22, 23, 30, tzinfo=TZ))
    page = client.get("/admin/issues").text
    assert page.index("低庫存提醒") < page.index("匯出缺出貨日期")


def test_issue_list_shows_status_change_time(env):
    bot, line, client = env
    post(client, text_ev(GA, "U1", "訂單匯出沒有出貨日期"))
    pipeline.digest(bot.db, bot.llm, bot.s, datetime(2026, 11, 21, 23, 30, tzinfo=TZ))
    iid = issue_by_title(bot, "匯出缺出貨日期")["id"]
    bot.db.update_issue(iid, datetime(2026, 11, 22, 9, 15, tzinfo=TZ), status="in_progress")
    bot.db.update_issue(iid, datetime(2026, 11, 23, 9, 0, tzinfo=TZ), assignee="Becca")     # 不是狀態改變
    assert bot.db.issue(iid)["status_changed_at"].startswith("2026-11-22T09:15")
    bot.s.admin_web_password = "pw"
    client.post("/admin/login", data={"password": "pw"}, headers={"origin": "http://testserver"})
    page = client.get("/admin/issues").text
    assert "狀態調整" in page and "11/22 09:15" in page
    assert "優先級" not in page and "負責人" not in page


def test_messages_by_month_and_csv(env):
    bot, line, client = env
    bot.db.upsert_group(GA, datetime(2026, 10, 1, tzinfo=TZ), "甲")
    bot.db.upsert_group(GB, datetime(2026, 10, 1, tzinfo=TZ), "乙")
    bot.db.set_group_company(GA, "甲")
    bot.db.set_group_company(GB, "乙")
    post(client, text_ev(GA, "U1", "十月的訊息", ts=datetime(2026, 10, 15, 9, 0, tzinfo=TZ)),
         text_ev(GA, "U1", "十一月的訊息", ts=datetime(2026, 11, 3, 9, 0, tzinfo=TZ)),
         text_ev(GB, "U2", "乙的十一月訊息", ts=datetime(2026, 11, 30, 23, 59, tzinfo=TZ)),
         text_ev(GB, "U2", "十二月的訊息", ts=datetime(2026, 12, 1, 0, 0, tzinfo=TZ)))
    bot.s.admin_web_password = "pw"
    client.post("/admin/login", data={"password": "pw"}, headers={"origin": "http://testserver"})
    page = client.get("/admin/messages?month=2026-11").text
    assert "十一月的訊息" in page and "乙的十一月訊息" in page and "十月的訊息" not in page and "十二月的訊息" not in page
    assert "2026 年 11 月" in page and "messages.csv?month=2026-11" in page
    only_a = client.get("/admin/messages?month=2026-11&center=甲").text
    assert "十一月的訊息" in only_a and "乙的十一月訊息" not in only_a
    assert 'value="2026-10"' in page                                     # 月份選單從最早的月份開始
    csv_all = client.get("/admin/messages.csv?month=2026-11").content.decode("utf-8-sig")
    assert "十一月的訊息" in csv_all and "乙的十一月訊息" in csv_all and "十月的訊息" not in csv_all
    assert csv_all.splitlines()[0].startswith("時間,中心")
    csv_a = client.get("/admin/messages.csv?month=2026-11&center=甲").content.decode("utf-8-sig")
    assert "十一月的訊息" in csv_a and "乙的" not in csv_a
    assert client.get("/admin/messages.csv").status_code == 400


def test_issue_board_by_date_with_quick_actions(env, monkeypatch):
    """問題頁：依日期分組、階段計數；一鍵不處理、複製給 Claude、回報結果、產生公告並發送到群組。"""
    bot, line, client = env
    ts = int(datetime(2026, 11, 21, 9, 0, tzinfo=TZ).timestamp() * 1000)
    post(client, {"type": "join", "timestamp": ts, "source": {"type": "group", "groupId": GA}})
    post(client, text_ev(GA, "U1", "訂單匯出沒有出貨日期"))
    post(client, text_ev(GA, "U1", "希望有低庫存提醒"))
    pipeline.digest(bot.db, bot.llm, bot.s, datetime(2026, 11, 21, 23, 30, tzinfo=TZ))
    bot.now = lambda: datetime(2026, 11, 22, 10, 0, tzinfo=TZ)
    issues = [i for i in bot.db.all_issues() if i["status"] != "merged"]
    assert len(issues) >= 2
    a, b = issues[0]["id"], issues[1]["id"]
    bot.s.admin_web_password = "pw"
    origin = {"origin": "http://testserver"}
    client.post("/admin/login", data={"password": "pw"}, headers=origin)
    html = client.get("/admin/issues").text
    assert "需要處理" in html and "11/21" in html and "複製給 Claude" in html
    assert "# 修改回報" in html                    # 給 Claude 的說明（含回報範本）已放在頁面上
    # 一鍵不處理，回到列表
    r = client.post(f"/admin/issues/{b}/status", data={"action": "wontfix", "next": "/admin/issues?stage=need"},
                    headers=origin, follow_redirects=False)
    assert r.headers["location"] == f"/admin/issues?stage=need&keep={b}" and bot.db.issue(b)["status"] == "wontfix"
    # 回報處理結果 → 待公告
    client.post(f"/admin/issues/{a}/resolve", data={"note": "匯出加上出貨日期", "location": "訂單 → 匯出",
                                                     "next": "/admin/issues"}, headers=origin)
    assert bot.db.issue(a)["status"] == "resolved"
    html = client.get("/admin/issues?stage=fixed").text
    assert "產生群組公告" in html and f"#{a} " in html
    # 不接受站外網址
    r = client.post(f"/admin/issues/{a}/announce", data={"next": "https://evil.example"}, headers=origin,
                    follow_redirects=False)
    assert r.headers["location"] == "/admin"
    drafts = [d for d in bot.db.drafts() if a in json.loads(d["issue_ids"])]
    assert len(drafts) == 1
    client.post(f"/admin/issues/{a}/announce", headers=origin)     # 重按不會重複產生
    assert len([d for d in bot.db.drafts() if a in json.loads(d["issue_ids"])]) == 1
    assert "發送到群組" in client.get("/admin/issues?stage=fixed").text
    client.post(f"/admin/announcements/{drafts[0]['id']}/approve", data={"next": "/admin/issues"}, headers=origin)
    assert bot.db.announcement(drafts[0]["id"])["status"] == "sent"
    html = client.get("/admin/issues?stage=announced").text
    assert "已公告" in html and f"#{a} " in html
    html = client.get("/admin/issues?stage=wontfix").text
    assert f"#{b} " in html


def test_issue_status_select_and_undo(env):
    """問題頁每列的「狀態」選單：處理中按錯可以改回、已完成不用公告、從已完成改回待公告／處理中。"""
    bot, line, client = env
    post(client, text_ev(GA, "U1", "訂單匯出沒有出貨日期"), text_ev(GA, "U3", "可以加庫存提醒嗎"))
    pipeline.digest(bot.db, bot.llm, bot.s, datetime(2026, 11, 21, 23, 30, tzinfo=TZ))
    bot.now = lambda: datetime(2026, 11, 22, 10, 0, tzinfo=TZ)
    a, b = issue_by_title(bot, "匯出缺出貨日期")["id"], issue_by_title(bot, "低庫存提醒")["id"]
    bot.s.admin_web_password = "pw"
    h = {"origin": "http://testserver"}
    client.post("/admin/login", data={"password": "pw"}, headers=h)
    html = client.get("/admin/issues").text
    assert f'aria-label="改狀態 #{a}"' in html and "✔️ 已完成，不用公告" in html

    def st(iid, action):
        client.post(f"/admin/issues/{iid}/status", data={"action": action, "next": "/admin/issues"}, headers=h)
        return bot.db.issue(iid)

    assert st(a, "start")["status"] == "in_progress"
    assert st(a, "reopen")["status"] in ("open", "analyzed")         # 按錯處理中 → 改回待處理
    i = st(a, "done")
    assert i["status"] == "resolved" and i["announced_at"]           # 已完成、不用公告
    board = client.get("/admin/issues?stage=announced&days=all").text
    assert f"#{a} " in board
    pipeline.prepare_announcements(bot.db, bot.llm, bot.s, bot.now(), systems=bot.systems)
    assert not [x for x in bot.db.announcements() if a in json.loads(x["issue_ids"]) and x["status"] == "draft"]
    i = st(a, "fixed")
    assert i["status"] == "resolved" and not i.get("announced_at")   # 改回待公告
    i = st(a, "start")
    assert i["status"] == "in_progress" and not i.get("resolved_at")  # 已完成 → 處理中：清掉結案資料
    assert st(b, "wontfix")["status"] == "wontfix"
    assert st(b, "done")["status"] == "resolved"                     # 不處理 → 已完成
    client.post("/admin/issues/bulk", data={"ids": [a], "action": "done"}, headers=h)
    assert bot.db.issue(a)["announced_at"]


def test_issue_status_change_with_note(env):
    """改狀態時可以寫備註、署名：記成協作備註（誰、從什麼改成什麼、為什麼），署名下次自動帶入。"""
    bot, line, client = env
    post(client, text_ev(GA, "U1", "訂單匯出沒有出貨日期"), text_ev(GA, "U3", "可以加庫存提醒嗎"))
    pipeline.digest(bot.db, bot.llm, bot.s, datetime(2026, 11, 21, 23, 30, tzinfo=TZ))
    bot.now = lambda: datetime(2026, 11, 22, 10, 0, tzinfo=TZ)
    a, b = issue_by_title(bot, "匯出缺出貨日期")["id"], issue_by_title(bot, "低庫存提醒")["id"]
    bot.s.admin_web_password = "pw"
    h = {"origin": "http://testserver"}
    client.post("/admin/login", data={"password": "pw"}, headers=h)
    html = client.get("/admin/issues").text
    assert 'id="stdlg"' in html and 'name="author"' in html

    def notes(iid):
        return json.loads(bot.db.issue(iid).get("notes") or "[]")

    client.post(f"/admin/issues/{a}/status", data={"action": "start", "note": "becca 下週處理", "author": "Eva"}, headers=h)
    n = notes(a)[-1]
    assert n["author"] == "Eva" and "待處理 → 處理中" in n["text"] and "becca 下週處理" in n["text"]
    assert 'value="Eva"' in client.get("/admin/issues").text            # 署名記住了
    client.post(f"/admin/issues/{a}/status", data={"action": "wontfix", "note": "客戶說不用了"}, headers=h)
    i = bot.db.issue(a)
    assert i["status"] == "wontfix" and i["resolution_note"] == "客戶說不用了"
    assert "處理中 → 不處理" in notes(a)[-1]["text"]
    client.post(f"/admin/issues/{a}/status", data={"action": "reopen", "author": "小明"}, headers=h)
    assert notes(a)[-1]["author"] == "小明" and notes(a)[-1]["text"] == "🔄 狀態：不處理 → 待處理"
    # 勾選多個一次改：每個問題都記備註
    client.post("/admin/issues/bulk", data={"ids": [a, b], "action": "done", "note": "已電話回覆", "author": "Eva"},
                headers=h)
    for iid in (a, b):
        assert bot.db.issue(iid)["announced_at"] and "→ 已完成" in notes(iid)[-1]["text"]
        assert "已電話回覆" in notes(iid)[-1]["text"]
    assert "已電話回覆" in client.get(f"/admin/issues/{a}").text


def test_issue_board_bulk_wontfix(env):
    """問題頁勾選多個問題，一次標記不處理（已結案的不受影響）。"""
    bot, line, client = env
    post(client, text_ev(GA, "U1", "訂單匯出沒有出貨日期"), text_ev(GA, "U3", "可以加庫存提醒嗎"))
    pipeline.digest(bot.db, bot.llm, bot.s, datetime(2026, 11, 21, 23, 30, tzinfo=TZ))
    bot.now = lambda: datetime(2026, 11, 22, 10, 0, tzinfo=TZ)
    a, b = issue_by_title(bot, "匯出缺出貨日期")["id"], issue_by_title(bot, "低庫存提醒")["id"]
    pipeline.resolve_issue(bot.db, a, "已修好", "", bot.now())
    bot.s.admin_web_password = "pw"
    origin = {"origin": "http://testserver"}
    client.post("/admin/login", data={"password": "pw"}, headers=origin)
    html = client.get("/admin/issues").text
    assert 'id="bulk"' in html and "全選這天" in html and f'name="ids" value="{b}"' in html
    r = client.post("/admin/issues/bulk", data={"ids": [a, b], "action": "wontfix", "next": "/admin/issues?stage=need"},
                    headers=origin, follow_redirects=False)
    assert r.headers["location"] == f"/admin/issues?stage=need&keep={a},{b}"
    assert bot.db.issue(b)["status"] == "wontfix" and bot.db.issue(a)["status"] == "resolved"
    assert client.post("/admin/issues/bulk", data={"ids": [b], "action": "wontfix"}).status_code == 403   # 跨站擋下


def test_issue_board_changed_issue_stays_visible(env):
    """問題頁預設列出全部問題、標示目前狀態；在「待處理」等篩選下改了狀態，那個問題留在畫面上（標新狀態），不會不見。"""
    bot, line, client = env
    post(client, text_ev(GA, "U1", "訂單匯出沒有出貨日期"), text_ev(GA, "U3", "可以加庫存提醒嗎"))
    pipeline.digest(bot.db, bot.llm, bot.s, datetime(2026, 11, 21, 23, 30, tzinfo=TZ))
    bot.now = lambda: datetime(2026, 11, 22, 10, 0, tzinfo=TZ)
    a, b = issue_by_title(bot, "匯出缺出貨日期")["id"], issue_by_title(bot, "低庫存提醒")["id"]
    pipeline.finish_quietly(bot.db, b, bot.now())
    bot.s.admin_web_password = "pw"
    h = {"origin": "http://testserver"}
    client.post("/admin/login", data={"password": "pw"}, headers=h)
    html = client.get("/admin/issues").text
    assert f"#{a} " in html and f"#{b} " in html                       # 預設全部：已完成的也列出
    r = client.post(f"/admin/issues/{a}/status", data={"action": "start", "next": f"/admin/issues?stage=todo#i{a}"},
                    headers=h, follow_redirects=False)
    assert r.headers["location"] == f"/admin/issues?stage=todo&keep={a}#i{a}"
    assert f"#{a} " in client.get(r.headers["location"].split("#")[0]).text    # 已經不是待處理，仍然列出
    assert f"#{a} " not in client.get("/admin/issues?stage=todo").text         # 重新篩選才照條件
    assert _keep_next("/admin/issues/5", [5]) == "/admin/issues/5"
    assert _keep_next(f"/admin/issues?stage=todo&keep={a}", [b]) == f"/admin/issues?stage=todo&keep={a},{b}"


def test_issue_board_query_count(env):
    """問題頁一次載入群組、回饋、問題，不再每個問題各查一次資料庫（正式環境一次查詢就是一趟網路）。"""
    bot, line, client = env
    post(client, text_ev(GA, "U1", "訂單匯出沒有出貨日期"), text_ev(GA, "U3", "可以加庫存提醒嗎"))
    pipeline.digest(bot.db, bot.llm, bot.s, datetime(2026, 11, 21, 23, 30, tzinfo=TZ))
    now = datetime(2026, 11, 22, 10, 0, tzinfo=TZ)
    a = issue_by_title(bot, "匯出缺出貨日期")["id"]
    pipeline.resolve_issue(bot.db, a, "已修好", "", now)
    from feedbackbot.admin import issue_board
    calls = []
    store = bot.db.s
    for m in ("get", "find"):
        orig = getattr(store, m)
        setattr(store, m, lambda *x, _o=orig, _m=m, **k: (calls.append(_m), _o(*x, **k))[1])
    try:
        board = issue_board(bot.db, bot.systems, now, "all", "", "", "", "all")
    finally:
        for m in ("get", "find"):
            delattr(store, m)
    assert board["counts"]["all"] >= 2 and len(calls) <= 5, calls
    items = [x for d in board["day_list"] for x in d["items"]]
    assert all(x["groups"] for x in items) and any(x["brief"] for x in items)


def test_admin_idle_logout(env, monkeypatch):
    """後台閒置超過 ADMIN_IDLE_MINUTES 自動登出（登入頁說明原因）；有在使用就一直延長。"""
    bot, line, client = env
    from feedbackbot import admin
    bot.s.admin_web_password = "pw"
    bot.s.admin_idle_minutes = 60
    h = {"origin": "http://testserver"}
    clock = [1_800_000_000.0]
    monkeypatch.setattr(admin.time, "time", lambda: clock[0])
    monkeypatch.setattr(admin.time, "sleep", lambda s: None)
    client.post("/admin/login", data={"password": "pw"}, headers=h)
    page = client.get("/admin/issues", follow_redirects=False)
    assert page.status_code == 200 and "60 * 60000" in page.text            # 頁面閒置計時
    clock[0] += 50 * 60                                                     # 50 分鐘後還在用 → 延長
    assert client.get("/admin/issues", follow_redirects=False).status_code == 200
    clock[0] += 50 * 60                                                     # 距離上次動作 50 分鐘：仍登入
    assert client.get("/admin/issues", follow_redirects=False).status_code == 200
    clock[0] += 61 * 60                                                     # 閒置 61 分鐘 → 登出
    r = client.get("/admin/issues?stage=todo", follow_redirects=False)
    assert r.status_code == 303 and "expired=1" in r.headers["location"] and "stage%3Dtodo" in r.headers["location"]
    assert "已自動登出" in client.get(r.headers["location"]).text
    assert client.get("/admin/issues", follow_redirects=False).status_code == 303   # cookie 已清掉
    # 登出後才按按鈕（POST）：回登入頁，登入後回到原本的頁面
    client.post("/admin/login", data={"password": "pw"}, headers=h)
    clock[0] += 61 * 60
    r = client.post("/admin/issues/1/status", data={"action": "start"},
                    headers={**h, "referer": "http://testserver/admin/issues?stage=need"}, follow_redirects=False)
    assert r.status_code == 303 and "next=/admin/issues%3Fstage%3Dneed" in r.headers["location"]


def test_calendar_events(env):
    """行事曆：新增拜訪／已排事情（時間、事項、備註、填寫人），顯示在月曆與當月清單；可修改、刪除。登入後首頁仍是每日更新。"""
    bot, line, client = env
    bot.now = lambda: datetime(2026, 12, 31, 10, 0, tzinfo=TZ)
    bot.s.admin_web_password = "pw"
    h = {"origin": "http://testserver"}
    r = client.post("/admin/login", data={"password": "pw"}, headers=h, follow_redirects=False)
    assert r.headers["location"] == "/admin/daily"                      # 首頁不變
    page = client.get("/admin/calendar").text
    assert "2026 年 12 月" in page and 'href="/admin/calendar"' in page and "這個月還沒有行程" in page
    r = client.post("/admin/calendar/events", data={"kind": "visit", "date": "2027-01-05", "start": "14:00", "end": "16:00",
                    "title": "拜訪椰子園日照中心", "note": "<b>一起去的人請留言</b>", "author": "Eva"}, headers=h,
                    follow_redirects=False)
    assert r.headers["location"] == "/admin/calendar?month=2027-01#d2027-01-05"
    client.post("/admin/calendar/events", data={"kind": "scheduled", "date": "2027-01-05", "title": "系統教育訓練"}, headers=h)
    page = client.get("/admin/calendar?month=2027-01").text
    assert "2027 年 1 月" in page and "🚗 14:00 拜訪椰子園日照中心" in page and "系統教育訓練" in page
    assert "&lt;b&gt;一起去的人請留言" in page and "<b>一起去的人請留言" not in page   # 備註跳脫
    assert 'value="Eva"' in page and "接下來的拜訪 1 筆" in page
    evs = bot.db.events("2027-01-01", "2027-02-01")
    assert [e["title"] for e in evs] == ["系統教育訓練", "拜訪椰子園日照中心"]           # 沒填時間的排前面
    assert evs[1]["author"] == "Eva" and evs[0]["author"] == "（未署名）"
    visit = evs[1]["id"]
    # 前一個月的格子也看得到 1/1～1/3（12 月月曆最後一週）
    assert client.post("/admin/calendar/events", data={"kind": "visit", "date": "2027-01-02", "title": "跨月拜訪"},
                       headers=h).status_code == 200
    assert "跨月拜訪" in client.get("/admin/calendar?month=2026-12").text
    client.post(f"/admin/calendar/events/{visit}", data={"kind": "visit", "date": "2027-01-06", "start": "09:30",
                "title": "拜訪椰子園", "note": "", "author": "小明"}, headers=h)
    e = bot.db.event(visit)
    assert e["date"] == "2027-01-06" and e["start"] == "09:30" and e["end"] == "" and e["author"] == "小明"
    bad = client.post("/admin/calendar/events", data={"kind": "visit", "date": "2027-01-06", "start": "10:00", "end": "09:00",
                      "title": "x"}, headers=h)
    assert bad.status_code == 400
    assert client.post("/admin/calendar/events", data={"kind": "trip", "date": "2027-01-06", "title": "x"},
                       headers=h).status_code == 400
    client.post(f"/admin/calendar/events/{visit}/delete", headers=h)
    assert bot.db.event(visit) is None
    assert client.post("/admin/calendar/events", data={"kind": "visit", "date": "2027-01-06", "title": "x"}).status_code == 403


def test_open_issue_lines_keep_full_text(env):
    """下載給 Claude 的未解決問題：描述不在 120 字截斷、和摘要重複的客戶原話不再列。"""
    bot, line, client = env
    now = datetime(2026, 12, 8, 10, 0, tzinfo=TZ)
    long = "收案日期畫面與匯出不同，" * 20 + "結尾在這裡"
    iid = bot.db.create_issue("收案日期不一致", "bug", long, None, now, bot.systems.ids()[0])
    fid = bot.db.add_feedback(group_id=GA, system_id=bot.systems.ids()[0], kind="bug", title="收案日期不一致",
                              detail=long, reporter="小王", severity=None, digest_date="2026-12-08", message_ids=[], now=now)
    bot.db.link_feedback(fid, iid)
    text = "\n".join(pipeline._issue_lines(bot.db, [bot.db.issue(iid)]))
    assert "結尾在這裡" in text and "客戶原話" not in text


def test_unit_report_lists_units_without_issues(env):
    """問題單位報表的總表：有訊息但沒提出問題的單位也要列，並說明原因（還沒整理／沒整理出問題）。"""
    from feedbackbot.admin import build_unit_report
    bot, line, client = env
    post(client, text_ev(GA, "U1", "大家好，今天天氣不錯"))
    bot.db.upsert_group(GB, datetime(2026, 11, 1, tzinfo=TZ), "乙公司")      # 收集中但這個月沒訊息
    now = datetime(2026, 11, 25, 10, 0, tzinfo=TZ)
    rep = build_unit_report(bot.db, bot.systems, now, "month", "2026-11")
    ua = next(u for u in rep["units"] if u["id"] == GA)
    assert ua["msgs"] == 1 and ua["pending"] == 1 and not ua["asked"]
    assert any(u["id"] == GB and u["msgs"] == 0 for u in rep["units"])
    assert rep["n_units"] == 0
    bot.s.admin_web_password = "pw"
    client.post("/admin/login", data={"password": "pw"}, headers={"origin": "http://testserver"})
    html = client.get("/admin/unit-report?period=month&date=2026-11").text
    assert "各單位總表" in html and "還沒整理" in html and "這段期間沒有訊息" in html
    bot.db.mark_processed([m["id"] for rows in bot.db.unprocessed_messages().values() for m in rows])
    html = client.get("/admin/unit-report?period=month&date=2026-11").text
    assert "沒有整理出問題" in html


def test_issue_check_report_from_latest_code(env):
    """用最新程式比對問題：複製指令 → Claude Code 產生問題檢查報告 → 上傳後已解決的標記完成、其他顯示檢查結果。"""
    from feedbackbot import fixreport
    bot, line, client = env
    post(client, text_ev(GA, "U1", "訂單匯出沒有出貨日期"), text_ev(GA, "U3", "可以加庫存提醒嗎"))
    pipeline.digest(bot.db, bot.llm, bot.s, datetime(2026, 11, 21, 23, 30, tzinfo=TZ))
    bot.now = lambda: datetime(2026, 11, 22, 10, 0, tzinfo=TZ)
    export, stock = issue_by_title(bot, "匯出缺出貨日期"), issue_by_title(bot, "低庫存提醒")
    sid = export["system_id"]
    prompt = pipeline.check_prompt(bot.db, bot.systems, sid, bot.now())
    assert "git pull" in prompt and fixreport.CHECK_HEADER in prompt and f"#{export['id']}" in prompt
    assert "客戶原話" in prompt
    bot.s.admin_web_password = "pw"
    origin = {"origin": "http://testserver"}
    client.post("/admin/login", data={"password": "pw"}, headers=origin)
    assert "每日更新" in client.get("/admin/issues").text
    txt = client.get(f"/admin/systems/{sid}/check-prompt.txt").text      # 問題頁按鈕直接複製
    assert txt == prompt and client.get("/admin/systems/nope/check-prompt.txt").status_code == 404
    page = client.get(f"/admin/systems/{sid}").text                 # 系統紀錄只留三樣
    assert "同步開發團隊的修改" in page and "系統現況摘要" in page and "修改紀錄" in page
    assert "比對" not in page and "未完成問題" not in page
    md = f"""# 問題檢查報告
- 系統：{sid}
- 檢查版本：9f3e21a
- 日期：2026-11-22

## #{export['id']} 匯出缺出貨日期
- 結果：已解決
- 怎麼改的：匯出 Excel 多了出貨日期欄位
- 在哪裡：訂單管理 → 匯出 Excel
- 判斷依據：OrderExport.php 已加欄位
- commit：9f3e21a

## #{stock['id']} 低庫存提醒
- 結果：未解決
- 判斷依據：找不到庫存提醒相關程式
"""
    page = client.post("/admin/fixes/check", data={"md": md}, headers=origin).text
    assert "問題檢查報告" in page and "確認套用" in page and "未解決" in page
    r = client.post("/admin/checks/apply", data={"md": md, "resolve": [export["id"]]}, headers=origin,
                    follow_redirects=False)
    assert r.status_code == 303 and "checked=1" in r.headers["location"]
    assert bot.db.issue(export["id"])["status"] == "resolved"
    assert bot.db.issue(export["id"])["resolution_location"] == "訂單管理 → 匯出 Excel"
    assert bot.db.issue(stock["id"])["status"] not in ("resolved", "wontfix")
    assert "找不到庫存提醒" in bot.db.issue(stock["id"])["notes"]
    board = client.get("/admin/issues").text
    assert "🔍 未解決" in board and "產生群組公告" in board          # 已解決的進入待公告，可以回覆群組
    assert any(c.get("kind") == "check" for c in bot.db.changes(sid))
    # 判斷已解決卻沒寫怎麼改的 → 擋下
    bad = md.replace("- 怎麼改的：匯出 Excel 多了出貨日期欄位\n", "")
    assert not pipeline.check_issue_check(bot.db, bot.systems, bad).ok
    # LINE 私訊貼上也可以
    post(client, text_ev(None, ADMIN, md.replace("已解決", "未解決", 1)))
    assert "問題檢查報告" in line.replies[-1]


def test_announcement_is_concise_and_editable(env):
    """公告只給問題、怎麼改、位置；草稿可以重寫成精簡版或直接修改文字。"""
    bot, line, client = env
    seen = []
    orig = bot.llm.announcement
    bot.llm.announcement = lambda company, items: (seen.append(items), orig(company, items))[1]
    post(client, text_ev(GA, "U1", "訂單匯出沒有出貨日期"))
    pipeline.digest(bot.db, bot.llm, bot.s, datetime(2026, 11, 21, 23, 30, tzinfo=TZ))
    iid = issue_by_title(bot, "匯出缺出貨日期")["id"]
    pipeline.resolve_issue(bot.db, iid, "匯出加上出貨日期", "訂單 → 匯出", datetime(2026, 11, 22, tzinfo=TZ))
    aid = pipeline.announce_issue(bot.db, bot.llm, bot.systems, iid, datetime(2026, 11, 22, 9, tzinfo=TZ))[0]
    assert set(seen[-1][0]) == {"problem", "how_fixed", "where"}          # 不再送使用者原話、反映者
    bot.db.s.update("announcements", aid, {"text": "很長很長的舊公告" * 50})
    bot.s.admin_web_password = "pw"
    origin = {"origin": "http://testserver"}
    client.post("/admin/login", data={"password": "pw"}, headers=origin)
    assert "重寫成精簡版" in client.get("/admin/issues?stage=fixed").text
    client.post(f"/admin/announcements/{aid}/rewrite", data={"next": "/admin/issues"}, headers=origin)
    assert "很長很長" not in bot.db.announcement(aid)["text"] and "訂單 → 匯出" in bot.db.announcement(aid)["text"]
    client.post(f"/admin/announcements/{aid}/text", data={"text": "出貨日期已加上 📍 訂單 → 匯出"}, headers=origin)
    assert bot.db.announcement(aid)["text"] == "出貨日期已加上 📍 訂單 → 匯出"
    client.post(f"/admin/announcements/{aid}/approve", headers=origin)
    assert any("出貨日期已加上" in str(p) for p in line.pushes)
    r = client.post(f"/admin/announcements/{aid}/text", data={"text": "改不了"}, headers=origin)
    assert r.status_code == 400                                               # 已發送的不能改


def test_duplicate_drafts_for_same_group_are_voided(env):
    """同一個群組的重複草稿自動作廢：只留最新一則；發送後內容重複的舊草稿也作廢，不會發兩次。"""
    bot, line, client = env
    post(client, text_ev(GA, "U1", "訂單匯出沒有出貨日期"), text_ev(GA, "U3", "可以加庫存提醒嗎"))
    pipeline.digest(bot.db, bot.llm, bot.s, datetime(2026, 11, 21, 23, 30, tzinfo=TZ))
    a, b = issue_by_title(bot, "匯出缺出貨日期")["id"], issue_by_title(bot, "低庫存提醒")["id"]
    now = datetime(2026, 11, 22, 9, tzinfo=TZ)
    for iid in (a, b):
        pipeline.resolve_issue(bot.db, iid, "已修好", "訂單 → 匯出", now)
    # 模擬舊版留下的重複草稿：兩則都含 #a、#b，另一則只有 #a
    old1 = bot.db.add_announcement(GA, "2026-11-22", "舊的 1", [a], now)
    old2 = bot.db.add_announcement(GA, "2026-11-22", "舊的 2", [a, b], now)
    new = bot.db.add_announcement(GA, "2026-11-23", "新的", [a, b], now)
    other = bot.db.add_announcement(GB, "2026-11-23", "別的群組", [a], now)
    assert set(pipeline.dedupe_drafts(bot.db, now)) == {old1, old2}
    assert bot.db.announcement(new)["status"] == "draft" and bot.db.announcement(other)["status"] == "draft"
    # LINE /approve 全部：同一個群組只發一次
    extra = bot.db.add_announcement(GA, "2026-11-22", "又一則舊的", [b], now)
    assert bot.db.announcement(extra)["id"] > new                  # 編號比較新，但內容已包含在待發草稿裡
    pipeline.send_announcements(bot.db, line, now)
    assert sum(1 for to, _ in line.pushes if to == GA) == 1
    assert bot.db.announcement(new)["status"] == "sent" and bot.db.announcement(extra)["status"] == "replaced"
    bot.s.admin_web_password = "pw"
    client.post("/admin/login", data={"password": "pw"}, headers={"origin": "http://testserver"})
    assert "已被新草稿取代" in client.get("/admin/announcements").text


def test_daily_update_sync_api_and_tab(env):
    """每日更新：Mac 工具取狀態與指令 → 上傳每日更新報告 → 已解決直接標記完成、新功能依日期記錄、無更新也記一筆。"""
    bot, line, client = env
    bot.s.task_token = "tok"
    H = {"x-task-token": "tok"}
    post(client, text_ev(GA, "U1", "訂單匯出沒有出貨日期"), text_ev(GA, "U3", "可以加庫存提醒嗎"))
    pipeline.digest(bot.db, bot.llm, bot.s, datetime(2026, 11, 21, 23, 30, tzinfo=TZ))
    bot.now = lambda: datetime(2026, 12, 7, 9, 0, tzinfo=TZ)
    export, stock = issue_by_title(bot, "匯出缺出貨日期"), issue_by_title(bot, "低庫存提醒")
    sid = export["system_id"]
    # 沒帶密碼／密碼錯 → 擋下
    assert client.get("/sync/status").status_code == 403
    assert client.get("/sync/status", headers={"x-task-token": "bad"}).status_code == 403
    st = client.get("/sync/status", headers=H).json()["systems"]
    me = next(s for s in st if s["id"] == sid)
    assert me["open"] == 2 and me["unchecked"] == 2 and me["last_version"] == ""
    prompt = client.get(f"/sync/prompt/{sid}?since=825b011a&head=9f3e21a';rm", headers=H).text
    assert "git log 825b011a..9f3e21a" in prompt and "# 每日更新報告" in prompt and f"#{export['id']}" in prompt
    assert ";rm" not in prompt                                         # 只接受 commit 編號
    md = f"""# 每日更新報告
- 系統：{sid}
- 日期：2026-12-07
- commit 範圍：825b011a..9f3e21a
- 檢查版本：9f3e21a

## 已解決的問題
### #{export['id']} 匯出缺出貨日期
- 怎麼解：匯出 Excel 多了出貨日期欄位
- 在哪裡：訂單管理 → 匯出 Excel
- 判斷依據：OrderExport.php
- commit：9f3e21a

## 部分解決的問題
（無）

## 新功能
### 1. 排班表可匯出 Excel
- 說明：排班表可以匯出成 Excel
- 在哪裡：排班 → 匯出

## 其他修改
（無）
"""
    r = client.post("/sync/report", content=md.encode("utf-8"), headers=H).json()
    assert r["ok"] and r["resolved"] == [export["id"]] and r["features"] == 1
    i = bot.db.issue(export["id"])
    assert i["status"] == "resolved" and i["resolution_location"] == "訂單管理 → 匯出 Excel"
    assert json.loads(bot.db.issue(stock["id"])["code_check"])["version"] == "9f3e21a"   # 其他問題記下已比對
    me = next(s for s in client.get("/sync/status", headers=H).json()["systems"] if s["id"] == sid)
    assert me["last_version"] == "9f3e21a" and me["unchecked"] == 0 and me["open"] == 1
    # 隔天沒有更新：工具不呼叫 Claude Code，只上傳一筆無更新
    bot.now = lambda: datetime(2026, 12, 8, 9, 0, tzinfo=TZ)
    none = f"# 每日更新報告\n- 系統：{sid}\n- 日期：2026-12-08\n- commit 範圍：無更新\n- 檢查版本：9f3e21a\n"
    r = client.post("/sync/report", content=none.encode("utf-8"), headers=H).json()
    assert r["ok"] and "今日無更新" in r["summary"]
    # 後台「每日更新」
    bot.s.admin_web_password = "pw"
    origin = {"origin": "http://testserver"}
    client.post("/admin/login", data={"password": "pw"}, headers=origin)
    page = client.get("/admin/daily?month=2026-12").text
    assert "12/7（一）" in page and "排班表可匯出 Excel" in page and "訂單管理 → 匯出 Excel" in page
    assert "12/8（二）" in page and "今日無更新" in page and "沒有執行比對" in page   # 12/1～12/6 沒有執行
    assert "本月：解決 1 題・新功能 1 項" in page
    assert "產生群組公告" in client.get("/admin/issues?stage=fixed").text         # 已解決的進入待公告
    # 手動上傳也可以（備用）
    page = client.post("/admin/fixes/check", data={"md": md.replace("2026-12-07", "2026-12-08")}, headers=origin).text
    assert "每日更新報告" in page and "確認套用" in page
    assert client.post("/sync/report", content=b"# not a report", headers=H).json()["ok"] is False


def test_daily_page_flags_system_without_result(env, tmp_path):
    """每日更新頁：那天有執行比對，但某套系統沒有結果（工具在那套失敗）要標出來，不能悄悄不見。"""
    from feedbackbot.systems import Systems
    bot, line, client = env
    (tmp_path / "systems.json").write_text(json.dumps([
        {"id": "daycare", "name": "日照系統", "repo": "hokiya/daycare"},
        {"id": "pharma", "name": "藥師雜誌", "repo": "hokiya/pharma"},
        {"id": "local", "name": "沒有程式庫"},
    ], ensure_ascii=False), encoding="utf-8")
    bot.s.systems_file = str(tmp_path / "systems.json")
    bot.systems = Systems.from_settings(bot.s)
    now = datetime(2026, 11, 25, 21, 0, tzinfo=TZ)
    pipeline.apply_daily_report(bot.db, bot.systems,
                                "# 每日更新報告\n- 系統：pharma\n- 日期：2026-11-25\n- commit 範圍：無更新\n- 檢查版本：abc1234\n", now)
    bot.s.admin_web_password = "pw"
    client.post("/admin/login", data={"password": "pw"}, headers={"origin": "http://testserver"})
    html = client.get("/admin/daily?month=2026-11").text
    assert "藥師雜誌：無更新" in html and "日照系統：沒有比對結果" in html and "沒有程式庫：沒有比對結果" not in html
    assert html.count("沒有比對結果") == 1          # 沒執行比對的日子不標


def test_daily_catches_up_after_skipped_days(env):
    """幾天沒比對：起點是上次「每日更新」比對的版本（不被系統更新報告推進）、提示要列每一天的修改、
    之前已經列過的新功能不重複列。"""
    bot, line, client = env
    sid = bot.systems.ids()[0]
    day1 = datetime(2026, 12, 1, 21, 0, tzinfo=TZ)

    def daily(date, rng, version, features):
        body = "\n".join(f"### {n}. {t}\n- 說明：{t}\n- 修改日期：{date}" for n, t in enumerate(features, 1)) or "（無）"
        return (f"# 每日更新報告\n- 系統：{sid}\n- 日期：{date}\n- commit 範圍：{rng}\n- 檢查版本：{version}\n\n"
                f"## 已解決的問題\n（無）\n\n## 部分解決的問題\n（無）\n\n## 新功能\n{body}\n\n## 其他修改\n（無）\n")

    pipeline.apply_daily_report(bot.db, bot.systems, daily("2026-12-01", "a1..b2", "b2", ["排班表匯出 Excel"]), day1)
    assert pipeline.last_compared(bot.db, sid) == "b2"
    # 中間有人上傳「系統更新報告」把 last_update_commit 推到 c3：每日更新的起點仍是 b2
    bot.db.set_kv(f"last_update_commit:{sid}", "c3")
    assert next(x for x in pipeline.sync_status(bot.db, bot.systems) if x["id"] == sid)["last_version"] == "b2"
    assert "上次比對的版本：b2" in pipeline.team_prompt(bot.db, bot.systems, [sid], day1)
    prompt = pipeline.daily_prompt(bot.db, bot.systems, sid, "b2", "d4", day1)
    assert "跨好幾天" in prompt and "每一天的修改都要列" in prompt
    # 12/9 才再比對：12/2～12/8 的新功能列在 12/9；12/1 已列過的不重複
    day9 = datetime(2026, 12, 9, 21, 0, tzinfo=TZ)
    pipeline.apply_daily_report(bot.db, bot.systems, daily("2026-12-09", "b2..d4", "d4",
                                ["排班表匯出Excel", "個案照片上傳", "請假提醒視窗"]), day9)
    titles = [x["title"] for x in bot.db.daily("2026-12-09", sid)["features"]]
    assert titles == ["個案照片上傳", "請假提醒視窗"]
    assert pipeline.last_compared(bot.db, sid) == "d4"


def test_daily_same_version_ignores_old_features(env):
    """沒有新 commit（版本和上次比對的一樣）只是重新檢查問題時，Claude 若自己看了舊的 commit、
    把一個月前的修改又列成新功能，不要記到今天；補比對（--days）才照列。"""
    bot, line, client = env
    sid = bot.systems.ids()[0]

    def daily(date, rng, version, features, extra=""):
        body = "\n".join(f"### {n}. {t}\n- 說明：{t}" for n, t in enumerate(features, 1)) or "（無）"
        return (f"# 每日更新報告\n- 系統：{sid}\n{extra}- 日期：{date}\n- commit 範圍：{rng}\n- 檢查版本：{version}\n\n"
                f"## 已解決的問題\n（無）\n\n## 部分解決的問題\n（無）\n\n## 新功能\n{body}\n\n## 其他修改\n（無）\n")

    d26 = datetime(2026, 12, 26, 10, 0, tzinfo=TZ)
    pipeline.apply_daily_report(bot.db, bot.systems, daily("2026-12-26", "2972f58a..4c269c5f", "4c269c5f",
                                ["照顧日誌強化"]), d26)
    d28 = datetime(2026, 12, 28, 10, 0, tzinfo=TZ)
    res = pipeline.apply_daily_report(bot.db, bot.systems, daily("2026-12-28", "93f723dc..4c269c5f", "4c269c5f",
                                      ["電子簽署（契約書範本）", "回饋問題修正：回到頂端按鈕"]), d28)
    assert res.ok and res.features == 0 and any("上次已經比對過" in w for w in res.warnings)
    day = bot.db.daily("2026-12-28", sid)
    assert day["features"] == [] and day["no_update"] and day["range"] == ""
    # 補比對：版本沒變也照列（之前列過的仍略過）
    res = pipeline.apply_daily_report(bot.db, bot.systems, daily("2026-12-28", "93f723dc..4c269c5f", "4c269c5f",
                                      ["照顧日誌強化", "電子簽署（契約書範本）"], "- 補比對：最近 30 天\n"), d28)
    assert res.features == 1
    assert [x["title"] for x in bot.db.daily("2026-12-28", sid)["features"]] == ["電子簽署（契約書範本）"]


def test_team_download_and_multi_system_upload(env, tmp_path):
    """協作：後台下載未解決問題（給 Claude 的指示）→ 夥伴的 Claude 產生多個系統的報告 → 一次上傳，記下修改人與日期。"""
    bot, line, client = env
    (tmp_path / "systems.json").write_text(json.dumps([
        {"id": "daycare", "name": "日照系統", "repo": "hokiya/daycare"},
        {"id": "pharma", "name": "藥師雜誌", "repo": "hokiya/pharma"},
    ], ensure_ascii=False), encoding="utf-8")
    bot.s.systems_file = str(tmp_path / "systems.json")
    from feedbackbot.systems import Systems
    bot.systems = Systems.from_settings(bot.s)
    bot.llm.system_for = {"匯出": "daycare", "庫存": "daycare"}
    post(client, text_ev(GA, "U1", "訂單匯出沒有出貨日期"), text_ev(GA, "U3", "可以加庫存提醒嗎"))
    pipeline.digest(bot.db, bot.llm, bot.s, datetime(2026, 11, 21, 23, 30, tzinfo=TZ))
    bot.now = lambda: datetime(2026, 12, 7, 9, 0, tzinfo=TZ)
    export, stock = issue_by_title(bot, "匯出缺出貨日期"), issue_by_title(bot, "低庫存提醒")
    sid = export["system_id"]
    other = next(x for x, _ in bot.systems.options() if x != sid)
    bot.s.admin_web_password = "pw"
    origin = {"origin": "http://testserver"}
    client.post("/admin/login", data={"password": "pw"}, headers=origin)
    assert "協作夥伴用自己的 Claude 比對" in client.get("/admin/daily").text
    r = client.get("/admin/daily/issues.md")
    assert r.status_code == 200 and "attachment" in r.headers["content-disposition"]
    assert f"#{export['id']}" in r.text and "git pull" in r.text and "修改人" in r.text and other in r.text
    one = client.get(f"/admin/daily/issues.md?system={sid}").text
    assert f"代號 {sid}" in one and f"代號 {other}" not in one
    assert client.get("/admin/daily/issues.md?system=nope").status_code == 404
    md = f"""好的，以下是比對結果：

```markdown
# 每日更新報告
- 系統：{sid}
- 日期：2026-12-07
- commit 範圍：825b011a..9f3e21a
- 檢查版本：9f3e21a

## 已解決的問題
### #{export['id']} 匯出缺出貨日期
- 怎麼解：匯出 Excel 多了出貨日期欄位
- 在哪裡：訂單管理 → 匯出 Excel
- 修改人：王小明
- 修改日期：2026-12-05
- 判斷依據：OrderExport.php
- commit：9f3e21a

## 新功能
### 1. 排班表可匯出 Excel
- 說明：排班表可以匯出成 Excel
- 在哪裡：排班 → 匯出
- 修改人：陳大華
- 修改日期：2026-12-06
```

# 每日更新報告
- 系統：{other}
- 日期：2026-12-07
- commit 範圍：無更新
- 檢查版本：abc1234

## 已解決的問題
（無）
"""
    page = client.post("/admin/fixes/check", data={"md": md}, headers=origin).text
    assert "2 個系統" in page and "王小明" in page and "確認套用" in page
    r = client.post("/admin/daily/apply", data={"md": md}, headers=origin, follow_redirects=False)
    assert r.status_code == 303
    i = bot.db.issue(export["id"])
    assert i["status"] == "resolved" and i["fixed_by"] == "王小明" and i["fixed_on"] == "2026-12-05"
    assert "王小明" in client.get(f"/admin/issues/{export['id']}").text
    assert bot.db.daily("2026-12-07", other)["no_update"]
    page = client.get("/admin/daily?month=2026-12").text
    assert "王小明" in page and "陳大華" in page and "王小明・2026-12-05" in page and page.index("✨ 新功能") > page.index("✅ 解決的問題")
    pipeline.reopen_issue(bot.db, export["id"], bot.now())
    assert not bot.db.issue(export["id"]).get("fixed_by")
    bad = client.post("/admin/fixes/check", data={"md": "# 每日更新報告\n- 日期：2026-12-07\n"}, headers=origin).text
    assert "還不能套用" in bad


def test_manual_issue_and_batch_announcement(env, tmp_path):
    """手動新增問題（勾選系統）；公告頁勾選多個待公告問題＋新功能 → 依系統／子系統整理成一則公告發送，或整批標記已公告。"""
    from feedbackbot.systems import Systems
    bot, line, client = env
    (tmp_path / "systems.json").write_text(json.dumps([
        {"id": "daycare", "name": "福氣智慧照顧系統（日照／A個管）", "repo": "hokiya/daycare",
         "products": [{"name": "HR人事系統", "keywords": ["排班", "請假"]}, {"name": "日照系統", "keywords": ["匯出", "日照"]}]},
        {"id": "pharma", "name": "藥師雜誌", "repo": "hokiya/pharma"},
    ], ensure_ascii=False), encoding="utf-8")
    bot.s.systems_file = str(tmp_path / "systems.json")
    bot.systems = Systems.from_settings(bot.s)
    bot.llm.system_for = {"匯出": "daycare", "庫存": "daycare"}
    post(client, text_ev(GA, "U1", "訂單匯出沒有出貨日期"), text_ev(GB, "U2", "可以加庫存提醒嗎"))
    pipeline.digest(bot.db, bot.llm, bot.s, datetime(2026, 11, 21, 23, 30, tzinfo=TZ))
    bot.now = lambda: datetime(2026, 12, 7, 9, 0, tzinfo=TZ)
    export, stock = issue_by_title(bot, "匯出缺出貨日期"), issue_by_title(bot, "低庫存提醒")
    bot.s.admin_web_password = "pw"
    origin = {"origin": "http://testserver"}
    client.post("/admin/login", data={"password": "pw"}, headers=origin)
    # 手動新增：勾兩個系統 → 兩個問題
    assert "➕ 新增問題" in client.get("/admin/issues").text
    assert client.post("/admin/issues/new", data={"title": "x", "systems": []}, headers=origin).status_code == 400
    r = client.post("/admin/issues/new", data={"title": "登入頁太慢", "detail": "早上很慢", "kind": "bug",
                                               "systems": ["daycare", "pharma"], "next": "/admin/issues"},
                    headers=origin, follow_redirects=False)
    assert r.status_code == 303
    manual = [i for i in bot.db.all_issues() if i["title"] == "登入頁太慢"]
    assert sorted(i["system_id"] for i in manual) == ["daycare", "pharma"] and all(i["manual"] for i in manual)
    assert "登入頁太慢" in client.get("/admin/issues?stage=todo&days=all").text
    client.post("/admin/issues/new", data={"title": "請假單沒有通知", "systems": ["daycare"], "group": GA}, headers=origin)
    leave = issue_by_title(bot, "請假單沒有通知")
    assert bot.db.issue_groups(leave["id"]) == [GA]
    # 手動新增的問題可以改提出單位（改成未指定、再改回）
    assert "改提出單位" in client.get(f"/admin/issues/{leave['id']}").text
    client.post(f"/admin/issues/{leave['id']}/manual", data={"action": "unit", "group": ""}, headers=origin)
    assert bot.db.issue_groups(leave["id"]) == []
    client.post(f"/admin/issues/{leave['id']}/manual", data={"action": "unit", "group": GA}, headers=origin)
    assert bot.db.issue_groups(leave["id"]) == [GA]
    client.post(f"/admin/issues/{manual[0]['id']}/manual", data={"action": "unit", "group": GB}, headers=origin)
    assert bot.db.issue_groups(manual[0]["id"]) == [GB]                      # 原本沒有單位 → 建一筆回饋
    client.post(f"/admin/issues/{manual[0]['id']}/manual", data={"action": "unit", "group": ""}, headers=origin)
    assert bot.db.issue_groups(manual[0]["id"]) == []
    # 單位報表：手動新增的問題也列入（沒指定單位的另列「手動新增」；有指定單位的列在該單位、標示手動新增）
    rep = client.get("/admin/unit-report?period=month&date=2026-12").text
    assert "手動新增（未指定單位）" in rep and "登入頁太慢" in rep and "請假單沒有通知" in rep and "➕ 手動新增" in rep
    # 群組收集來的問題改為手動新增（從原單位移出）→ 單位報表改列在手動新增；可改回
    page = client.get(f"/admin/issues/{stock['id']}").text
    assert "改為手動新增" in page
    client.post(f"/admin/issues/{stock['id']}/manual", data={"action": "on"}, headers=origin)
    assert bot.db.issue_groups(stock["id"]) == [] and bot.db.issue(stock["id"])["manual"]
    assert pipeline.announcement_groups(bot.db, stock["id"]) == []
    page = client.get(f"/admin/issues/{stock['id']}").text
    assert "改回群組提出" in page and "原本來自" in page
    from feedbackbot.admin import build_unit_report
    r0 = build_unit_report(bot.db, bot.systems, bot.now(), "month", "2026-11")
    gb = next((u for u in r0["units"] if u["id"] == GB), None)
    assert not gb or not any(x["issue_id"] == stock["id"] for x in gb["asked"])
    client.post(f"/admin/issues/{stock['id']}/manual", data={"action": "off"}, headers=origin)
    assert bot.db.issue_groups(stock["id"]) == [GB] and not bot.db.issue(stock["id"])["manual"]
    # 不收集的群組：列在最後、標記不統計，不算進總數
    bot.db.set_group_mode(GB, "off")
    r1 = build_unit_report(bot.db, bot.systems, bot.now(), "month", "2026-11")
    assert r1["units"][-1]["id"] == GB and r1["units"][-1]["excluded"]
    assert r1["total_asked"] == sum(len(u["asked"]) for u in r1["units"] if u["id"] != GB)
    assert "不收集・不統計" in client.get("/admin/unit-report?period=month&date=2026-11").text
    bot.db.set_group_mode(GB, "full")
    # 都處理完
    for i in manual + [export, stock, leave]:
        pipeline.resolve_issue(bot.db, i["id"], f"修好了 {i['title']}", "首頁", bot.now())
    bot.db.set_daily("2026-12-06", "daycare", {"features": [{"title": "排班表可匯出 Excel", "how": "可匯出", "where": "排班 → 匯出",
                                                             "commits": []}], "resolved": [], "partial": [], "others": []})
    page = client.get("/admin/announcements").text
    for t in ("登入頁太慢", "匯出缺出貨日期", "低庫存提醒", "排班表可匯出 Excel", "整理成一則公告"):
        assert t in page
    fkey = "2026-12-06|daycare|排班表可匯出 Excel"
    # 整理成一則公告
    assert 'name="prod_' in page and '<option value="daycare|日照系統" selected>' in page      # 猜子系統，可以改選
    page = client.post("/admin/announcements/compose", data={
        "ids": [export["id"], manual[0]["id"], manual[1]["id"], stock["id"]], "features": [fkey],
        f"prod_{manual[0]['id']}": "daycare|HR人事系統", f"prod_{stock['id']}": "pharma",   # 系統判斷錯 → 改到藥師雜誌
        "action": "compose"}, headers=origin).text
    assert "已修正" in page and "新功能" in page and "排班表可匯出 Excel" in page and f'value="{GA}" checked' in page
    body = page.split("<textarea")[1].split("</textarea>")[0]
    hr, day, ph = body.index("【HR人事系統】"), body.index("【日照系統】"), body.index("【藥師雜誌】")
    assert hr < day < ph                                                     # 依系統、子系統分段
    assert body.index("登入頁太慢") > hr and body.index("排班表可匯出 Excel") > hr and day < body.index("匯出缺出貨日期") < ph
    assert "→ 修好了 匯出缺出貨日期" in body                                   # 問題＋怎麼解決
    assert bot.db.issue(manual[0]["id"])["product"] == "HR人事系統"              # 選過的記住
    assert bot.db.issue(stock["id"])["system_id"] == "pharma" and body.index("低庫存提醒") > ph
    assert all(f["system_id"] == "pharma" for f in bot.db.issue_feedback(stock["id"]))
    text = "各位好：匯出已修好、新增排班匯出"
    r = client.post("/admin/announcements/send-batch", data={"text": text, "groups": [GA, GB],
                    "ids": [export["id"], manual[0]["id"]], "features": [fkey], "action": "send"},
                    headers=origin, follow_redirects=False)
    assert r.status_code == 303
    assert [x for x in line.pushes if x[1] == text] and {x[0] for x in line.pushes if x[1] == text} == {GA, GB}
    assert bot.db.issue(export["id"])["announced_at"] and bot.db.issue(manual[0]["id"])["announced_at"]
    page = client.get("/admin/announcements").text
    assert "排班表可匯出 Excel" not in page.split("公告草稿與紀錄")[0]
    assert f"#{export['id']} 匯出缺出貨日期" not in page.split("公告草稿與紀錄")[0]
    # 每日更新再跑一次也不會把已公告的新功能找回來
    assert "排班表可匯出 Excel" in client.get("/admin/daily?month=2026-12").text
    # 整理頁「不發送，只標記已公告」→ 留紀錄（文字、問題、勾選的群組、誰標記）
    n = len(line.pushes)
    client.cookies.set("fbot_author", "Eva")
    client.post("/admin/announcements/send-batch", data={"text": "已在電話中告知", "groups": [GB], "ids": [stock["id"]],
                                                         "action": "mark"}, headers=origin)
    rec = [a for a in bot.db.announcements() if a["status"] == "marked"]
    assert len(rec) == 1 and rec[0]["group_id"] == GB and rec[0]["text"] == "已在電話中告知" and rec[0]["author"] == "Eva"
    assert json.loads(rec[0]["issue_ids"]) == [stock["id"]] and bot.db.issue(stock["id"])["announced_at"]
    # 公告頁直接「標記已公告」也留紀錄（附整理好的文字、不指定群組）
    client.post("/admin/announcements/compose", data={"ids": [manual[1]["id"], leave["id"]], "action": "mark"},
                headers=origin)
    assert len(line.pushes) == n
    rec = [a for a in bot.db.announcements() if a["status"] == "marked"]
    assert len(rec) == 2 and any(a["group_id"] == "" and "請假單沒有通知" in a["text"] for a in rec)
    page = client.get("/admin/announcements").text
    assert "沒有待公告的問題" in page and "只標記已公告（未由 David 發送）" in page and "（未指定群組）" in page
    assert "已在電話中告知" in page
    assert "產生群組公告" not in client.get("/admin/issues?stage=fixed&days=all").text
    # 舊版標記已公告時沒留紀錄 → 打開公告頁自動補記（只補一次）
    for a in bot.db.announcements():
        if a["status"] == "marked":
            bot.db.s.update("announcements", a["id"], {"status": "replaced"})   # 模擬舊版：沒有紀錄
    client.get("/admin/announcements")
    rec = [a for a in bot.db.announcements() if a["status"] == "marked"]
    assert rec and all(a["author"] == "（補記）" for a in rec)
    assert {i for a in rec for i in json.loads(a["issue_ids"])} >= {stock["id"], manual[1]["id"], leave["id"]}
    client.get("/admin/announcements")
    assert len([a for a in bot.db.announcements() if a["status"] == "marked"]) == len(rec)
        # 已公告的不會再由每天早上的流程產生草稿
    pipeline.prepare_announcements(bot.db, bot.llm, bot.s, bot.now(), systems=bot.systems)
    assert not bot.db.drafts()
    # 改回待處理 → 公告標記清掉
    pipeline.reopen_issue(bot.db, stock["id"], bot.now())
    assert not bot.db.issue(stock["id"]).get("announced_at")


def test_david_sync_token_does_not_hang(monkeypatch):
    """Mac 工具取上傳密碼：gcloud 登入過期卡住時，要給看得懂的提示（不是一長串 Traceback）；指令不會停下來等看不到的輸入。"""
    import importlib.util
    import subprocess
    spec = importlib.util.spec_from_file_location("david_sync", Path(__file__).parent.parent / "tools" / "david_sync.py")
    ds = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ds)
    monkeypatch.delenv("DAVID_TOKEN", raising=False)
    code, out, _ = ds.run(["cat"], timeout=5)          # 讀 stdin 的指令：接 /dev/null，立刻結束
    assert code == 0 and out == ""

    def slow(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, 60)
    monkeypatch.setattr(ds, "run", slow)
    with pytest.raises(SystemExit) as e:
        ds.get_token("hokiyachatbot")
    assert "gcloud auth login" in str(e.value) and "60 秒" in str(e.value)
    monkeypatch.setattr(ds, "run", lambda cmd, **kw: (1, "", "ERROR: Reauthentication failed. cannot prompt during non-interactive execution."))
    with pytest.raises(SystemExit) as e:
        ds.get_token("hokiyachatbot")
    assert "Reauthentication" in str(e.value) and "gcloud auth login" in str(e.value)
    monkeypatch.setenv("DAVID_TOKEN", " abc ")
    assert ds.get_token("hokiyachatbot") == "abc"
    assert ds.claude_login_expired("Failed to authenticate: this login reached its time limit and cannot be renewed. "
                                   "Run `claude auth login` to sign in again")
    assert not ds.claude_login_expired("Error: something else went wrong")


def test_david_sync_tool_checks_git_folders(tmp_path):
    """Mac 工具：找出系統資料夾、從 origin 判斷 Bitbucket 位置、檢查能不能更新、抽出報告。"""
    import importlib.util
    spec = importlib.util.spec_from_file_location("david_sync", Path(__file__).parent.parent / "tools" / "david_sync.py")
    ds = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ds)
    remote = tmp_path / "remote.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "master", str(remote))
    ws = tmp_path / "workspace office"
    ws.mkdir()
    a = ws / "line-hokiya-survey"
    _git(ws, "clone", "-q", str(remote), str(a))
    for k, v in (("user.email", "t@example.com"), ("user.name", "t")):
        _git(a, "config", k, v)
    (a / "a.txt").write_text("1", encoding="utf-8")
    _git(a, "add", "-A")
    _git(a, "commit", "-q", "-m", "init")
    _git(a, "push", "-q", "origin", "master")
    _git(a, "remote", "set-url", "origin", "https://user:secret@bitbucket.org/hokiya/line-hokiya-survey.git")
    slug, shown = ds.repo_slug(a)
    assert slug == "hokiya/line-hokiya-survey" and "secret" not in shown
    _git(a, "remote", "set-url", "origin", str(remote))
    (ws / "not-git").mkdir()
    assert ds.find_repos(ws) == [a]
    deep = ws / "福氣科技" / "hokiya" / "pharma-journal"                # 放在更深的資料夾也找得到
    deep.mkdir(parents=True)
    _git(deep, "init", "-q")
    (deep / "node_modules" / "x").mkdir(parents=True)                # 不會進去 repo 裡面找
    _git(deep / "node_modules" / "x", "init", "-q")
    assert ds.find_repos(ws) == [a, deep]
    import shutil
    shutil.rmtree(ws / "福氣科技")
    assert ds.fetch(a)[0]
    main = ds.main_ref(a)
    assert main == "origin/master" and "已是最新" in ds.describe(ds.inspect(a, main))
    # 遠端有新 commit → 會更新
    b = tmp_path / "other"
    _git(tmp_path, "clone", "-q", str(remote), str(b))
    for k, v in (("user.email", "t@example.com"), ("user.name", "t")):
        _git(b, "config", k, v)
    (b / "b.txt").write_text("2", encoding="utf-8")
    _git(b, "add", "-A")
    _git(b, "commit", "-q", "-m", "feat")
    _git(b, "push", "-q", "origin", "master")
    ds.fetch(a)
    assert "1 個新 commit → 會更新" in ds.describe(ds.inspect(a, main))
    # 兩邊都有新 commit → 不會合併，提醒手動合併
    (a / "c.txt").write_text("3", encoding="utf-8")
    _git(a, "add", "-A")
    _git(a, "commit", "-q", "-m", "local")
    notes, warns = ds.update_workspace(a, main)
    assert any("手動合併" in w for w in warns)
    assert ds.extract_report("好的，以下是報告：\n```markdown\n# 每日更新報告\n- 系統：x\n```").startswith("# 每日更新報告\n- 系統：x")
    assert ds.extract_report("沒有報告") == ""


def test_daily_report_pushed_at_and_classify_rules(env):
    """每日更新：commit 都要歸類（不是收集的問題 → 新功能），每項記下「更新到 Bitbucket」的時間並顯示在後台。"""
    bot, line, client = env
    bot.s.task_token = "tok"
    H = {"x-task-token": "tok"}
    post(client, text_ev(GA, "U1", "訂單匯出沒有出貨日期"))
    pipeline.digest(bot.db, bot.llm, bot.s, datetime(2026, 11, 21, 23, 30, tzinfo=TZ))
    bot.now = lambda: datetime(2026, 12, 11, 9, 0, tzinfo=TZ)
    export = issue_by_title(bot, "匯出缺出貨日期")
    sid = export["system_id"]
    prompt = client.get(f"/sync/prompt/{sid}?since=825b011a&head=9f3e21a", headers=H).text
    assert "每個 commit 都要歸到報告的某一項" in prompt and "不是收集到的問題" in prompt and "一律列在「新功能」" in prompt
    assert "- 更新到 Bitbucket：" in prompt and "工具會自動依 commit 填上" in prompt
    team = pipeline.team_prompt(bot.db, bot.systems, [sid], bot.now())
    assert "一律列在「新功能」" in team and "--ancestry-path --first-parent" in team   # 夥伴的 Claude 自己算時間
    # 夥伴的 Claude 一律比對 Bitbucket 主分支：已合併的分支切回 master，開發中的分支用暫時的 worktree
    assert "一律以 Bitbucket 的主分支為準" in team and "git merge-base --is-ancestor HEAD origin/master" in team
    assert f"git worktree add --detach ../david-check-{{系統代號}} origin/master" in team and "git worktree remove" in team
    assert "從分岔點" in team
    md = f"""# 每日更新報告
- 系統：{sid}
- 日期：2026-12-11
- commit 範圍：825b011a..9f3e21a
- 檢查版本：9f3e21a

## 已解決的問題
### #{export['id']} 匯出缺出貨日期
- 怎麼解：匯出 Excel 多了出貨日期欄位
- 在哪裡：訂單管理 → 匯出 Excel
- 修改人：becca
- 修改日期：2026-12-10
- commit：9f3e21a
- 更新到 Bitbucket：2026-12-10 15:00

## 新功能
### 1. 修正：個管員今日動態打不開
- 說明：點進去不會再出現錯誤畫面
- commit：06b29c01
- 更新到 Bitbucket：2026-12-10 11:30

## 其他修改
### 1. 更新說明文件
- 說明：補充文件
- commit：1652e80b
- 更新到 Bitbucket：（不確定）
"""
    r = client.post("/sync/report", content=md.encode("utf-8"), headers=H).json()
    assert r["ok"] and r["resolved"] == [export["id"]] and r["features"] == 1
    i = bot.db.issue(export["id"])
    assert i["pushed_at"] == "2026-12-10 15:00" and i["fixed_by"] == "becca"
    assert json.loads(i["code_check"])["pushed_at"] == "2026-12-10 15:00"
    assert any("2026-12-10 15:00 更新到 Bitbucket" in n["text"] for n in json.loads(i["notes"] or "[]"))
    day = bot.db.daily("2026-12-11", sid)
    assert day["features"][0]["pushed_at"] == "2026-12-10 11:30" and day["others"][0]["pushed_at"] == ""
    bot.s.admin_web_password = "pw"
    origin = {"origin": "http://testserver"}
    client.post("/admin/login", data={"password": "pw"}, headers=origin)
    page = client.get("/admin/daily?month=2026-12").text
    assert "⬆️ 更新到 Bitbucket：2026-12-10 15:00" in page and "⬆️ 更新到 Bitbucket：2026-12-10 11:30" in page
    assert "david_sync.py --days 30" in page and "結果自動上傳到這裡" in page and "切回 master" in page
    assert "⬆️ 更新到 Bitbucket：2026-12-10 15:00" in client.get(f"/admin/issues/{export['id']}").text
    assert "⬆️ 2026-12-10 11:30" in client.get("/admin/announcements").text
    pipeline.reopen_issue(bot.db, export["id"], bot.now())
    assert not bot.db.issue(export["id"]).get("pushed_at")


def test_david_sync_tool_branches_and_pushed_time(tmp_path):
    """Mac 同步工具：停在已合併的分支會切回 master；開發中的分支不動、改用獨立資料夾比對 Bitbucket 最新 master；
    補上每項進入 master 的時間（經由合併的算合併時間）。"""
    import importlib.util
    spec = importlib.util.spec_from_file_location("david_sync", Path(__file__).parent.parent / "tools" / "david_sync.py")
    d = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(d)
    d.WORKTREE_DIR = tmp_path / "wt"

    def sh(cwd, *a, date=None):
        e = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@x", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@x")
        if date:
            e.update(GIT_AUTHOR_DATE=date, GIT_COMMITTER_DATE=date)
        r = subprocess.run(["git", *a], cwd=cwd, env=e, capture_output=True, text=True)
        assert r.returncode == 0, (a, r.stderr)
        return r.stdout.strip()

    def commit(cwd, f, date):
        (Path(cwd) / f).write_text(f + date)
        sh(cwd, "add", ".")
        sh(cwd, "commit", "-qm", f, date=date)
        return sh(cwd, "rev-parse", "HEAD")

    remote, dev, ws = tmp_path / "remote.git", tmp_path / "dev", tmp_path / "ws"
    sh(tmp_path, "init", "-q", "--bare", "-b", "master", str(remote))
    sh(tmp_path, "clone", "-q", str(remote), str(dev))
    sh(dev, "checkout", "-qb", "master")
    commit(dev, "a", "2026-12-01T10:00:00+08:00")
    sh(dev, "push", "-q", "-u", "origin", "master")
    sh(tmp_path, "clone", "-q", str(remote), str(ws))
    # 在工作資料夾開分支修問題、推上去，經由合併進 master（像 Bitbucket 的 PR）；之後 master 又有直接推的 commit
    sh(ws, "checkout", "-qb", "fix/47")
    fix = commit(ws, "fix", "2026-12-09T08:53:00+08:00")
    sh(ws, "push", "-q", "-u", "origin", "fix/47")
    sh(dev, "fetch", "-q")
    sh(dev, "merge", "-q", "--no-ff", "origin/fix/47", "-m", "Merge PR", date="2026-12-09T15:00:00+08:00")
    direct = commit(dev, "b", "2026-12-10T11:30:00+08:00")
    sh(dev, "push", "-q")

    assert d.fetch(ws)[0]
    main = d.main_ref(ws)
    assert main == "origin/master"
    st = d.inspect(ws, main)
    assert st["will_switch"] and "會自動切回 master" in d.describe(st)
    notes, warns = d.update_workspace(ws, main)
    assert not warns and d.current_branch(ws) == "master" and d.rev(ws, "HEAD") == d.rev(ws, main)
    assert d.compare_dir(ws, main, "x") == (ws, False)              # 資料夾已是最新 master → 直接用
    assert d.fmt_time(d.landed_at(ws, fix[:8], main)) == "2026-12-09 15:00"     # 合併時間
    assert d.fmt_time(d.landed_at(ws, direct, main)) == "2026-12-10 11:30"      # 直接推的＝commit 時間
    assert d.since_version(ws, main, fix[:8]) == (fix[:8], "")
    assert "第一次比對" in d.since_version(ws, main, "")[1]
    since, note = d.since_version(ws, main, fix[:8], days=3650)
    assert "補比對" in note and since and since != fix[:8]   # --days：不管上次版本，從很久以前開始看

    # 正在開發、還沒合併的分支：不切換、不動，master 仍快轉；比對用獨立資料夾
    sh(ws, "checkout", "-qb", "feature/wip")
    wip = commit(ws, "wip", "2026-12-10T12:00:00+08:00")
    c3 = commit(dev, "c", "2026-12-11T09:00:00+08:00")
    sh(dev, "push", "-q")
    d.fetch(ws)
    assert not d.inspect(ws, main)["will_switch"]
    notes, warns = d.update_workspace(ws, main)
    assert warns and d.current_branch(ws) == "feature/wip" and d.rev(ws, "HEAD") == wip
    assert d.rev(ws, "master") == d.rev(ws, main)
    cwd, separate = d.compare_dir(ws, main, "x")
    assert separate and d.rev(cwd, "HEAD") == c3
    assert d.landed_at(ws, wip, main) == 0                          # 還沒進 master
    c4 = commit(dev, "d", "2026-12-11T10:00:00+08:00")
    sh(dev, "push", "-q")
    d.fetch(ws)
    assert d.rev(d.compare_dir(ws, main, "x")[0], "HEAD") == c4     # 比對資料夾跟著更新

    md = (f"# 每日更新報告\n- 系統：x\n\n## 已解決的問題\n### #9 標題\n- 怎麼解：好了\n- commit：{fix[:8]}, {c3[:8]}\n\n"
          f"## 新功能\n### 1. 功能\n- 說明：x\n- 更新到 Bitbucket：（舊的）\n- commit：{direct[:8]}\n\n### 2. 沒有 commit\n- 說明：y\n")
    out = d.fill_pushed(md, lambda cs: d.fmt_time(max(d.landed_at(ws, c, main) for c in cs)))
    assert "- 更新到 Bitbucket：2026-12-11 09:00" in out and "- 更新到 Bitbucket：2026-12-10 11:30" in out
    assert "（舊的）" not in out and out.count("更新到 Bitbucket") == 2
    assert d.clone_url("git@ssh.bitbucket.org:hokiya/children-care.git", "becca0330/hcare") == "git@ssh.bitbucket.org:becca0330/hcare.git"
    # 執行完列出進入待公告的問題與連結
    rep = "# 每日更新報告\n## 已解決的問題\n### #25 鄉鎮人力統計細分到村\n- 怎麼解：x\n## 部分解決的問題\n### #50 繳費證明\n"
    assert d.resolved_titles(rep) == {25: "鄉鎮人力統計細分到村"}
    steps = "\n".join(d.next_steps("https://x", [(25, "鄉鎮人力統計細分到村", "照顧系統")], 2))
    assert "1 題進入「待公告」" in steps and "https://x/admin/issues/25" in steps and "新功能 2 項" in steps
    assert "不用發公告" in "\n".join(d.next_steps("https://x", [], 0))


def test_upload_page_multiple_files_and_mixed_reports(env):
    """上傳報告：可以一次選好幾個 .md 檔；好幾份每日更新報告可以一起套用，其他種類混在一起會提醒分開上傳。"""
    bot, line, client = env
    bot.s.admin_web_password = "pw"
    origin = {"origin": "http://testserver"}
    client.post("/admin/login", data={"password": "pw"}, headers=origin)
    page = client.get("/admin/fixes/new").text
    assert 'type="file" multiple' in page and "loadReports" in page
    sid = next(x for x, _ in bot.systems.options())
    daily = f"# 每日更新報告\n- 系統：{sid}\n- 日期：2026-12-11\n- commit 範圍：無更新\n- 檢查版本：abc1234\n"
    two = client.post("/admin/fixes/check", data={"md": daily + "\n\n" + daily.replace("12-11", "12-10")}, headers=origin).text
    assert "每日更新報告：2 個系統" in two and "確認套用" in two and "不能一起套用" not in two
    mixed = client.post("/admin/fixes/check", data={"md": daily + "\n\n# 修改回報\n- 系統：x\n"}, headers=origin).text
    assert "這次放了 2 份報告，不能一起套用" in mixed and "確認套用" not in mixed
    fixes = client.post("/admin/fixes/check", data={"md": "# 修改回報\n- 系統：x\n\n# 問題檢查報告\n- 系統：x\n"}, headers=origin).text
    assert "不能一起套用" in fixes
