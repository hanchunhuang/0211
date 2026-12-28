"""每日循環：
1. digest()               每晚：萃取當天回饋 → 跨中心歸類（共同/單一）→ 查程式碼分析修改方式 → 產生日報
2. sync_commits()         讀取系統程式庫的新 commit，自動配對到已回報的問題並標記完成
   resolve_issue()        （或由管理者手動標記：怎麼改、改在哪裡）
3. prepare_announcements() 隔天早上：成效評估報告 + 為每個群組產生「已修正」公告草稿
4. send_announcements()   推播到群組（自動或經管理者 /approve）
"""
from __future__ import annotations

import json
import re
import logging
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .config import Settings
from .db import DB
from .llm import LLM
from .repo import CodeRepo
from . import fixreport
from .systems import UNKNOWN, Systems

log = logging.getLogger(__name__)
RUN_LOCK = threading.Lock()

KIND_ZH = {"bug": "錯誤", "feature": "新需求", "usability": "操作不便", "question": "使用疑問"}
STATUS_ZH = {"open": "待處理", "collected": "已歸納", "analyzed": "已分析", "merged": "已合併", "in_progress": "處理中", "resolved": "已完成", "wontfix": "不處理"}


def now_in(settings: Settings) -> datetime:
    return datetime.now(ZoneInfo(settings.timezone))


# ====================================================================== digest


@dataclass
class DigestResult:
    date: str
    new_feedback: int = 0
    touched_issue_ids: list[int] = field(default_factory=list)
    report_name: str | None = None
    admin_summary: str = ""


def _transcript(db: DB, rows: list, staff_ids: list[str] | None = None,
                files=None) -> tuple[str, list[tuple[int, bytes, str]]]:
    by_line_id = {r["line_message_id"]: r["id"] for r in rows if r["line_message_id"]}
    lines: list[str] = []
    images: list[tuple[int, bytes, str]] = []
    for r in rows:
        t = datetime.fromisoformat(r["created_at"]).strftime("%m/%d %H:%M")
        name = r["display_name"] or "使用者"
        if staff_ids and r["user_id"] in staff_ids:
            name += "（客服）"
        quote = ""
        if r["quoted_message_id"]:
            q = by_line_id.get(r["quoted_message_id"])
            quote = f"（回覆 #{q}）" if q else "（回覆較早的訊息）"
        if r["kind"] == "text":
            body = r["text"] or ""
        elif r["kind"] == "image":
            body = "[傳送了一張截圖]"
            got = files.read(r["image_ref"]) if (files is not None and r.get("image_ref")) else None
            if got:
                images.append((r["id"], got[0], got[1]))
        else:
            body = f"[{r['kind']}]"
        lines.append(f"#{r['id']} [{t}] {name}{quote}: {body}")
    return "\n".join(lines), images


def _resolve_systems(settings: Settings, repo: CodeRepo | None, systems: Systems | None) -> Systems:
    if systems is not None:
        return systems
    if repo is not None:
        return Systems.single(settings, repo)
    return Systems.from_settings(settings)


def _group_candidates(db: DB, systems: Systems, group_id: str) -> list[str]:
    g = db.group(group_id) or {}
    chosen = [x for x in (g.get("systems") or []) if systems.valid(x)]
    return chosen or systems.ids()


def digest(db: DB, llm: LLM, settings: Settings, now: datetime | None = None,
           repo: CodeRepo | None = None, files=None, systems: Systems | None = None) -> DigestResult:
    now = now or now_in(settings)
    day = now.strftime("%Y-%m-%d")
    res = DigestResult(date=day)
    systems = _resolve_systems(settings, repo, systems)
    with RUN_LOCK:
        # ---- 1. 每個群組各自萃取回饋，並判斷屬於哪個系統 ----
        for group_id, rows in db.unprocessed_messages().items():
            if db.is_excluded(group_id):
                db.mark_processed([r["id"] for r in rows])  # 設成不收集之前留下的訊息：不分析
                continue
            company = db.group_label(group_id)
            transcript, images = _transcript(db, rows, settings.staff_user_ids, files)
            valid_ids = {r["id"] for r in rows}
            cands = _group_candidates(db, systems, group_id)
            if any(r["kind"] in ("text", "image") for r in rows):
                # 手動模式不下載程式碼，只用 systems.json 的說明判斷系統
                catalog = systems.catalog(only=cands, with_readme=settings.code_analysis and len(cands) > 1)
                msg_time = {r["id"]: r["created_at"] for r in rows}
                extraction = llm.extract(company, transcript, images[: settings.max_images_per_group], catalog)
                for it in extraction.items:
                    ids = [i for i in it.message_ids if i in valid_ids]
                    sid = it.system if systems.valid(it.system) else (cands[0] if len(cands) == 1 else UNKNOWN)
                    asked = min((msg_time[i] for i in ids), default=None)  # 實際提問時間（報表用）
                    db.add_feedback(group_id=group_id, message_ids=ids, reporter=it.reporter, kind=it.kind,
                                    title=it.title, detail=it.detail, severity=it.severity,
                                    digest_date=day, now=now, system_id=sid, asked_at=asked)
                    res.new_feedback += 1
            db.mark_processed([r["id"] for r in rows])

        # ---- 2. 同一個系統內，跨單位歸類（找出共同問題）----
        touched: set[int] = set()
        by_system: dict[str, list[dict]] = {}
        for f in db.unlinked_feedback():
            by_system.setdefault(f.get("system_id") or UNKNOWN, []).append(f)
        for sid, new_fb in by_system.items():
            touched |= _cluster_system(db, llm, sid, new_fb, now)

        # ---- 3. 修改分析 ----
        # 預設（AUTO_ANALYZE=false）：不自動讀程式碼，等管理者在後台按「分析」或私訊 /analyze 編號
        summary_groups = {g["id"] for g in db.groups() if g.get("summary_only")}
        if settings.auto_analyze:
            pending = {i["id"] for i in db.open_issues() if i["status"] == "open" and not i.get("analysis")}
            targets = sorted(touched | pending)
        else:
            targets = sorted(touched)
        updated: set[str] = set()
        for issue_id in targets:
            issue = db.issue(issue_id)
            if issue["status"] in ("resolved", "wontfix", "in_progress"):
                continue
            # 只來自「只歸納不分析」群組的問題：不讀程式碼分析
            gids = set(db.issue_groups(issue_id))
            if gids and gids <= summary_groups:
                if issue["status"] == "open":
                    db.update_issue(issue_id, now, status="collected")
                continue
            if settings.auto_analyze:
                _analyze_issue(db, llm, settings, systems, issue_id, now, updated)
        res.touched_issue_ids = sorted(touched)

        # ---- 4. 日報 ----
        res.report_name = _write_digest_report(db, settings, res, now, systems)
        res.admin_summary = _admin_digest_summary(db, res, systems)
        return res


def _analyze_issue(db: DB, llm: LLM, settings: Settings, systems: Systems, issue_id: int, now: datetime,
                   updated: set[str]) -> None:
    """讀該系統的程式碼，分析這個問題怎麼改（最耗 AI 額度的一步）。"""
    issue = db.issue(issue_id)
    sid = issue.get("system_id") or UNKNOWN
    sys_repo = systems.repo(sid)
    if sys_repo is not None and sid not in updated and settings.repo_auto_update and sys_repo.exists():
        _safe_update(sys_repo)
        updated.add(sid)
    usable = sys_repo if (sys_repo is not None and sys_repo.exists()) else None
    analysis = llm.analyze(
        {"id": issue_id, "system": systems.name(sid), "title": issue["title"], "kind": issue["kind"],
         "summary": issue["summary"], "module": issue["module"]},
        _feedback_payload(db, issue_id), systems.context(sid), repo=usable,
        knowledge_file=systems.knowledge_file(sid))
    fields = {"analysis": analysis.model_dump(), "priority": analysis.priority, "analysis_requested": False}
    if issue["status"] in ("open", "collected", "analyzed"):
        fields["status"] = "analyzed"
    db.update_issue(issue_id, now, **fields)


def request_analysis(db: DB, issue_id: int, now: datetime) -> str:
    """管理者要求分析某個問題。回傳空字串＝已排入；否則回傳不能分析的原因。"""
    i = db.issue(issue_id)
    if not i:
        return "找不到這個問題編號"
    if i["status"] in ("resolved", "wontfix"):
        return "這個問題已經結案，不需要分析"
    db.update_issue(issue_id, now, analysis_requested=True)
    return ""


def analyze_requested(db: DB, llm: LLM, settings: Settings, now: datetime | None = None,
                      systems: Systems | None = None) -> str:
    """分析所有被要求分析的問題，回傳給管理者的摘要。"""
    now = now or now_in(settings)
    systems = _resolve_systems(settings, None, systems)
    done, failed = [], []
    with RUN_LOCK:
        updated: set[str] = set()
        for i in db.all_issues():
            if not i.get("analysis_requested") or i["status"] in ("resolved", "wontfix"):
                continue
            try:
                _analyze_issue(db, llm, settings, systems, i["id"], now, updated)
                done.append(i["id"])
            except Exception as e:  # noqa: BLE001
                log.exception("分析 #%s 失敗", i["id"])
                db.update_issue(i["id"], now, analysis_requested=False)
                failed.append(f"#{i['id']}：{str(e)[:120]}")
    lines = []
    for iid in done:
        iss = db.issue(iid)
        a = json.loads(iss["analysis"])
        files = "、".join(f["path"] for f in a.get("files_to_change", [])[:3])
        lines.append(f"🔍 #{iid} {iss['title']}（{systems.name(iss.get('system_id'))}）分析完成\n"
                     f"原因：{a['root_cause'][:120]}" + (f"\n檔案：{files}" if files else "")
                     + f"\n修改指示：/fix {iid}")
    if failed:
        lines.append("⚠️ 分析失敗：" + "；".join(failed))
    return "\n\n".join(lines) or "沒有等待分析的問題。"


def _cluster_system(db: DB, llm: LLM, sid: str, new_fb: list[dict], now: datetime) -> set[int]:
    """把同一個系統的新回饋，歸入既有問題或建立新問題。回傳有變動的問題編號。"""
    touched: set[int] = set()
    open_issues = [
        {"id": i["id"], "title": i["title"], "kind": i["kind"], "summary": i["summary"],
         "module": i["module"], "companies": [db.group_label(g) for g in db.issue_groups(i["id"])]}
        for i in db.open_issues() if (i.get("system_id") or UNKNOWN) == sid
    ]
    fb_payload = [
        {"feedback_id": f["id"], "company": db.group_label(f["group_id"]), "kind": f["kind"],
         "title": f["title"], "detail": f["detail"]}
        for f in new_fb
    ]
    clustering = llm.cluster(open_issues, fb_payload)
    open_ids = {i["id"] for i in open_issues}
    key_to_issue: dict[str, int] = {}
    new_by_key = {n.key: n for n in clustering.new_issues}
    assigned: set[int] = set()
    fb_by_id = {f["id"]: f for f in new_fb}
    for a in clustering.assignments:
        if a.feedback_id not in fb_by_id or a.feedback_id in assigned:
            continue
        if a.issue_id in open_ids:
            issue_id = a.issue_id
        elif a.new_issue_key in new_by_key:
            if a.new_issue_key not in key_to_issue:
                n = new_by_key[a.new_issue_key]
                key_to_issue[a.new_issue_key] = db.create_issue(n.title, n.kind, n.summary, n.module, now, system_id=sid)
            issue_id = key_to_issue[a.new_issue_key]
        else:
            continue
        db.link_feedback(a.feedback_id, issue_id)
        assigned.add(a.feedback_id)
        touched.add(issue_id)
    # 模型漏掉的回饋：自成一個新問題，確保不遺失
    for fid, f in fb_by_id.items():
        if fid not in assigned:
            issue_id = db.create_issue(f["title"], f["kind"], f["detail"], None, now, system_id=sid)
            db.link_feedback(fid, issue_id)
            touched.add(issue_id)
    return touched


def _feedback_payload(db: DB, issue_id: int) -> list[dict]:
    return [
        {"company": db.group_label(f["group_id"]), "reporter": f["reporter"], "kind": f["kind"],
         "title": f["title"], "detail": f["detail"], "severity": f["severity"], "date": f["digest_date"]}
        for f in db.issue_feedback(issue_id)
    ]


def _is_common(db: DB, issue_id: int) -> bool:
    return len(db.issue_groups(issue_id)) >= 2


def _issue_md(db: DB, issue_id: int, today: str) -> str:
    i = db.issue(issue_id)
    companies = [db.group_label(g) for g in db.issue_groups(issue_id)]
    out = [f"#### #{i['id']} {i['title']}",
           f"- 類型：{KIND_ZH.get(i['kind'], i['kind'])}　優先級：{i['priority'] or '-'}　狀態：{STATUS_ZH.get(i['status'], i['status'])}",
           f"- 模組：{i['module'] or '-'}",
           f"- 回報單位：{'、'.join(companies)}",
           f"- 問題摘要：{i['summary']}",
           "- 使用者原話："]
    for f in db.issue_feedback(issue_id):
        new = "🆕 " if f["digest_date"] == today else ""
        out.append(f"  - {new}[{db.group_label(f['group_id'])}] {f['reporter'] or ''}：{f['detail']}")
    if i["analysis"]:
        a = json.loads(i["analysis"])
        out += [
            "- **分析**",
            f"  - 理解：{a['understanding']}",
            f"  - 可能原因：{a['root_cause']}",
            f"  - 影響範圍：{a['affected_area']}　工作量：{a['effort']}",
            "  - 建議修改：",
            *[f"    {n}. {s}" for n, s in enumerate(a["proposed_changes"], 1)],
        ]
        if a.get("risks"):
            out.append("  - 風險：" + "；".join(a["risks"]))
        if a.get("questions_to_confirm"):
            out.append("  - 需向使用者確認：" + "；".join(a["questions_to_confirm"]))
        if a.get("acceptance_checks"):
            out.append("  - 驗收方式：" + "；".join(a["acceptance_checks"]))
        if a.get("user_path"):
            out.append(f"  - 使用者操作位置：{a['user_path']}")
        if a.get("files_to_change"):
            out.append("  - 建議修改的檔案：")
            out += [f"    - `{f['path']}`：{f['change']}" for f in a["files_to_change"]]
    if i["resolution_note"]:
        out.append(f"- 處理：{i['resolution_note']}｜{i['resolution_location'] or ''}")
    return "\n".join(out)


def _by_system(systems: Systems, issue_ids: list[int], db: DB) -> list[tuple[str, list[int]]]:
    """依系統分組（系統清單的順序，未分類放最後）。"""
    groups: dict[str, list[int]] = {}
    for iid in issue_ids:
        groups.setdefault(db.issue(iid).get("system_id") or UNKNOWN, []).append(iid)
    order = systems.ids() + [k for k in groups if k not in systems.ids()]
    return [(k, groups[k]) for k in order if k in groups]


def _write_digest_report(db: DB, settings: Settings, res: DigestResult, now: datetime, systems: Systems) -> str:
    backlog = db.open_issues()
    sections = _by_system(systems, res.touched_issue_ids, db)
    lines = [
        f"# 回饋日報 {res.date}",
        "",
        f"產生時間：{now.strftime('%Y-%m-%d %H:%M')}",
        "",
        f"- 今日新回饋：{res.new_feedback} 筆",
        f"- 今日涉及問題：{len(res.touched_issue_ids)} 個",
        *[f"  - {systems.name(sid)}：{len(ids)} 個（共同 {sum(_is_common(db, i) for i in ids)}）" for sid, ids in sections],
        f"- 目前未完成問題總數：{len(backlog)}",
        "",
    ]
    if not sections:
        lines += ["今天沒有新的系統回饋。", ""]
    for sid, ids in sections:
        common = [i for i in ids if _is_common(db, i)]
        single = [i for i in ids if not _is_common(db, i)]
        lines += [
            f"## {systems.name(sid)}",
            "",
            "### 共同問題（2 個以上單位反映）",
            "",
            *([_issue_md(db, i, res.date) + "\n" for i in common] or ["（無）\n"]),
            "### 單一單位問題",
            "",
            *([_issue_md(db, i, res.date) + "\n" for i in single] or ["（無）\n"]),
        ]
    lines += [
        "## 待處理清單（全部未完成）",
        "",
        "| # | 系統 | 標題 | 類型 | 優先級 | 狀態 | 單位數 |",
        "|---|---|---|---|---|---|---|",
        *[f"| {i['id']} | {systems.name(i.get('system_id'))} | {i['title']} | {KIND_ZH.get(i['kind'], i['kind'])} | "
          f"{i['priority'] or '-'} | {STATUS_ZH.get(i['status'], i['status'])} | {len(db.issue_groups(i['id']))} |"
          for i in backlog],
        "",
        "## 改完後怎麼標記",
        "",
        "- 後台問題頁：填「怎麼改的」與「在哪裡」後按「標記完成」",
        "- 或 LINE 私訊機器人：`/resolve 編號 怎麼改的 | 在哪裡`",
        "- 問題內容、系統、負責人都可以在後台直接編輯；重複的問題可以合併。",
        "",
    ]
    name = f"{res.date}-digest.md"
    db.save_report(name, "\n".join(lines), now)
    return name


def _admin_digest_summary(db: DB, res: DigestResult, systems: Systems) -> str:
    """每晚私訊管理者：依單位列出今天提出的問題。"""
    if not res.touched_issue_ids:
        return f"📋 {res.date} 回饋日報：今天沒有新的系統回饋。"
    today_fb = [f for f in db.all_feedback() if f["digest_date"] == res.date and f.get("issue_id")]
    by_group: dict[str, set[int]] = {}
    for f in today_fb:
        by_group.setdefault(f["group_id"], set()).add(f["issue_id"])
    lines = [f"📋 {res.date} 回饋日報", f"新回饋 {res.new_feedback} 筆，{len(by_group)} 個單位，涉及 {len(res.touched_issue_ids)} 個問題", ""]
    for gid, iids in sorted(by_group.items(), key=lambda x: db.group_label(x[0])):
        lines.append(f"【{db.group_label(gid)}】")
        for i in sorted(iids):
            iss = db.issue(i)
            tag = "🔁" if _is_common(db, i) else "👤"
            lines.append(f"{tag} #{i} [{systems.name(iss.get('system_id'))}] {iss['title']}")
        lines.append("")
    lines.append("🔁 多個單位都提到　👤 只有這個單位\n後台可編輯、合併問題，並指定負責人。處理好後：/resolve 編號 怎麼改的 | 在哪裡")
    return "\n".join(lines)


# ====================================================================== resolve


def resolve_issue(db: DB, issue_id: int, note: str, location: str, now: datetime,
                  status: str = "resolved", commits: list[str] | None = None, auto: bool = False) -> bool:
    if not db.issue(issue_id):
        return False
    db.update_issue(issue_id, now, status=status, resolution_note=note, resolution_location=location,
                    resolved_at=now.isoformat(), fix_commits=json.dumps(commits or []), auto_resolved=int(auto))
    return True


def fix_prompt(db: DB, systems: Systems, issue_id: int) -> str:
    """整理成可以直接貼給 Claude Code（或工程師）的修改指示。"""
    i = db.issue(issue_id)
    if not i:
        return ""
    sid = i.get("system_id")
    d = systems.get(sid)
    kind = "feat" if i["kind"] == "feature" else "fix"
    lines = [f"請修正「{systems.name(sid)}」的問題 #{i['id']}：{i['title']}"]
    if d and d.repo:
        lines.append(f"（程式庫：{d.repo}）")
    lines += ["", "## 使用者回饋"]
    for f in db.issue_feedback(issue_id):
        lines.append(f"- [{db.group_label(f['group_id'])}] {f['reporter'] or ''}：{f['detail']}")
    lines += ["", "## 問題摘要", i["summary"]]
    if i.get("analysis"):
        a = json.loads(i["analysis"])
        lines += ["", "## 初步分析（由 AI 讀程式碼產生，請以實際程式碼為準）",
                  f"- 理解：{a['understanding']}", f"- 可能原因：{a['root_cause']}", "- 建議修改："]
        lines += [f"  {n}. {s}" for n, s in enumerate(a["proposed_changes"], 1)]
        if a.get("files_to_change"):
            lines.append("- 可能要改的檔案：")
            lines += [f"  - {f['path']}：{f['change']}" for f in a["files_to_change"]]
        if a.get("user_path"):
            lines.append(f"- 使用者操作位置：{a['user_path']}")
        if a.get("risks"):
            lines.append("- 注意風險：" + "；".join(a["risks"]))
        if a.get("questions_to_confirm"):
            lines.append("- 尚待使用者確認：" + "；".join(a["questions_to_confirm"]))
        if a.get("acceptance_checks"):
            lines += ["", "## 驗收方式"] + [f"- {x}" for x in a["acceptance_checks"]]
    lines += [
        "", "## 要求",
        "1. 先閱讀相關程式碼確認原因；如果上面的分析不正確，以實際程式碼為準並告訴我。",
        "2. 遵守本專案 CLAUDE.md 的規範。",
        "3. 修改後執行相關測試，並說明我要怎麼手動驗證。",
        f"4. commit 訊息用：{kind}: <中文說明> (#{i['id']})",
        "5. 改完先讓我確認，不要自行 push。",
        "6. 完成後，請用下面的格式給我一份「修改回報」Markdown（我會貼回回饋系統）：",
        "",
        "```markdown",
        fixreport.template([i], sid or UNKNOWN, systems.name(sid), datetime.now().strftime("%Y-%m-%d")),
        "```",
    ]
    return "\n".join(lines)


def system_summary(db: DB, llm: LLM, systems: Systems, system_id: str, now: datetime) -> str:
    """用 AI 整理「這個系統目前被調整成什麼樣子」（只在管理者按下時執行）。"""
    changes = db.changes(system_id)[:80]
    md = "\n\n".join(f"### {c['date']} {c['title']}\n{c['md']}" for c in reversed(changes))
    open_issues = [{"id": i["id"], "title": i["title"], "summary": i["summary"]}
                   for i in db.open_issues() if (i.get("system_id") or UNKNOWN) == system_id][:50]
    text = llm.summarize_system(systems.name(system_id), md or "（還沒有修改回報）", open_issues)
    db.set_kv(f"system_summary:{system_id}", text)
    db.set_kv(f"system_summary_at:{system_id}", now.isoformat())
    return text


def merge_issues(db: DB, source_id: int, target_id: int, now: datetime, author: str = "") -> str:
    """把 source 的回饋全部併到 target，source 標記為已合併。回傳空字串＝成功；否則為原因。"""
    src, dst = db.issue(source_id), db.issue(target_id)
    if not src or not dst:
        return "找不到問題編號"
    if source_id == target_id:
        return "不能合併到自己"
    if dst["status"] == "merged":
        return f"#{target_id} 已經併到 #{dst.get('merged_into')}，請改合併到那一個"
    for f in db.issue_feedback(source_id):
        db.move_feedback(f["id"], target_id)
    db.update_issue(source_id, now, status="merged", merged_into=int(target_id))
    db.add_issue_note(target_id, author or "系統", f"合併了 #{source_id}「{src['title']}」的回饋", now)
    return ""


@dataclass
class FixApply:
    ok: bool
    system_id: str = ""
    issues: list[dict] = field(default_factory=list)      # [{"id", "title", "how", "where", "status"}]
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    change_id: int | None = None


def _match_system(systems: Systems, text: str) -> str:
    t = (text or "").strip()
    if not t:
        return ""
    first = re.split(r"[（(\s]", t, maxsplit=1)[0]
    if systems.valid(first):
        return first
    for sid, name in systems.options():
        if name in t or t in name:
            return sid
    return ""


def check_fix_report(db: DB, systems: Systems, md: str) -> FixApply:
    """解析並檢查修改回報（不寫入）。"""
    from . import fixreport
    rep = fixreport.parse(md)
    res = FixApply(ok=False, errors=list(rep.errors))
    sid = _match_system(systems, rep.system)
    if rep.system and not sid:
        res.errors.append(f"看不懂系統「{rep.system}」，請填系統代號（例如 {', '.join(systems.ids()[:3])}）")
    for iid in rep.issue_ids:
        i = db.issue(iid)
        if not i:
            res.errors.append(f"找不到問題 #{iid}")
            continue
        if i["status"] == "merged":
            res.errors.append(f"#{iid} 已經併入 #{i.get('merged_into')}，請改回報 #{i.get('merged_into')}")
            continue
        if i["status"] in ("resolved", "wontfix"):
            res.warnings.append(f"#{iid} 原本已經是「{STATUS_ZH.get(i['status'])}」，會用這份回報更新說明")
        if sid and i.get("system_id") not in (sid, None) and i.get("system_id") != UNKNOWN:
            res.warnings.append(f"#{iid} 原本歸在「{systems.name(i.get('system_id'))}」，會改成「{systems.name(sid)}」")
        if not rep.where_for(iid):
            res.warnings.append(f"#{iid} 沒有寫「在哪裡」，公告裡就不會說明位置")
        res.issues.append({"id": iid, "title": i["title"], "how": rep.how_for(iid), "where": rep.where_for(iid),
                           "status": STATUS_ZH.get(i["status"], i["status"])})
    if not sid and res.issues:
        sids = {db.issue(x["id"]).get("system_id") for x in res.issues}
        sid = sids.pop() if len(sids) == 1 else ""
        if not sid:
            res.errors.append("這些問題屬於不同系統，請在「- 系統：」寫明是哪個系統")
    res.system_id = sid
    res.ok = not res.errors
    res.parsed = rep  # type: ignore[attr-defined]
    return res


def apply_fix_report(db: DB, systems: Systems, md: str, now: datetime, author: str = "") -> FixApply:
    """套用修改回報：把問題標記完成，並記入該系統的修改紀錄。"""
    res = check_fix_report(db, systems, md)
    if not res.ok:
        return res
    rep = res.parsed  # type: ignore[attr-defined]
    for x in res.issues:
        if (db.issue(x["id"]).get("system_id") or UNKNOWN) != res.system_id:
            db.update_issue(x["id"], now, system_id=res.system_id)
        resolve_issue(db, x["id"], x["how"], x["where"], now, commits=rep.commits)
    title = "、".join(f"#{x['id']} {x['title']}" for x in res.issues)
    res.change_id = db.add_change({
        "system_id": res.system_id, "issue_ids": [x["id"] for x in res.issues], "title": title[:300],
        "date": rep.date or now.strftime("%Y-%m-%d"), "author": rep.author or author, "commits": rep.commits,
        "md": md.strip(),
    }, now)
    return res


@dataclass
class UpdateCheck:
    ok: bool
    system_id: str = ""
    items: list[dict] = field(default_factory=list)
    issues: list[dict] = field(default_factory=list)     # 會被標記完成的問題 {"id","title","how","where","status","items"}
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    change_id: int | None = None
    resolved: list[int] = field(default_factory=list)


def check_update_report(db: DB, systems: Systems, md: str) -> UpdateCheck:
    """解析系統更新報告：列出變更項目，以及這次會被標記完成的問題（不寫入）。"""
    rep = fixreport.parse_update(md)
    res = UpdateCheck(ok=False, items=rep.items, errors=list(rep.errors))
    res.system_id = _match_system(systems, rep.system)
    if not res.system_id:
        res.errors.append(f"看不懂系統「{rep.system}」，請在「- 系統：」填系統代號（例如 {', '.join(systems.ids()[:3])}）")
    per_issue: dict[int, dict] = {}
    for n, it in enumerate(rep.items, 1):
        for iid in it["issues"]:
            i = db.issue(iid)
            if not i:
                res.warnings.append(f"第 {n} 項提到 #{iid}，但找不到這個問題，略過")
                continue
            if i["status"] == "merged":
                iid, i = i.get("merged_into"), db.issue(i.get("merged_into"))
                if not i:
                    continue
            x = per_issue.setdefault(iid, {"id": iid, "title": i["title"], "how": [], "where": [], "items": [],
                                           "status": STATUS_ZH.get(i["status"], i["status"]),
                                           "closed": i["status"] in ("resolved", "wontfix")})
            x["how"].append(it["desc"])
            if it["where"]:
                x["where"].append(it["where"])
            x["items"].append(n)
            if res.system_id and i.get("system_id") not in (res.system_id, UNKNOWN, None):
                res.warnings.append(f"#{iid} 原本歸在「{systems.name(i.get('system_id'))}」，會改成「{systems.name(res.system_id)}」")
    for x in per_issue.values():
        x["how"] = "；".join(dict.fromkeys(x["how"]))
        x["where"] = "；".join(dict.fromkeys(x["where"]))
        if x["closed"]:
            res.warnings.append(f"#{x['id']} 原本已經是「{x['status']}」，預設不勾選；勾選的話會用這份報告更新說明")
    res.issues = sorted(per_issue.values(), key=lambda x: x["id"])
    res.ok = not res.errors
    res.parsed = rep  # type: ignore[attr-defined]
    return res


def apply_update_report(db: DB, systems: Systems, md: str, now: datetime, author: str = "",
                        resolve_ids: list[int] | None = None) -> UpdateCheck:
    """套用系統更新報告：記入修改紀錄、標記勾選的問題完成、記下同步到哪個 commit。
    resolve_ids=None 表示報告裡提到、而且還沒結案的問題全部標記完成。"""
    res = check_update_report(db, systems, md)
    if not res.ok:
        return res
    rep = res.parsed  # type: ignore[attr-defined]
    chosen = {x["id"] for x in res.issues if not x["closed"]} if resolve_ids is None else set(resolve_ids)
    for x in res.issues:
        if x["id"] not in chosen:
            continue
        if (db.issue(x["id"]).get("system_id") or UNKNOWN) != res.system_id:
            db.update_issue(x["id"], now, system_id=res.system_id)
        commits = [c for n in x["items"] for c in rep.items[n - 1]["commits"]]
        resolve_issue(db, x["id"], x["how"], x["where"], now, commits=commits)
        res.resolved.append(x["id"])
    title = f"系統更新報告 {rep.period or now.strftime('%Y-%m-%d')}（{len(rep.items)} 項變更）"
    res.change_id = db.add_change({
        "system_id": res.system_id, "issue_ids": res.resolved, "title": title, "kind": "update",
        "date": now.strftime("%Y-%m-%d"), "author": rep.author or author,
        "commits": [c for it in rep.items for c in it["commits"]], "md": md.strip(),
    }, now)
    if rep.last_commit:
        db.set_kv(f"last_update_commit:{res.system_id}", rep.last_commit)
    db.set_kv(f"last_update_at:{res.system_id}", now.isoformat())
    return res


def update_prompt(db: DB, systems: Systems, system_id: str, now: datetime) -> str:
    """給 Claude Code 的指令：整理開發團隊的修改，產生系統更新報告。"""
    last = db.get_kv(f"last_update_commit:{system_id}")
    open_issues = [i for i in db.open_issues() if (i.get("system_id") or UNKNOWN) == system_id]
    today = now.strftime("%Y-%m-%d")
    rng = f"commit {last} 之後（git log {last}..HEAD）" if last else "最近 30 天（git log --since=30.days）"
    lines = [
        f"請幫我整理這個專案（{systems.name(system_id)}）{rng}的所有修改，寫成「系統更新報告」，",
        f"存成檔案 update-report-{today}.md，放在專案根目錄（不要 commit 這個檔案）。",
        "",
        "要求：",
        "1. 先執行 git pull 取得最新程式碼，再看 git log 與 diff。",
        "2. 把相關的 commit 合併成有意義的「變更項目」，不必一個 commit 一項；純格式調整、測試可以合併成一項「內部」。",
        "3. 「說明」用使用者（各單位的行政、照服員等）看得懂的話寫；「位置」寫使用者在系統哪裡看得到（例如：訂單管理 → 匯出 Excel）。",
        "4. 「類型」填：新功能／修正／調整／內部。",
        "5. 如果某項修改解決了下面「目前未解決的問題」中的問題，在「相關問題」填編號；commit 訊息有 #編號 的也一起填。不確定就不要填。",
        "6. 「commit 範圍」填這次整理的第一個與最後一個 commit（例如 abc1234..def5678）。",
        "",
        "目前未解決的問題：",
    ]
    lines += [f"- #{i['id']} {i['title']}：{(i.get('summary') or '')[:80]}" for i in open_issues] or ["（沒有）"]
    lines += [
        "",
        "報告格式（照這個格式，標題和欄位名稱不要改）：",
        "",
        "```markdown",
        fixreport.UPDATE_HEADER,
        f"- 系統：{system_id}",
        "- 期間：開始日期 ~ 結束日期",
        "- commit 範圍：第一個commit..最後一個commit",
        "- 整理者：",
        "",
        "## 變更項目",
        "",
        "### 1. 變更標題",
        "- 類型：新功能／修正／調整／內部",
        "- 說明：（使用者看得懂的說明）",
        "- 位置：（使用者在系統哪裡看得到）",
        "- 相關問題：#編號（沒有就留空）",
        "- commit：abc1234, def5678",
        "- 技術說明：（修改了哪些檔案、做了什麼，給工程師參考）",
        "",
        "### 2. ……",
        "```",
    ]
    return "\n".join(lines)


# ====================================================================== 問題檢查報告（用最新程式比對所有未完成問題）


def check_prompt(db: DB, systems: Systems, system_id: str, now: datetime,
                 issues: list[dict] | None = None, feedback: list[dict] | None = None) -> str:
    """給 Claude Code 的指令：git pull 最新程式，逐一判斷每個未完成問題是否已經解決。
    issues／feedback 可以傳入已載入的資料，避免重複查資料庫。"""
    from .db import CLOSED
    open_issues = [i for i in (issues if issues is not None else db.all_issues())
                   if i["status"] not in CLOSED and (i.get("system_id") or UNKNOWN) == system_id]
    by_issue: dict[int, list[dict]] = {}
    for f in (feedback if feedback is not None else db.all_feedback()):
        if f.get("issue_id"):
            by_issue.setdefault(f["issue_id"], []).append(f)
    today = now.strftime("%Y-%m-%d")
    lines = [
        f"請幫我用這個專案（{systems.name(system_id)}）最新的程式，逐一檢查下面每個「客戶反映的問題」現在解決了沒有，",
        f"寫成「問題檢查報告」，存成檔案 issue-check-{today}.md，放在專案根目錄（不要 commit 這個檔案，也不要修改任何程式）。",
        "",
        "要求：",
        "1. 先執行 git pull 取得最新程式碼。「檢查版本」填目前 HEAD 的 commit（git rev-parse --short HEAD）。",
        "2. 每個問題都要列出來，看相關的程式碼與 git log（commit 訊息有 #編號 的優先看），判斷「結果」：已解決／部分解決／未解決／無法判斷。",
        "3. 只有在程式裡確實看得到修正時才判斷「已解決」，不確定就填「無法判斷」並在判斷依據說明還缺什麼。",
        "4. 已解決的：「怎麼改的」用使用者（各單位行政、照服員等）看得懂的話寫，會直接寫進給客戶的公告；「在哪裡」寫使用者在系統哪裡看得到。",
        "5. 「判斷依據」寫看了哪些檔案／commit、為什麼這樣判斷（給內部參考，不會給客戶看）。",
        "",
        "目前未解決的問題：",
    ]
    if not open_issues:
        lines.append("（沒有）")
    for i in open_issues:
        lines.append(f"- #{i['id']} {i['title']}：{(i.get('summary') or '')[:120]}")
        for f in by_issue.get(i["id"], [])[:3]:
            lines.append(f"  - 客戶原話（{db.group_label(f['group_id'])}）：{(f.get('detail') or '')[:120]}")
    lines += [
        "",
        "報告格式（照這個格式，標題和欄位名稱不要改）：",
        "",
        "```markdown",
        fixreport.CHECK_HEADER,
        f"- 系統：{system_id}",
        "- 檢查版本：（HEAD 的 commit）",
        f"- 日期：{today}",
        "- 檢查者：",
        "",
    ]
    for i in open_issues[:1] or [{"id": "編號", "title": "問題標題"}]:
        lines += [f"## #{i['id']} {i['title']}", "- 結果：已解決／部分解決／未解決／無法判斷",
                  "- 怎麼改的：（已解決才填，客戶看得懂的話）", "- 在哪裡：（已解決才填）",
                  "- 判斷依據：（看了哪些檔案、commit）", "- commit：（相關的 commit，沒有就留空）", ""]
    lines += ["## #下一個編號 ……", "```"]
    return "\n".join(lines)


@dataclass
class CheckResult:
    ok: bool
    system_id: str = ""
    version: str = ""
    rows: list[dict] = field(default_factory=list)   # {"id","title","result","how","where","basis","commits","status","closed"}
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    resolved: list[int] = field(default_factory=list)
    change_id: int | None = None


def check_issue_check(db: DB, systems: Systems, md: str) -> CheckResult:
    """解析問題檢查報告（不寫入）。"""
    rep = fixreport.parse_check(md)
    res = CheckResult(ok=False, version=rep.version, errors=list(rep.errors))
    res.system_id = _match_system(systems, rep.system)
    if not res.system_id:
        res.errors.append(f"看不懂系統「{rep.system}」，請在「- 系統：」填系統代號（例如 {', '.join(systems.ids()[:3])}）")
    seen = set()
    for it in rep.items:
        i = db.issue(it["id"])
        if not i:
            res.warnings.append(f"找不到問題 #{it['id']}，略過")
            continue
        if i["status"] == "merged":
            i = db.issue(i.get("merged_into"))
            if not i:
                continue
        if i["id"] in seen:
            continue
        seen.add(i["id"])
        closed = i["status"] in ("resolved", "wontfix")
        if closed and it["result"] == "resolved":
            res.warnings.append(f"#{i['id']} 原本已經是「{STATUS_ZH.get(i['status'])}」，預設不勾選")
        res.rows.append(dict(it, id=i["id"], title=i["title"], status=STATUS_ZH.get(i["status"], i["status"]),
                             closed=closed))
    res.ok = not res.errors
    return res


def apply_issue_check(db: DB, systems: Systems, md: str, now: datetime, author: str = "",
                      resolve_ids: list[int] | None = None) -> CheckResult:
    """套用問題檢查報告：每個問題記下檢查結果；勾選的「已解決」問題標記完成並記入修改紀錄。
    resolve_ids=None 表示判斷已解決、而且還沒結案的問題全部標記完成。"""
    res = check_issue_check(db, systems, md)
    if not res.ok:
        return res
    chosen = ({x["id"] for x in res.rows if x["result"] == "resolved" and not x["closed"]}
              if resolve_ids is None else set(resolve_ids))
    label = fixreport.RESULTS
    for x in res.rows:
        info = {"result": x["result"], "basis": x["basis"], "version": res.version, "at": now.isoformat(),
                "how": x["how"], "where": x["where"]}
        db.update_issue(x["id"], now, code_check=json.dumps(info, ensure_ascii=False))
        if x["id"] in chosen and x["result"] in ("resolved", "partial") and x["how"]:
            if (db.issue(x["id"]).get("system_id") or UNKNOWN) != res.system_id:
                db.update_issue(x["id"], now, system_id=res.system_id)
            resolve_issue(db, x["id"], x["how"], x["where"], now, commits=x["commits"])
            res.resolved.append(x["id"])
        elif not x["closed"]:
            note = f"🔍 最新程式檢查（{res.version or '最新版'}）：{label.get(x['result'])}"
            db.add_issue_note(x["id"], author or "問題檢查", note + (f"。{x['basis']}" if x["basis"] else ""), now)
    counts = {k: sum(1 for x in res.rows if x["result"] == k) for k in label}
    title = (f"問題檢查報告 {res.version}（{len(res.rows)} 題：已解決 {counts['resolved']}、"
             f"部分 {counts['partial']}、未解決 {counts['open']}、無法判斷 {counts['unknown']}）")
    res.change_id = db.add_change({
        "system_id": res.system_id, "issue_ids": res.resolved, "title": title, "kind": "check",
        "date": now.strftime("%Y-%m-%d"), "author": author, "commits": [], "md": md.strip(),
    }, now)
    db.set_kv(f"last_check:{res.system_id}", json.dumps({"version": res.version, "at": now.isoformat()}))
    return res


# ====================================================================== 每日更新（Mac 上的 tools/david_sync.py）


def _checked_version(i: dict) -> str:
    try:
        return (json.loads(i.get("code_check") or "{}") or {}).get("version") or ""
    except ValueError:
        return ""


def last_compared(db: DB, system_id: str) -> str:
    """每日更新上次比對到的版本：每日更新自己記的 last_daily_commit 優先。
    「系統更新報告」也會更新 last_update_commit，若拿它當起點，那段期間的新功能就不會出現在每日更新。"""
    return db.get_kv(f"last_daily_commit:{system_id}") or db.get_kv(f"last_update_commit:{system_id}") or ""


def sync_status(db: DB, systems: Systems) -> list[dict]:
    """給 Mac 上的同步工具：每個系統的 Bitbucket 位置、上次比對到的版本、還沒用該版本比對過的未解決問題數。"""
    out = []
    for sid, name in systems.options():
        last = last_compared(db, sid)
        open_ = [i for i in db.open_issues() if (i.get("system_id") or UNKNOWN) == sid]
        out.append({"id": sid, "name": name, "repo": systems.get(sid).repo if systems.get(sid) else "",
                    "last_version": last, "open": len(open_),
                    "unchecked": sum(1 for i in open_ if not last or _checked_version(i) != last)})
    return out


def _open_by_system(db: DB, system_id: str) -> list[dict]:
    return [i for i in db.open_issues() if (i.get("system_id") or UNKNOWN) == system_id]


def _issue_lines(db: DB, issues: list[dict]) -> list[str]:
    """未解決問題清單（附幾句客戶原話），給 Claude 比對用。"""
    by_issue: dict[int, list[dict]] = {}
    for f in db.all_feedback():
        if f.get("issue_id"):
            by_issue.setdefault(f["issue_id"], []).append(f)
    if not issues:
        return ["（沒有）"]
    def cut(text: str, n: int) -> str:
        text = " ".join((text or "").split())
        return text if len(text) <= n else text[:n].rstrip() + "…"

    lines = []
    for i in issues:
        summary = cut(i.get("summary") or "", 500)
        lines.append(f"- #{i['id']} {i['title']}" + (f"：{summary}" if summary else ""))
        shown = 0
        for f in by_issue.get(i["id"], []):
            detail = cut(f.get("detail") or "", 400)
            # 和摘要幾乎一樣、或和標題一樣的原話不再重複列
            if not detail or detail[:40] in summary or detail[:40] in i["title"]:
                continue
            lines.append(f"  - 客戶原話：{detail}")
            shown += 1
            if shown >= 3:
                break
    return lines


_COMPARE_RULES = [
    "- 確實在程式裡看得到修正才算「已解決」；只解決一部分的列在「部分解決」；沒解決或不確定的不要列。",
    "- 「怎麼解」用使用者（各單位行政、照服員等）看得懂的一句話；「在哪裡」寫使用者在系統哪裡看得到（用 → 連接）。",
    "- 「判斷依據」寫看了哪些檔案／commit（給內部參考）。",
    "- 「修改人」「修改日期」照做出這個修正的 commit 填（git log --format='%h %an %ad' --date=short）；看不出來就寫（不確定）。",
    "- 「commit」一定要填做出這項修改的 commit 編號（可以好幾個，用逗號分開）。",
]

# 這次的 commit 怎麼分類：收集到的問題 → 已解決／部分解決；不是收集到的問題 → 新功能
_CLASSIFY_RULES = [
    "- 每個 commit 都要歸到報告的某一項，不要漏掉：",
    "  - 對應到「目前未解決的問題」的 → 列在「已解決的問題」或「部分解決的問題」；",
    "  - 不是收集到的問題、使用者用得到或看得到的修改（新增的功能、畫面調整、主動修好的錯誤）→ 一律列在「新功能」，"
    "標題寫使用者看得懂的功能名稱（修錯誤的寫「修正：…」）；相關的好幾個 commit 合成一項；",
    "  - 使用者完全感覺不到的（重構、測試、文件、建置設定）→ 列在「其他修改」，一句話帶過。",
    "- 已經列在「已解決的問題」的修改不要在「新功能」重複列。",
    "- 這段範圍可能跨好幾天（中間有幾天沒有執行比對）：從上次比對之後每一天的修改都要列，不要只列最近一兩天的；"
    "每項的「修改日期」照該 commit 的日期填。",
]

PUSHED_LABEL = "更新到 Bitbucket"
# 協作夥伴自己的 Claude 填「更新到 Bitbucket」的方法（Mac 工具會自動算，不用 Claude 填）
_PUSHED_HOWTO = ("「更新到 Bitbucket」填這項修改進入主分支（master）的時間，格式 YYYY-MM-DD HH:MM："
                 "直接推上 master 的填 commit 時間（git log -1 --format=%cd --date=format-local:'%Y-%m-%d %H:%M' 編號）；"
                 "經由分支合併的填合併 commit 的時間（git log --ancestry-path --first-parent --format='%h %cd' "
                 "--date=format-local:'%Y-%m-%d %H:%M' 編號..HEAD 的最後一行）；好幾個 commit 填最晚的。")


def _daily_format(system_id: str, today: str, rng: str, head: str) -> list[str]:
    return [
        fixreport.DAILY_HEADER,
        f"- 系統：{system_id}",
        f"- 日期：{today}",
        f"- commit 範圍：{rng}",
        f"- 檢查版本：{head}",
        "",
        "## 已解決的問題",
        "### #編號 問題標題",
        "- 怎麼解：", "- 在哪裡：", "- 修改人：", "- 修改日期：", "- 判斷依據：", "- commit：", f"- {PUSHED_LABEL}：",
        "",
        "## 部分解決的問題",
        "### #編號 問題標題",
        "- 說明：（已經改善的部分）", "- 判斷依據：（還缺什麼）", "- 修改人：", "- 修改日期：", "- commit：", f"- {PUSHED_LABEL}：",
        "",
        "## 新功能",
        "### 1. 功能名稱",
        "- 說明：", "- 在哪裡：", "- 修改人：", "- 修改日期：", "- commit：", f"- {PUSHED_LABEL}：",
        "",
        "## 其他修改",
        "### 1. 修改名稱",
        "- 說明：", "- 在哪裡：", "- 修改人：", "- 修改日期：", "- commit：", f"- {PUSHED_LABEL}：",
    ]


def daily_prompt(db: DB, systems: Systems, system_id: str, since: str, head: str, now: datetime) -> str:
    """給 Claude Code（無互動模式）的指令：比對最新程式與所有未解決問題，整理新功能，輸出每日更新報告。"""
    today = now.strftime("%Y-%m-%d")
    rng = f"{since}..{head}" if since and since != head else ""
    lines = [
        f"你在「{systems.name(system_id)}」這個專案的資料夾裡，程式已經是最新版（HEAD = {head or '目前版本'}）。",
        "請只讀取、不要修改任何檔案、不要執行 git pull／commit／push。完成兩件事，最後只輸出一份 Markdown 報告（不要有其他文字）：",
        "",
        "一、逐一比對下面「目前未解決的問題」，看相關程式碼與 git 紀錄（commit 訊息有 #編號 的優先），判斷是否已經解決：",
        *_COMPARE_RULES,
        "",
        (f"二、看 git log {rng} 的每一個 commit，照下面規則歸類：" if rng else
         "二、這次沒有新的 commit：「新功能」「其他修改」寫（無）。"),
        *(_CLASSIFY_RULES if rng else []),
        f"- 「{PUSHED_LABEL}」欄位留空，工具會自動依 commit 填上。",
        "",
        "目前未解決的問題：",
        *_issue_lines(db, _open_by_system(db, system_id)),
        "",
        "報告格式（照這個格式，標題和欄位名稱不要改；某段沒有內容就寫（無））：",
        "",
        *_daily_format(system_id, today, rng or "無更新", head),
    ]
    return "\n".join(lines)


# 協作夥伴的 Claude 準備比對資料夾的規則（和 Mac 工具 tools/david_sync.py 相同）
_TEAM_CHECKOUT = [
    "- 先 `git fetch origin --prune`，用 `git symbolic-ref --short refs/remotes/origin/HEAD` 找出主分支"
    "（通常是 origin/master；找不到就用 origin/master）。",
    "- 目前在 master、沒有未 commit 的修改（`git status --porcelain --untracked-files=no` 是空的）→ "
    "`git pull --ff-only`，就在這個資料夾比對。",
    "- 停在別的分支，但這個分支已經合併進主分支（`git merge-base --is-ancestor HEAD origin/master` 成功）、"
    "也沒有未 commit 的修改 → `git checkout master && git pull --ff-only`，告訴使用者已經切回 master。",
    "- 其他情況（分支還沒合併、或有未 commit 的修改，代表使用者正在開發）→ 不要動這個資料夾，"
    "另外建暫時的比對資料夾：`git worktree add --detach ../david-check-{系統代號} origin/master`，之後的步驟都在那裡做。",
    "- 之後只讀取：不要修改程式檔案、不要 commit／push。下面說的 HEAD 都是比對資料夾的 HEAD（＝Bitbucket 最新的主分支）。",
]


def team_prompt(db: DB, systems: Systems, system_ids: list[str], now: datetime) -> str:
    """後台下載給協作夥伴的檔案：全部（或某系統）未解決的問題＋給 Claude 的比對指示。
    夥伴在自己的系統資料夾把檔案交給 Claude，Claude 產生「# 每日更新報告」，再上傳到後台。"""
    today = now.strftime("%Y-%m-%d")
    lines = [
        "# 福氣工程師 David：未解決問題比對",
        f"- 產生時間：{now.strftime('%Y-%m-%d %H:%M')}",
        "",
        "## 給 Claude 的指示",
        "",
        "使用者會在某一套系統的專案資料夾裡把這份檔案交給你。請依序完成：",
        "",
        "1. 看 `git config --get remote.origin.url` 或資料夾名稱，對照下面每個系統的「程式庫」，確認你手上有哪個系統的程式。"
        "只處理你手上有程式的系統，其他系統整段略過。",
        "2. 準備「比對資料夾」：一律以 Bitbucket 的主分支為準，不看資料夾目前在哪個分支"
        "（只在目前分支 git pull 會漏掉主分支上的修改）。",
        *["   " + x for x in _TEAM_CHECKOUT],
        "3. 逐一比對該系統「目前未解決的問題」，看相關程式碼與 git 紀錄（commit 訊息有 #編號 的優先），判斷是否已經解決：",
        *["   " + x for x in _COMPARE_RULES],
        "4. 看「上次比對的版本」之後（git log 上次版本..HEAD）的每一個 commit；上次版本不在主分支上時，"
        "從分岔點（git merge-base 上次版本 HEAD）開始看；沒有上次版本或找不到該 commit，才看最近 14 天。"
        "照下面規則歸類（新功能也要寫修改人、修改日期）：",
        *["   " + x for x in _CLASSIFY_RULES],
        "   - " + _PUSHED_HOWTO,
        f"5. 每個處理的系統輸出一份報告，格式見下方（標題、欄位名稱不要改；某段沒有內容就寫（無））。"
        f"「檢查版本」填 `git rev-parse --short HEAD`。把報告存成 `david-report-{{系統代號}}-{today}.md`，"
        "告訴使用者把這個檔案上傳到 David 後台「每日更新」→「上傳比對結果」。",
        "6. 如果第 2 步建了暫時比對資料夾，最後刪掉（git worktree remove --force 該資料夾），並告訴使用者原本的資料夾沒有被更動。",
        "",
    ]
    for sid in system_ids:
        d = systems.get(sid)
        since = last_compared(db, sid)
        lines += [
            f"## 系統：{systems.name(sid)}（代號 {sid}）",
            f"- 程式庫：{(d.repo if d and d.repo else '（未設定）')}",
            f"- 上次比對的版本：{since or '（還沒有）'}",
            "",
            "### 目前未解決的問題",
            *_issue_lines(db, _open_by_system(db, sid)),
            "",
            "### 報告格式",
            "",
            "```markdown",
            *_daily_format(sid, today, f"{since or '（最近 14 天的第一個 commit）'}..（HEAD）", "（HEAD）"),
            "```",
            "",
        ]
    return "\n".join(lines)


@dataclass
class DailyResult:
    ok: bool
    system_id: str = ""
    date: str = ""
    resolved: list[int] = field(default_factory=list)
    partial: list[int] = field(default_factory=list)
    features: int = 0
    others: int = 0
    no_update: bool = False
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def summary(self) -> str:
        if not self.ok:
            return "；".join(self.errors)
        head = "今日無更新" if self.no_update else "已更新"
        return (f"{self.date} {head}：解決 {len(self.resolved)} 題"
                + (f"（{'、'.join(f'#{i}' for i in self.resolved)}）" if self.resolved else "")
                + f"、部分解決 {len(self.partial)} 題、新功能 {self.features} 項、其他修改 {self.others} 項")


def _who_when(it: dict) -> str:
    """「（王小明，2026-12-05，2026-12-05 14:30 更新到 Bitbucket）」；欄位空白或寫不確定就省略。"""
    parts = [x for x in (it.get("by", ""), it.get("fixed_at", "")) if x and "不確定" not in x]
    if it.get("pushed_at") and "不確定" not in it["pushed_at"]:
        parts.append(f"{it['pushed_at']} {PUSHED_LABEL}")
    return f"（{'，'.join(parts)}）" if parts else ""


def apply_daily_reports(db: DB, systems: Systems, text: str, now: datetime, author: str = "") -> list[DailyResult]:
    """一個檔案可以有好幾個系統的報告，逐一套用。"""
    return [apply_daily_report(db, systems, md, now, author) for md in fixreport.split_daily(text)]


def apply_daily_report(db: DB, systems: Systems, md: str, now: datetime, author: str = "") -> DailyResult:
    """套用每日更新報告：已解決的問題直接標記完成（進入待公告）、部分解決加註記、
    新功能與其他修改依日期記錄；沒有更新的日子也記一筆。同一天同一系統跑多次會合併。"""
    rep = fixreport.parse_daily(md)
    res = DailyResult(ok=False, errors=list(rep.errors))
    sid = _match_system(systems, rep.system)
    if rep.system and not sid:
        res.errors.append(f"看不懂系統「{rep.system}」")
    if res.errors:
        return res
    date = rep.date or now.strftime("%Y-%m-%d")
    res.system_id, res.date, res.no_update = sid, date, rep.no_update and not (rep.resolved or rep.partial)
    version = rep.version or (rep.commit_range.split("..")[-1].strip() if ".." in rep.commit_range else "")
    prev = last_compared(db, sid)
    label = f"📅 每日更新 {date[5:].replace('-', '/')}" + (f"（版本 {version}）" if version else "")
    resolved_rows, partial_rows = [], []
    for it in rep.resolved:
        i = db.issue(it["id"])
        if i and i["status"] == "merged":
            i = db.issue(i.get("merged_into"))
        if not i:
            res.warnings.append(f"找不到問題 #{it['id']}，略過")
            continue
        if not it["how"]:
            res.warnings.append(f"#{i['id']} 沒有寫「怎麼解」，改列為部分解決")
            partial_rows.append(dict(it, id=i["id"], title=i["title"]))
            continue
        info = {"result": "resolved", "basis": it["basis"], "version": version, "at": now.isoformat(),
                "how": it["how"], "where": it["where"], "by": it.get("by", ""), "fixed_at": it.get("fixed_at", ""),
                "pushed_at": it.get("pushed_at", "")}
        db.update_issue(i["id"], now, code_check=json.dumps(info, ensure_ascii=False))
        if i["status"] not in ("resolved", "wontfix"):
            resolve_issue(db, i["id"], it["how"], it["where"], now, commits=it["commits"])
            db.update_issue(i["id"], now, fixed_by=it.get("by", ""), fixed_on=it.get("fixed_at", ""),
                            pushed_at=it.get("pushed_at", ""))
            db.add_issue_note(i["id"], author or "每日更新",
                              f"{label}：已解決{_who_when(it)}。{it['basis']}".strip(), now)
        resolved_rows.append(dict(it, id=i["id"], title=i["title"]))
        res.resolved.append(i["id"])
    for it in rep.partial:
        i = db.issue(it["id"])
        if not i or i["status"] in ("resolved", "wontfix", "merged"):
            continue
        partial_rows.append(dict(it, id=i["id"], title=i["title"]))
    for it in partial_rows:
        info = {"result": "partial", "basis": "；".join(x for x in (it["how"], it["basis"]) if x), "version": version,
                "at": now.isoformat()}
        db.update_issue(it["id"], now, code_check=json.dumps(info, ensure_ascii=False))
        db.add_issue_note(it["id"], author or "每日更新", f"{label}：部分解決{_who_when(it)}。{info['basis']}".strip(), now)
        res.partial.append(it["id"])
    # 其他未解決的問題：記下已用這個版本比對過（不加備註，避免每天洗版）
    if version and rep.checked:
        done = set(res.resolved) | set(res.partial)
        for i in db.open_issues():
            if (i.get("system_id") or UNKNOWN) == sid and i["id"] not in done and _checked_version(i) != version:
                db.update_issue(i["id"], now, code_check=json.dumps(
                    {"result": "open", "basis": "", "version": version, "at": now.isoformat()}, ensure_ascii=False))
    # 這個版本上次就比對過了（沒有新的 commit，只是重新檢查問題）：報告裡的新功能／其他修改都是舊的。
    # 踩過的坑：Claude 沒照「沒有新 commit 就寫（無）」，自己看最近 30 天，把一個月前的修改又列在今天。
    stale = bool(version) and _same_commit(version, prev) and not rep.backfill
    if stale and (rep.features or rep.others):
        res.warnings.append(f"版本 {version} 上次已經比對過（沒有新的 commit），"
                            f"略過報告裡的 {len(rep.features)} 項新功能、{len(rep.others)} 項其他修改")
        rep.features, rep.others = [], []
    if stale:
        rep.commit_range = "無更新"
        res.no_update = not (resolved_rows or partial_rows)
    # 之前某一天已經列過的新功能／其他修改（例如範圍重疊、補跑）不再重複列
    listed = _listed_titles(db, sid, date, now)
    rep.features = [x for x in rep.features if _norm_title(x["title"]) not in listed["features"]]
    rep.others = [x for x in rep.others if _norm_title(x["title"]) not in listed["others"]]
    res.features, res.others = len(rep.features), len(rep.others)
    # 依日期記錄（同一天跑多次就合併）
    old = db.daily(date, sid) or {}
    def merge(key, rows, ident):
        seen = {ident(x) for x in old.get(key, [])}
        return old.get(key, []) + [x for x in rows if ident(x) not in seen]
    first = (old.get("range") or "").split("..")[0] if old.get("range") and ".." in old.get("range", "") else ""
    rng = rep.commit_range if not rep.no_update else ""
    if first and rng and ".." in rng:
        rng = f"{first}..{rng.split('..')[-1]}"
    db.set_daily(date, sid, {
        "range": rng or old.get("range") or "", "version": version or old.get("version") or "",
        "resolved": merge("resolved", resolved_rows, lambda x: x["id"]),
        "partial": merge("partial", partial_rows, lambda x: x["id"]),
        "features": merge("features", rep.features, lambda x: x["title"]),
        "others": merge("others", rep.others, lambda x: x["title"]),
        "no_update": bool(old.get("no_update", True)) and res.no_update,
        "runs": int(old.get("runs") or 0) + 1, "updated_at": now.isoformat(), "author": author,
        "announced_features": old.get("announced_features") or [],
    })
    if resolved_rows or rep.features or rep.others:
        db.add_change({
            "system_id": sid, "issue_ids": res.resolved, "kind": "daily", "date": date, "author": author,
            "title": f"每日更新 {date}（解決 {len(resolved_rows)} 題、新功能 {len(rep.features)} 項、其他 {len(rep.others)} 項）",
            "commits": [c for x in resolved_rows + rep.features + rep.others for c in x["commits"]], "md": md.strip(),
        }, now)
    if version:
        db.set_kv(f"last_update_commit:{sid}", version)
        db.set_kv(f"last_daily_commit:{sid}", version)
        db.set_kv(f"last_update_at:{sid}", now.isoformat())
    res.ok = True
    return res


def _same_commit(a: str, b: str) -> bool:
    """兩個 commit 代號是否相同（長短不同的縮寫也算）。"""
    a, b = (a or "").strip().lower(), (b or "").strip().lower()
    return bool(a and b) and (a.startswith(b) or b.startswith(a)) and min(len(a), len(b)) >= 7


def _norm_title(t: str) -> str:
    return re.sub(r"[\s\-—–:：,，.。、()（）「」]", "", (t or "").lower())


def _listed_titles(db: DB, system_id: str, date: str, now: datetime, days: int = 120) -> dict:
    """這個系統在 date 之前（最近 days 天）每日更新已經列過的新功能／其他修改標題（比對用、忽略空白標點）。"""
    start = (now - timedelta(days=days)).strftime("%Y-%m-%d")
    out = {"features": set(), "others": set()}
    for d in db.dailies(start, date):
        if d.get("system_id") != system_id:
            continue
        for key in out:
            out[key] |= {_norm_title(x.get("title") or "") for x in d.get(key) or []}
    return out


def record_resolution(db: DB, issue_id: int, now: datetime, author: str = "") -> None:
    """手動標記完成（後台表單、/resolve）也記入系統修改紀錄。"""
    i = db.issue(issue_id)
    if not i or i["status"] != "resolved":
        return
    md = "\n".join([fixreport.HEADER, f"- 問題：#{i['id']}", f"- 日期：{now.strftime('%Y-%m-%d')}",
                     f"- 修改者：{author}", "", f"## #{i['id']} {i['title']}",
                     f"- 怎麼改的：{i.get('resolution_note') or ''}", f"- 在哪裡：{i.get('resolution_location') or ''}"])
    db.add_change({"system_id": i.get("system_id") or UNKNOWN, "issue_ids": [i["id"]], "title": f"#{i['id']} {i['title']}",
                   "date": now.strftime("%Y-%m-%d"), "author": author, "commits": [], "md": md}, now)


def system_changelog_md(db: DB, systems: Systems, system_id: str) -> str:
    """某個系統的完整修改紀錄（可下載，給之後的開發參考）。"""
    lines = [f"# {systems.name(system_id)}：修改紀錄", ""]
    summary = db.get_kv(f"system_summary:{system_id}")
    if summary:
        lines += ["## 系統現況摘要", "", summary, ""]
    for c in db.changes(system_id):
        body = re.sub(r"^#\s*修改回報\s*\n", "", c["md"]).replace("\n## ", "\n### ")
        lines += [f"## {c['date']}　{c['title']}", f"（回報者：{c.get('author') or '-'}）", "", body, ""]
    return "\n".join(lines)


def split_feedback(db: DB, feedback_id: int, now: datetime) -> int:
    """把一筆回饋拆出來，成為新的問題。回傳新問題編號。"""
    f = db.s.get("feedback", feedback_id)
    if not f:
        raise KeyError("回饋不存在")
    iid = db.create_issue(f["title"], f["kind"], f["detail"], None, now, system_id=f.get("system_id") or UNKNOWN)
    db.move_feedback(feedback_id, iid)
    return iid


def set_issue_system(db: DB, issue_id: int, system_id: str, now: datetime) -> bool:
    """改正問題所屬的系統；未完成的問題會清掉舊分析，下次整理時用新系統的程式碼重新分析。"""
    i = db.issue(issue_id)
    if not i:
        return False
    fields: dict = {"system_id": system_id}
    if i["status"] not in ("resolved", "wontfix"):
        fields.update(analysis=None, priority=None, status="open", analysis_requested=False)
    db.update_issue(issue_id, now, **fields)
    for f in db.issue_feedback(issue_id):
        db.s.update("feedback", f["id"], {"system_id": system_id})
    return True


def make_manual(db: DB, issue_id: int, now: datetime, author: str = "") -> bool:
    """群組收集來的問題改為「手動新增」：回饋從原本的單位移出（group_id 清空、原單位記在 orig_group_id），
    單位報表改列在「手動新增（未指定單位）」，也不再為原單位產生公告。可以用 unmake_manual 改回。"""
    i = db.issue(issue_id)
    if not i:
        return False
    moved = []
    for f in db.issue_feedback(issue_id):
        if f.get("group_id"):
            db.s.update("feedback", f["id"], {"orig_group_id": f["group_id"], "group_id": ""})
            moved.append(db.group_label(f["group_id"]))
    db.update_issue(issue_id, now, manual=1, created_by=i.get("created_by") or author, manual_from_group=1)
    db.add_issue_note(issue_id, author or "管理者",
                      "改為手動新增" + (f"（原本來自：{'、'.join(dict.fromkeys(moved))}）" if moved else ""), now)
    return True


def set_manual_unit(db: DB, issue_id: int, group_id: str, now: datetime, author: str = "") -> bool:
    """手動新增的問題改「提出的單位」（空白＝未指定單位）。只動手動建立的回饋（沒有原始訊息的那幾筆）。"""
    i = db.issue(issue_id)
    if not i or not i.get("manual") or (group_id and not db.group(group_id)):
        return False
    mine = [f for f in db.issue_feedback(issue_id) if not json.loads(f.get("message_ids") or "[]")]
    if group_id and not mine:
        fid = db.add_feedback(group_id=group_id, message_ids=[], reporter=i.get("created_by") or author, kind=i["kind"],
                              title=i["title"], detail=i.get("summary") or i["title"], severity=None,
                              digest_date=now.strftime("%Y-%m-%d"), now=now, system_id=i.get("system_id") or UNKNOWN)
        db.link_feedback(fid, issue_id)
    for f in mine:
        if (f.get("group_id") or "") != group_id:
            db.s.update("feedback", f["id"], {"group_id": group_id,
                                              "orig_group_id": f.get("orig_group_id") or f.get("group_id") or None})
    db.add_issue_note(issue_id, author or "管理者",
                      f"提出的單位改為：{db.group_label(group_id) if group_id else '未指定單位'}", now)
    return True


def unmake_manual(db: DB, issue_id: int, now: datetime, author: str = "") -> bool:
    """改回群組提出：還原 make_manual 移出的回饋。"""
    i = db.issue(issue_id)
    if not i or not i.get("manual_from_group"):
        return False
    for f in db.issue_feedback(issue_id):
        if not f.get("group_id") and f.get("orig_group_id"):
            db.s.update("feedback", f["id"], {"group_id": f["orig_group_id"], "orig_group_id": None})
    db.update_issue(issue_id, now, manual=0, manual_from_group=0)
    db.add_issue_note(issue_id, author or "管理者", "改回群組提出的問題", now)
    return True


def finish_quietly(db: DB, issue_id: int, now: datetime, note: str = "") -> bool:
    """直接標記「已完成」、不用公告（例如只是詢問、已經回覆過、或判斷已經好了）：
    狀態改為已解決並記 announced_at，不會再產生公告草稿，也不會停在「待公告」。"""
    i = db.issue(issue_id)
    if not i:
        return False
    if i["status"] != "resolved":
        resolve_issue(db, issue_id, note or i.get("resolution_note") or "", i.get("resolution_location") or "", now)
    db.update_issue(issue_id, now, announced_at=now.isoformat())
    mark_announced(db, [issue_id], [], now)
    return True


def reopen_issue(db: DB, issue_id: int, now: datetime) -> bool:
    i = db.issue(issue_id)
    if not i:
        return False
    db.update_issue(issue_id, now, status="analyzed" if i["analysis"] else "open", resolution_note=None,
                    resolution_location=None, resolved_at=None, fix_commits=None, auto_resolved=0,
                    fixed_by=None, fixed_on=None, pushed_at=None, announced_at=None)
    return True


# ====================================================================== commits


@dataclass
class SyncResult:
    commits: int = 0
    resolved: list[int] = field(default_factory=list)
    suggestions: list[str] = field(default_factory=list)
    per_system: list[tuple[str, int]] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    admin_summary: str = ""


def _safe_update(repo: CodeRepo) -> None:
    try:
        repo.update()
    except Exception:  # noqa: BLE001
        log.exception("更新程式庫失敗，使用現有版本")


_CONF_RANK = {"low": 0, "medium": 1, "high": 2}


def sync_commits(db: DB, llm: LLM, settings: Settings, repo: CodeRepo | None = None,
                 now: datetime | None = None, systems: Systems | None = None) -> SyncResult:
    """讀取各系統上次之後的新 commit，配對到該系統未完成的問題。高信心自動標記完成；中信心列為建議。"""
    now = now or now_in(settings)
    res = SyncResult()
    systems = _resolve_systems(settings, repo, systems)
    with RUN_LOCK:
        for sid in systems.ids():
            log.info("讀取 commit：%s", sid)
            sys_repo = systems.repo(sid)
            if sys_repo is None or not sys_repo.exists():
                res.skipped.append(systems.name(sid))
                continue
            if settings.repo_auto_update:
                _safe_update(sys_repo)
            key = f"last_commit:{sid}"
            last = db.get_kv(key)
            if last is None and sid == systems.ids()[0]:
                last = db.get_kv("last_commit")  # 舊版（單一系統）留下的紀錄
            commits = sys_repo.commits_since(last)
            res.commits += len(commits)
            if commits:
                res.per_system.append((systems.name(sid), len(commits)))
            open_issues = [i for i in db.open_issues() if (i.get("system_id") or UNKNOWN) == sid]
            if commits and open_issues:
                issues_payload = [
                    {"id": i["id"], "title": i["title"], "kind": i["kind"], "summary": i["summary"],
                     "module": i["module"],
                     "user_path": (json.loads(i["analysis"]).get("user_path") if i["analysis"] else ""),
                     "feedback": [f["detail"] for f in db.issue_feedback(i["id"])][:5]}
                    for i in open_issues
                ]
                matching = llm.match_commits(issues_payload, [c.as_dict() for c in commits], systems.context(sid),
                                             repo=sys_repo, knowledge_file=systems.knowledge_file(sid))
                valid = {i["id"] for i in open_issues}
                threshold = _CONF_RANK.get(settings.commit_match_min_confidence, 2)
                for m in matching.matches:
                    if m.issue_id not in valid:
                        continue
                    if _CONF_RANK[m.confidence] >= threshold:
                        resolve_issue(db, m.issue_id, m.how_fixed, m.where, now, commits=m.commit_hashes, auto=True)
                        res.resolved.append(m.issue_id)
                    elif m.confidence == "medium":
                        res.suggestions.append(
                            f"#{m.issue_id}（{systems.name(sid)}）可能已由 {', '.join(m.commit_hashes)} 處理：{m.reason}\n"
                            f"確認的話回：/resolve {m.issue_id} {m.how_fixed} | {m.where}")
            if commits:
                db.set_kv(key, commits[-1].hash)
            elif last is None:
                db.set_kv(key, sys_repo.head())
        res.admin_summary = _admin_sync_summary(db, res)
        log.info("commit 配對完成：%d 個 commit，自動完成 %d 個問題", res.commits, len(res.resolved))
        return res


def _admin_sync_summary(db: DB, res: SyncResult) -> str:
    lines = [f"🔧 新 commit {res.commits} 個"
             + (f"（{'、'.join(f'{n} {c} 個' for n, c in res.per_system)}）" if res.per_system else "")]
    if res.skipped:
        lines.append(f"⚠️ 讀不到程式碼、略過：{'、'.join(res.skipped)}")
    if res.resolved:
        lines.append("自動標記完成：")
        for i in res.resolved:
            iss = db.issue(i)
            lines.append(f"✅ #{i} {iss['title']}\n　改了：{iss['resolution_note']}\n　位置：{iss['resolution_location']}")
        lines.append("配錯的話回 /reopen 編號（公告送出前都可以改）")
    if res.suggestions:
        lines += ["", "🤔 可能相關、需要你確認："] + res.suggestions
    if not res.resolved and not res.suggestions:
        lines.append("沒有配對到已回報的問題。")
    return "\n".join(lines)


# ====================================================================== announce


@dataclass
class AnnounceResult:
    date: str
    draft_ids: list[int] = field(default_factory=list)
    evaluation_name: str | None = None
    admin_summary: str = ""


def prepare_announcements(db: DB, llm: LLM, settings: Settings, now: datetime | None = None,
                          systems: Systems | None = None) -> AnnounceResult:
    now = now or now_in(settings)
    day = now.strftime("%Y-%m-%d")
    res = AnnounceResult(date=day)
    systems = _resolve_systems(settings, None, systems)
    with RUN_LOCK:
        # ---- 成效評估：自上次評估後新完成的問題 ----
        since = db.get_kv("last_evaluation_at") or "0000"
        newly = db.issues_resolved_since(since) if settings.evaluation_report else []
        if newly:
            payload = [
                {"issue_id": i["id"], "system": systems.name(i.get("system_id")), "title": i["title"],
                 "status": i["status"], "summary": i["summary"],
                 "companies": [db.group_label(g) for g in db.issue_groups(i["id"])],
                 "feedback": _feedback_payload(db, i["id"]),
                 "resolution_note": i["resolution_note"], "resolution_location": i["resolution_location"],
                 "fix_commits": json.loads(i["fix_commits"] or "[]"), "auto_matched": bool(i["auto_resolved"])}
                for i in newly
            ]
            report = llm.evaluate(payload)
            res.evaluation_name = _write_evaluation(db, settings, day, newly, report, now)
            db.set_kv("last_evaluation_at", now.isoformat())

        # ---- 每個群組各自的修正公告 ----
        for g in db.groups(active_only=True):
            if g.get("excluded") or g.get("summary_only"):
                continue  # 「不收集」「只歸納不分析」的群組不發修正公告
            done = db.announced_issue_ids(g["id"]) | db.pending_issue_ids(g["id"])   # 已發送／略過／已有待發草稿
            todo = [i for i in db.issues_for_group(g["id"])
                    if i["status"] == "resolved" and not i.get("announced_at") and i["id"] not in done]
            if not todo:
                continue
            text = llm.announcement(db.group_label(g["id"]), announce_items(todo))
            res.draft_ids.append(db.add_announcement(g["id"], day, text, [i["id"] for i in todo], now))

        res.admin_summary = _admin_announce_summary(db, res, settings.auto_push, settings.public_base_url)
        return res


def _write_evaluation(db: DB, settings: Settings, day: str, issues: list, report, now: datetime) -> str:
    ev = {e.issue_id: e for e in report.evaluations}
    mark = {"yes": "✅ 已回應", "partial": "🟡 部分回應", "no": "❌ 未回應", "unclear": "❔ 無法判斷"}
    lines = [f"# 修正成效評估 {day}", "", f"產生時間：{now.strftime('%Y-%m-%d %H:%M')}", "",
             "## 總評", "", report.overview, "",
             "## 各問題", "",
             "| # | 問題 | 狀態 | 中心 | 怎麼改 | 改在哪 | 評估 |", "|---|---|---|---|---|---|---|"]
    for i in issues:
        e = ev.get(i["id"])
        cos = "、".join(db.group_label(g) for g in db.issue_groups(i["id"]))
        lines.append(f"| {i['id']} | {i['title']} | {STATUS_ZH.get(i['status'])} | {cos} | "
                     f"{i['resolution_note'] or ''} | {i['resolution_location'] or ''} | "
                     f"{mark.get(e.addresses_feedback, '') + '：' + e.comment if e else ''} |")
    remaining = db.open_issues()
    lines += ["", "## 後續追蹤", "", *([f"- {s}" for s in report.follow_ups] or ["（無）"]), "",
              f"## 尚未完成（{len(remaining)}）", "",
              *[f"- #{i['id']} [{i['priority'] or '-'}] {i['title']}（{STATUS_ZH.get(i['status'])}）" for i in remaining],
              ""]
    name = f"{day}-evaluation.md"
    db.save_report(name, "\n".join(lines), now)
    return name


def _admin_announce_summary(db: DB, res: AnnounceResult, auto_push: bool, base_url: str = "") -> str:
    """給管理者的簡短通知（公告全文到後台或 /preview 看，避免 LINE 訊息過長、多耗則數）。"""
    if not res.draft_ids:
        return f"📣 {res.date}：沒有需要公告的修正。"
    parts = [f"📣 {res.date} 修正公告草稿 {len(res.draft_ids)} 則"]
    for d in (db.announcement(i) for i in res.draft_ids):
        parts.append(f"• 草稿 {d['id']} → {db.group_label(d['group_id'])}（{len(json.loads(d['issue_ids']))} 個問題）")
    parts.append("")
    parts.append(f"預覽全文：{base_url}/admin/announcements" if base_url else "預覽全文：私訊 /preview 或到後台「公告」頁")
    parts.append("將自動推播。" if auto_push else "發送：/approve（全部）或 /approve 草稿編號；不發：/skip 草稿編號")
    return "\n".join(parts)


def announce_items(issues: list[dict]) -> list[dict]:
    """寫公告用的資料：只給問題、怎麼改、位置（公告要精簡，也省 AI 額度）。"""
    return [{"problem": i["title"], "how_fixed": i.get("resolution_note") or "", "where": i.get("resolution_location") or ""}
            for i in issues]


def rewrite_announcement(db: DB, llm: LLM, ann_id: int) -> bool:
    """把還沒發送的公告草稿重寫成精簡版（會使用少量 AI 額度）。"""
    a = db.announcement(ann_id)
    if not a or a["status"] not in ("draft", "failed"):
        return False
    issues = [x for x in (db.issue(i) for i in json.loads(a["issue_ids"])) if x]
    if not issues:
        return False
    db.s.update("announcements", int(ann_id), {"text": llm.announcement(db.group_label(a["group_id"]), announce_items(issues))})
    return True


def dedupe_drafts(db: DB, now: datetime) -> list[int]:
    """同一個群組的重複草稿自動作廢（標記 replaced）：
    每個群組保留涵蓋最多問題（一樣多時最新）的草稿；內容的問題都已經發送／略過、或都包含在保留的草稿裡的，就作廢。
    回傳作廢的草稿編號。"""
    by_group: dict[str, list[dict]] = {}
    for a in db.announcements():
        by_group.setdefault(a["group_id"], []).append(a)
    announced = {i["id"] for i in db.all_issues() if i.get("announced_at")}   # 已整批標記「已公告」
    voided = []
    for anns in by_group.values():
        covered = {i for a in anns if a["status"] in ("sent", "skipped", "marked") for i in json.loads(a["issue_ids"])} | announced
        pending = [a for a in anns if a["status"] in ("draft", "failed")]
        # 保留涵蓋最多問題的草稿；一樣多時保留最新的
        for a in sorted(pending, key=lambda a: (len(json.loads(a["issue_ids"])), a["id"]), reverse=True):
            ids = set(json.loads(a["issue_ids"]))
            if ids and ids <= covered:
                db.set_announcement_status(a["id"], "replaced", now)
                voided.append(a["id"])
            else:
                covered |= ids
    return voided


# ---------------------------------------------------------------- 整批公告（公告頁「整理公告」）


def pending_features(db: DB, now: datetime, days: int = 90) -> list[dict]:
    """每日更新記錄的新功能（不是群組提出的問題），還沒標記公告的。"""
    start = (now - timedelta(days=days)).strftime("%Y-%m-%d")
    end = (now + timedelta(days=1)).strftime("%Y-%m-%d")
    out = []
    for d in db.dailies(start, end):
        done = set(d.get("announced_features") or [])
        for f in d.get("features") or []:
            if f["title"] not in done:
                out.append(dict(f, date=d["date"], system_id=d["system_id"], key=f"{d['date']}|{d['system_id']}|{f['title']}"))
    return sorted(out, key=lambda f: (f["date"], f["title"]), reverse=True)


def _feature_keys(keys: list[str]) -> list[tuple[str, str, str]]:
    out = []
    for k in keys:
        parts = k.split("|", 2)
        if len(parts) == 3 and re.match(r"^\d{4}-\d{2}-\d{2}$", parts[0]):
            out.append((parts[0], parts[1], parts[2]))
    return out


def issue_product(db: DB, systems: Systems, i: dict) -> str:
    """問題屬於哪個子系統：管理者選過的優先，否則依關鍵字猜。"""
    if i.get("product") and i["product"] in systems.products(i.get("system_id")):
        return i["product"]
    if i.get("product_set"):          # 管理者選了「不分子系統」
        return ""
    text = " ".join(str(i.get(k) or "") for k in ("title", "summary", "resolution_note", "resolution_location", "module"))
    groups = " ".join(db.group_label(g) for g in db.issue_groups(i["id"]))
    return systems.guess_product(i.get("system_id"), text, groups)


def feature_product(systems: Systems, f: dict) -> str:
    return systems.guess_product(f.get("system_id"), " ".join(str(f.get(k) or "") for k in ("title", "how", "where")))


def compose_announcement(db: DB, systems: Systems, issue_ids: list[int], feature_keys: list[str],
                         products: dict[str, str] | None = None) -> str:
    """把勾選的已修正問題與新功能整理成一則公告（照範本組字，不用 AI），依系統／子系統分段，
    每項寫出問題與怎麼解決。products：{"i:編號" 或 "f:新功能key": 子系統}，管理者在頁面上選的。"""
    products = products or {}
    issues = [i for i in (db.issue(x) for x in issue_ids) if i]
    feats = pending_features_by_key(db, feature_keys)
    sections: dict[tuple[str, str], dict] = {}
    for i in issues:
        sid = i.get("system_id") or UNKNOWN
        prod = products.get(f"i:{i['id']}", issue_product(db, systems, i))
        sections.setdefault((sid, prod), {"fixed": [], "new": []})["fixed"].append(i)
    for f in feats:
        place = products.get(f"f:{f['date']}|{f['system_id']}|{f['title']}")   # 「系統|子系統」
        sid, prod = f["system_id"], feature_product(systems, f)
        if place:
            psid, _, pprod = place.partition("|")
            if systems.valid(psid):
                sid, prod = psid, pprod if pprod in systems.products(psid) else ""
        sections.setdefault((sid, prod), {"fixed": [], "new": []})["new"].append(f)

    def order(k):
        sid, prod = k
        ps = systems.products(sid)
        return (systems.ids().index(sid) if sid in systems.ids() else 99, ps.index(prod) if prod in ps else 99)

    lines = ["各位夥伴好，系統最近的更新如下："]
    for (sid, prod) in sorted(sections, key=order):
        sec = sections[(sid, prod)]
        lines += ["", f"【{prod or re.sub(r'[（(].*$', '', systems.name(sid))}】"]
        if sec["fixed"]:
            lines.append("✅ 已修正")
            for n, i in enumerate(sec["fixed"], 1):
                lines.append(f"{n}. {i['title']}")
                if i.get("resolution_note"):
                    lines.append(f"   → {i['resolution_note']}")
                if i.get("resolution_location"):
                    lines.append(f"   📍 {i['resolution_location']}")
        if sec["new"]:
            lines.append("✨ 新功能")
            for n, f in enumerate(sec["new"], 1):
                lines.append(f"{n}. {f['title']}")
                if f.get("how"):
                    lines.append(f"   → {f['how']}")
                if f.get("where"):
                    lines.append(f"   📍 {f['where']}")
    lines += ["", "使用上有任何問題，歡迎在群組告訴我們，謝謝！"]
    return "\n".join(lines)


def pending_features_by_key(db: DB, keys: list[str]) -> list[dict]:
    out = []
    for date, sid, title in _feature_keys(keys):
        d = db.daily(date, sid) or {}
        f = next((x for x in d.get("features") or [] if x["title"] == title), None)
        if f:
            out.append(dict(f, date=date, system_id=sid))
    return out


def default_announce_groups(db: DB, issue_ids: list[int], feature_keys: list[str]) -> list[str]:
    """預設要發送的群組：提出這些問題的群組＋有使用這些新功能所屬系統的群組。"""
    gids: list[str] = []
    for iid in issue_ids:
        gids += [g["id"] for g in announcement_groups(db, iid)]
    sids = {sid for _, sid, _ in _feature_keys(feature_keys)}
    if sids:
        for g in db.groups(active_only=True):
            if not g.get("excluded") and not g.get("summary_only") and sids & set(g.get("systems") or []):
                gids.append(g["id"])
    return list(dict.fromkeys(gids))


def mark_announced(db: DB, issue_ids: list[int], feature_keys: list[str], now: datetime) -> None:
    """整批標記「已公告」：問題不再產生公告草稿（相關的待發草稿作廢）、新功能從待公告清單移除。"""
    for iid in issue_ids:
        i = db.issue(iid)
        if i and i["status"] == "resolved" and not i.get("announced_at"):
            db.update_issue(iid, now, announced_at=now.isoformat())
    by_day: dict[tuple[str, str], list[str]] = {}
    for date, sid, title in _feature_keys(feature_keys):
        by_day.setdefault((date, sid), []).append(title)
    for (date, sid), titles in by_day.items():
        d = db.daily(date, sid)
        if d:
            done = list(dict.fromkeys((d.get("announced_features") or []) + titles))
            db.set_daily(date, sid, {k: v for k, v in d.items() if k not in ("date", "system_id")} | {"announced_features": done})
    dedupe_drafts(db, now)


def record_marked(db: DB, now: datetime, text: str, issue_ids: list[int], feature_keys: list[str],
                  group_ids: list[str], author: str = "") -> list[int]:
    """「不發送，只標記已公告」也留紀錄（status=marked）：公告文字、問題、新功能、勾選的群組、誰標記的。
    勾了群組就每個群組一筆（表示已用其他方式公告到該群組）；沒勾就一筆不指定群組。"""
    out = []
    for gid in (group_ids or [""]):
        aid = db.add_announcement(gid, now.strftime("%Y-%m-%d"), text, issue_ids, now)
        db.s.update("announcements", aid, {"status": "marked", "sent_at": now.isoformat(), "author": author,
                                           "features": json.dumps([k.split("|", 2)[-1] for k in feature_keys],
                                                                  ensure_ascii=False)})
        out.append(aid)
    return out


def backfill_marked(db: DB, systems: Systems, now: datetime) -> list[int]:
    """補記：已標記公告（問題 announced_at、新功能 announced_features）卻沒有任何公告紀錄的
    （例如舊版標記時還不會留紀錄），補一筆 marked 紀錄。同一次標記（同一時間）的問題合成一筆。"""
    anns = db.announcements()
    recorded_ids = {i for a in anns if a["status"] in ("sent", "marked") for i in json.loads(a["issue_ids"] or "[]")}
    recorded_feats = {t for a in anns if a["status"] in ("sent", "marked") for t in json.loads(a.get("features") or "[]")}
    by_time: dict[str, list[int]] = {}
    for i in db.all_issues():
        if i.get("announced_at") and i["id"] not in recorded_ids:
            by_time.setdefault(i["announced_at"], []).append(i["id"])
    start = (now - timedelta(days=120)).strftime("%Y-%m-%d")
    feats = []
    for d in db.dailies(start, (now + timedelta(days=1)).strftime("%Y-%m-%d")):
        for t in d.get("announced_features") or []:
            if t not in recorded_feats:
                feats.append(f"{d['date']}|{d['system_id']}|{t}")
    made = []
    for at, ids in sorted(by_time.items()):
        made += record_marked(db, now, compose_announcement(db, systems, ids, []), ids, [], [], "（補記）")
        db.s.update("announcements", made[-1], {"sent_at": at, "for_date": at[:10]})
    if feats:
        made += record_marked(db, now, _compose_marked_features(db, systems, feats), [], feats, [], "（補記）")
    return made


def _compose_marked_features(db: DB, systems: Systems, keys: list[str]) -> str:
    """已標記的新功能（不在待公告清單裡了）組成文字。"""
    out = ["（補記）以下新功能已標記為已公告："]
    for date, sid, title in _feature_keys(keys):
        out.append(f"- {re.sub(r'[（(].*$', '', systems.name(sid))}：{title}（{date}）")
    return "\n".join(out)


def send_combined(db: DB, line, now: datetime, group_ids: list[str], text: str, issue_ids: list[int],
                  feature_keys: list[str], author: str = "") -> list[tuple[int, str]]:
    """把整理好的公告發送到勾選的群組，接著把這些問題與新功能標記為已公告。"""
    ids = [db.add_announcement(gid, now.strftime("%Y-%m-%d"), text, issue_ids, now) for gid in group_ids]
    for aid in ids:
        db.s.update("announcements", aid, {"author": author, "features": json.dumps(
            [k.split("|", 2)[-1] for k in feature_keys], ensure_ascii=False)})
    results = []
    for aid in ids:
        a = db.announcement(aid)
        try:
            line.push(a["group_id"], text)
            db.set_announcement_status(aid, "sent", now)
            results.append((aid, "已發送"))
        except Exception as e:  # noqa: BLE001
            log.exception("push failed")
            db.set_announcement_status(aid, "failed", now, error=str(e))
            results.append((aid, f"失敗：{e}"))
    mark_announced(db, issue_ids, feature_keys, now)
    return results


def announcement_groups(db: DB, issue_id: int) -> list[dict]:
    """這個問題要發公告的群組：提出過這個問題、機器人還在、而且不是「不收集／只歸納」的群組。"""
    out = []
    for gid in db.issue_groups(issue_id):
        g = db.group(gid)
        if g and g.get("active") and not g.get("excluded") and not g.get("summary_only"):
            out.append(g)
    return out


def announce_issue(db: DB, llm: LLM, systems: Systems, issue_id: int, now: datetime) -> list[int]:
    """立即替這個問題產生公告草稿（每個相關群組一則）。已發送、已略過或已有草稿的群組不會重複產生。"""
    i = db.issue(issue_id)
    if not i or i["status"] != "resolved" or i.get("announced_at"):
        return []
    drafts = []
    for g in announcement_groups(db, issue_id):
        if issue_id in (db.announced_issue_ids(g["id"]) | db.pending_issue_ids(g["id"])):
            continue
        text = llm.announcement(db.group_label(g["id"]), announce_items([i]))
        drafts.append(db.add_announcement(g["id"], now.strftime("%Y-%m-%d"), text, [issue_id], now))
    return drafts


def send_announcements(db: DB, line, now: datetime, ids: list[int] | None = None) -> list[tuple[int, str]]:
    """推播草稿。回傳 [(草稿編號, 結果)]。"""
    results = []
    dedupe_drafts(db, now)      # 先作廢重複的草稿，避免同一個群組收到兩次
    for d in db.drafts():
        if ids and d["id"] not in ids:
            continue
        try:
            line.push(d["group_id"], d["text"])
            db.set_announcement_status(d["id"], "sent", now)
            results.append((d["id"], "已發送"))
        except Exception as e:  # noqa: BLE001
            log.exception("push failed")
            db.set_announcement_status(d["id"], "failed", now, error=str(e))
            results.append((d["id"], f"失敗：{e}"))
    return results
