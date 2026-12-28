"""「修改回報」Markdown：處理完問題後，把怎麼改的、在哪裡回報給 David。

格式（範例）：

    # 修改回報
    - 系統：daycare
    - 問題：#12, #15
    - 日期：2026-11-28
    - 修改者：Eva
    - commit：abc1234

    ## #12 匯出缺出貨日期
    - 怎麼改的：匯出 Excel 新增「出貨日期」欄位
    - 在哪裡：訂單管理 → 匯出 Excel

    ## #15 低庫存提醒
    - 怎麼改的：……
    - 在哪裡：……

    ## 技術說明
    - 修改檔案：app/Exports/OrderExport.php
    - ……

    ## 注意事項
    - ……

「怎麼改的」「在哪裡」會出現在給客戶的公告；其他段落只留在系統修改紀錄裡給內部參考。
也可以不分問題，直接寫一段「## 怎麼改的」「## 在哪裡」，套用到所有列出的問題。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

HEADER = "# 修改回報"
_KEYS = {
    "系統": "system", "問題": "issues", "日期": "date", "修改者": "author", "負責人": "author",
    "commit": "commits", "Commit": "commits", "COMMIT": "commits",
}
_HOW = ("怎麼改的", "怎麼改", "修改內容", "改了什麼")
_WHERE = ("在哪裡", "位置", "操作位置")


@dataclass
class ParsedReport:
    system: str = ""
    issue_ids: list[int] = field(default_factory=list)
    date: str = ""
    author: str = ""
    commits: list[str] = field(default_factory=list)
    per_issue: dict[int, dict[str, str]] = field(default_factory=dict)   # {12: {"how": .., "where": ..}}
    how: str = ""                                                         # 不分問題的共用說明
    where: str = ""
    title: str = ""
    errors: list[str] = field(default_factory=list)

    def how_for(self, iid: int) -> str:
        return (self.per_issue.get(iid, {}).get("how") or self.how).strip()

    def where_for(self, iid: int) -> str:
        return (self.per_issue.get(iid, {}).get("where") or self.where).strip()


def is_report(text: str) -> bool:
    return (text or "").lstrip().startswith(HEADER)


def _key_value(line: str) -> tuple[str, str] | None:
    m = re.match(r"^\s*[-*]?\s*\**([^:：*]+?)\**\s*[:：]\s*(.*)$", line)
    return (m.group(1).strip(), m.group(2).strip()) if m else None


def parse(text: str) -> ParsedReport:
    """解析修改回報。不完整的地方記在 errors，不丟例外。"""
    rep = ParsedReport()
    if not is_report(text):
        rep.errors.append(f"第一行要是「{HEADER}」")
        return rep
    section: tuple[str, int | None] = ("meta", None)   # (種類, 問題編號)
    field_name: str | None = None                       # 多行內容接續到哪個欄位
    for raw in text.splitlines()[1:]:
        line = raw.rstrip()
        h = re.match(r"^##\s+(.*)$", line)
        if h:
            heading = h.group(1).strip()
            m = re.match(r"^#?(\d+)\b\s*(.*)$", heading)
            if m:
                section, field_name = ("issue", int(m.group(1))), None
                rep.per_issue.setdefault(int(m.group(1)), {})
            elif any(heading.startswith(k) for k in _HOW):
                section, field_name = ("how", None), "how"
            elif any(heading.startswith(k) for k in _WHERE):
                section, field_name = ("where", None), "where"
            else:
                section, field_name = ("other", None), None
            continue
        kind, iid = section
        if kind == "meta":
            kv = _key_value(line)
            if kv and kv[0] in _KEYS:
                k, v = _KEYS[kv[0]], kv[1]
                if k == "issues":
                    rep.issue_ids += [int(x) for x in re.findall(r"\d+", v) if int(x) not in rep.issue_ids]
                elif k == "commits":
                    rep.commits += [x for x in re.split(r"[,\s，、]+", v) if x]
                else:
                    setattr(rep, k, v)
            continue
        if kind == "issue":
            kv = _key_value(line)
            if kv and any(kv[0].startswith(k) for k in _HOW):
                field_name = "how"
                rep.per_issue[iid]["how"] = kv[1]
                continue
            if kv and any(kv[0].startswith(k) for k in _WHERE):
                field_name = "where"
                rep.per_issue[iid]["where"] = kv[1]
                continue
            if field_name and line.strip() and not _key_value(line):
                rep.per_issue[iid][field_name] = (rep.per_issue[iid].get(field_name, "") + "\n" + line.strip()).strip()
            elif kv:
                field_name = None   # 其他欄位（例如「技術說明」）只留在紀錄裡
            continue
        if kind in ("how", "where") and line.strip():
            text_line = re.sub(r"^\s*[-*]\s*", "", line).strip()
            if kind == "how":
                rep.how = (rep.how + "\n" + text_line).strip()
            else:
                rep.where = (rep.where + "\n" + text_line).strip()
    # 範本裡的提示文字「（……）」沒有改掉的，視為沒填
    placeholder = re.compile(r"^（[^）]*）$")
    rep.how = "" if placeholder.match(rep.how) else rep.how
    rep.where = "" if placeholder.match(rep.where) else rep.where
    for v in rep.per_issue.values():
        for k in ("how", "where"):
            if placeholder.match(v.get(k, "")):
                v[k] = ""
    for iid in rep.per_issue:
        if iid not in rep.issue_ids:
            rep.issue_ids.append(iid)
    if not rep.issue_ids:
        rep.errors.append("沒有找到問題編號（「- 問題：#12」或「## #12 標題」）")
    for iid in rep.issue_ids:
        if not rep.how_for(iid):
            rep.errors.append(f"#{iid} 沒有寫「怎麼改的」")
    return rep


def template(issues: list[dict], system_id: str, system_name: str, today: str) -> str:
    """產生空白的修改回報（給人填，或附在問題說明裡讓 Claude 照著產生）。"""
    ids = ", ".join(f"#{i['id']}" for i in issues) or "#編號"
    lines = [HEADER, f"- 系統：{system_id}（{system_name}）", f"- 問題：{ids}", f"- 日期：{today}",
             "- 修改者：", "- commit：", ""]
    for i in issues or [{"id": "編號", "title": "問題標題"}]:
        lines += [f"## #{i['id']} {i['title']}", "- 怎麼改的：（用客戶看得懂的話，會出現在公告）",
                  "- 在哪裡：（客戶在系統哪裡看得到，例如：訂單管理 → 匯出 Excel）", ""]
    lines += ["## 技術說明", "- 修改檔案：", "- 改動內容：", "", "## 注意事項", "- "]
    return "\n".join(lines)


# ====================================================================== 系統更新報告
# 開發團隊改了程式後，由 Claude Code 依 git 紀錄整理成這份報告，上傳給 David：
#
#     # 系統更新報告
#     - 系統：daycare
#     - 期間：2026-11-28 ~ 2026-12-04
#     - commit 範圍：abc1234..def5678
#     - 整理者：Eva
#
#     ## 變更項目
#
#     ### 1. 匯出 Excel 新增出貨日期欄位
#     - 類型：修正
#     - 說明：匯出 Excel 多了「出貨日期」欄位
#     - 位置：訂單管理 → 匯出 Excel
#     - 相關問題：#12
#     - commit：abc1234, bcd2345
#     - 技術說明：app/Exports/OrderExport.php 加欄位

UPDATE_HEADER = "# 系統更新報告"
_ITEM_KEYS = {"類型": "kind", "說明": "desc", "位置": "where", "在哪裡": "where", "相關問題": "issues",
              "commit": "commits", "Commit": "commits", "技術說明": "tech", "修改檔案": "tech"}


@dataclass
class ParsedUpdate:
    system: str = ""
    period: str = ""
    commit_range: str = ""
    author: str = ""
    items: list[dict] = field(default_factory=list)   # {"title","kind","desc","where","issues","commits","tech"}
    errors: list[str] = field(default_factory=list)

    @property
    def last_commit(self) -> str:
        """commit 範圍的最後一個（下次從這裡之後開始整理）。"""
        m = re.findall(r"[0-9a-fA-F]{6,40}", self.commit_range.split("..")[-1])
        return m[-1] if m else ""


def is_update_report(text: str) -> bool:
    return (text or "").lstrip().startswith(UPDATE_HEADER)


def parse_update(text: str) -> ParsedUpdate:
    rep = ParsedUpdate()
    if not is_update_report(text):
        rep.errors.append(f"第一行要是「{UPDATE_HEADER}」")
        return rep
    item: dict | None = None
    last_key: str | None = None
    for raw in text.splitlines()[1:]:
        line = raw.rstrip()
        h = re.match(r"^#{2,4}\s+(.*)$", line)
        if h:
            heading = h.group(1).strip()
            if heading.startswith("變更項目"):
                item, last_key = None, None
                continue
            m = re.match(r"^(\d+)[.、)）]\s*(.+)$", heading)
            if m or line.startswith("###"):
                item = {"title": (m.group(2) if m else heading).strip(), "kind": "", "desc": "", "where": "",
                        "issues": [], "commits": [], "tech": ""}
                rep.items.append(item)
                last_key = None
            continue
        kv = _key_value(line)
        if item is None:
            if kv:
                k, v = kv
                if k == "系統":
                    rep.system = v
                elif k == "期間":
                    rep.period = v
                elif k.lower().startswith("commit") or k in ("版本", "commit 範圍"):
                    rep.commit_range = v
                elif k in ("整理者", "修改者"):
                    rep.author = v
            continue
        if kv and kv[0] in _ITEM_KEYS:
            key, v = _ITEM_KEYS[kv[0]], kv[1]
            if key == "issues":
                item["issues"] += [int(x) for x in re.findall(r"#?(\d+)", v) if int(x) not in item["issues"]]
            elif key == "commits":
                item["commits"] += [x for x in re.split(r"[,\s，、]+", v) if x]
            else:
                item[key] = v
            last_key = key if key in ("desc", "tech", "where") else None
        elif last_key and line.strip():
            item[last_key] = (item[last_key] + "\n" + re.sub(r"^\s*[-*]\s*", "", line).strip()).strip()
    placeholder = re.compile(r"^（[^）]*）$")
    for it in rep.items:
        for k in ("kind", "desc", "where", "tech"):
            if placeholder.match(it[k]):
                it[k] = ""
    if not rep.items:
        rep.errors.append("沒有找到任何變更項目（「### 1. 標題」）")
    for n, it in enumerate(rep.items, 1):
        if not it["desc"]:
            rep.errors.append(f"第 {n} 項「{it['title']}」沒有寫「說明」")
    return rep


# ====================================================================== 問題檢查報告
# 不看是哪個群組、也不管上次同步到哪裡：git pull 最新程式後，逐一比對所有未完成的問題，
# 判斷「已解決／部分解決／未解決」，由 Claude Code 寫成這份報告上傳給 David：
#
#     # 問題檢查報告
#     - 系統：daycare
#     - 檢查版本：825b011a
#     - 日期：2026-12-06
#     - 檢查者：Eva
#
#     ## #12 無生命徵象紀錄的服務紀錄仍可申報上傳
#     - 結果：已解決
#     - 怎麼改的：沒有生命徵象的服務紀錄，上傳前會擋下並提示
#     - 在哪裡：服務紀錄 → 申報上傳
#     - 判斷依據：app/Services/UploadService.php 已檢查 vital_signs
#     - commit：abc1234

CHECK_HEADER = "# 問題檢查報告"
RESULTS = {"resolved": "已解決", "partial": "部分解決", "open": "未解決", "unknown": "無法判斷"}


@dataclass
class ParsedCheck:
    system: str = ""
    version: str = ""
    date: str = ""
    author: str = ""
    items: list[dict] = field(default_factory=list)   # {"id","title","result","how","where","basis","commits"}
    errors: list[str] = field(default_factory=list)


def is_check_report(text: str) -> bool:
    return (text or "").lstrip().startswith(CHECK_HEADER)


def _result(v: str) -> str:
    v = (v or "").strip()
    if v.startswith("部分"):
        return "partial"
    if v.startswith(("未解決", "未處理", "沒有", "尚未", "未修")):
        return "open"
    if v.startswith(("已解決", "已修", "解決", "已完成", "完成")):
        return "resolved"
    return "unknown"


def parse_check(text: str) -> ParsedCheck:
    rep = ParsedCheck()
    if not is_check_report(text):
        rep.errors.append(f"第一行要是「{CHECK_HEADER}」")
        return rep
    item: dict | None = None
    last_key: str | None = None
    keys = {"結果": "result", "狀態": "result", "怎麼改的": "how", "怎麼改": "how", "在哪裡": "where", "位置": "where",
            "判斷依據": "basis", "說明": "basis", "原因": "basis", "commit": "commits", "Commit": "commits"}
    for raw in text.splitlines()[1:]:
        line = raw.rstrip()
        h = re.match(r"^#{2,4}\s+#?(\d+)\b\s*(.*)$", line)
        if h:
            item = {"id": int(h.group(1)), "title": h.group(2).strip(), "result": "unknown", "how": "", "where": "",
                    "basis": "", "commits": []}
            rep.items.append(item)
            last_key = None
            continue
        if re.match(r"^#{2,4}\s", line):
            item, last_key = None, None
            continue
        kv = _key_value(line)
        if item is None:
            if kv:
                k, v = kv
                if k == "系統":
                    rep.system = v
                elif k in ("檢查版本", "版本") or k.lower().startswith("commit"):
                    rep.version = v
                elif k == "日期":
                    rep.date = v
                elif k in ("檢查者", "整理者", "修改者"):
                    rep.author = v
            continue
        if kv and kv[0] in keys:
            key, v = keys[kv[0]], kv[1]
            if key == "result":
                item["result"] = _result(v)
            elif key == "commits":
                item["commits"] += [x for x in re.split(r"[,\s，、]+", v) if x and not x.startswith("（")]
            else:
                item[key] = v
            last_key = key if key in ("how", "where", "basis") else None
        elif kv and len(kv[0]) <= 8:
            last_key = None          # 其他欄位（例如「技術說明」）不接到前一個欄位
        elif last_key and line.strip():
            item[last_key] = (item[last_key] + "\n" + re.sub(r"^\s*[-*]\s*", "", line).strip()).strip()
    placeholder = re.compile(r"^（[^）]*）$")
    for it in rep.items:
        for k in ("how", "where", "basis"):
            if placeholder.match(it[k]):
                it[k] = ""
    if not rep.items:
        rep.errors.append("沒有找到任何問題（「## #12 標題」）")
    for it in rep.items:
        if it["result"] == "resolved" and not it["how"]:
            rep.errors.append(f"#{it['id']} 判斷已解決，但沒有寫「怎麼改的」")
    return rep


# ====================================================================== 每日更新報告
# 在 Mac 上執行 tools/david_sync.py：git pull 每個系統 → Claude Code 比對最新程式與所有未解決問題、
# 依 git 紀錄整理新功能 → 自動上傳這份報告給 David：
#
#     # 每日更新報告
#     - 系統：daycare
#     - 日期：2026-12-07
#     - commit 範圍：825b011a..9f3e21a（沒有新的 commit 寫「無更新」）
#     - 檢查版本：9f3e21a
#
#     ## 已解決的問題
#     ### #22 親友紀錄無法列印
#     - 怎麼解：親友聯繫紀錄可列印、下載 PDF
#     - 在哪裡：服務對象 → 個案基本資料 → 編輯個案 →「親友聯繫紀錄」→ 列印
#     - 判斷依據：……
#     - commit：abc1234
#
#     ## 部分解決的問題
#     ### #11 打卡定位誤判
#     - 說明：放寬定位誤差到 100 公尺
#     - 判斷依據：室內定位問題仍在
#
#     ## 新功能
#     ### 1. 排班表可匯出 Excel
#     - 說明：……
#     - 在哪裡：排班 → 匯出
#     - commit：def5678
#
#     ## 其他修改
#     ### 1. 修正交通車排程時區
#     - 說明：……

DAILY_HEADER = "# 每日更新報告"
_DAILY_SECTIONS = (("已解決", "resolved"), ("部分", "partial"), ("新功能", "features"), ("其他", "others"))
_DAILY_KEYS = {"怎麼解": "how", "怎麼改的": "how", "怎麼改": "how", "說明": "how", "在哪裡": "where", "位置": "where",
               "判斷依據": "basis", "原因": "basis", "commit": "commits", "Commit": "commits",
               "修改人": "by", "維修人員": "by", "修改者": "by", "誰改的": "by", "作者": "by",
               "修改日期": "fixed_at", "維修日期": "fixed_at", "完成日期": "fixed_at",
               "更新到 Bitbucket": "pushed_at", "更新到Bitbucket": "pushed_at", "推上 Bitbucket": "pushed_at",
               "上傳 Bitbucket": "pushed_at", "Bitbucket 時間": "pushed_at"}


@dataclass
class ParsedDaily:
    system: str = ""
    date: str = ""
    commit_range: str = ""
    version: str = ""
    resolved: list[dict] = field(default_factory=list)   # {"id","title","how","where","basis","commits"}
    partial: list[dict] = field(default_factory=list)
    features: list[dict] = field(default_factory=list)   # {"title","how","where","commits"}
    others: list[dict] = field(default_factory=list)
    checked: bool = False          # 有「## 已解決的問題」等段落＝真的用 Claude Code 比對過
    backfill: bool = False         # 「- 補比對：…」（david_sync.py --days）：版本沒變也要列新功能
    errors: list[str] = field(default_factory=list)

    @property
    def no_update(self) -> bool:
        r = self.commit_range.strip()
        return not r or r.startswith(("無", "沒有", "（無")) or (".." in r and len(set(x.strip() for x in r.split(".."))) == 1)


def is_daily_report(text: str) -> bool:
    return (text or "").lstrip().startswith(DAILY_HEADER)


def split_daily(text: str) -> list[str]:
    """一個檔案可以有好幾份「# 每日更新報告」（每個系統一份），依標題切開；第一份之前的文字忽略。"""
    chunks, cur = [], None
    for line in (text or "").splitlines():
        if line.strip().startswith(DAILY_HEADER):
            if cur is not None:
                chunks.append("\n".join(cur).strip())
            cur = [line.strip()]
        elif cur is not None:
            if line.strip().startswith("```"):     # Claude 有時會用程式碼區塊包起來
                continue
            cur.append(line)
    if cur is not None:
        chunks.append("\n".join(cur).strip())
    return chunks


def report_headers(text: str) -> list[str]:
    """文字裡每一份報告的標題（依出現順序），用來判斷一次上傳了幾份、哪幾種。"""
    names = (DAILY_HEADER, HEADER, CHECK_HEADER, UPDATE_HEADER)
    return [h for line in (text or "").splitlines() for h in names if line.strip() == h or line.strip().startswith(h + " ")]


def has_daily_report(text: str) -> bool:
    return any(line.strip().startswith(DAILY_HEADER) for line in (text or "").splitlines())


def parse_daily(text: str) -> ParsedDaily:
    rep = ParsedDaily()
    if not is_daily_report(text):
        rep.errors.append(f"第一行要是「{DAILY_HEADER}」")
        return rep
    section = None
    item: dict | None = None
    last_key: str | None = None
    for raw in text.splitlines()[1:]:
        line = raw.rstrip()
        h2 = re.match(r"^##\s+(.*)$", line)
        if h2:
            name = h2.group(1).strip()
            section = next((k for word, k in _DAILY_SECTIONS if name.startswith(word)), None)
            rep.checked = rep.checked or section is not None
            item, last_key = None, None
            continue
        h3 = re.match(r"^###\s+(.*)$", line)
        if h3 and section:
            heading = h3.group(1).strip()
            item = {"title": heading, "how": "", "where": "", "basis": "", "commits": [], "by": "", "fixed_at": "",
                    "pushed_at": ""}
            if section in ("resolved", "partial"):
                m = re.match(r"^#?(\d+)\b\s*(.*)$", heading)
                if not m:
                    item = None
                    continue
                item.update(id=int(m.group(1)), title=m.group(2).strip())
            else:
                m = re.match(r"^\d+[.、)）]\s*(.+)$", heading)
                if m:
                    item["title"] = m.group(1).strip()
            getattr(rep, section).append(item)
            last_key = None
            continue
        kv = _key_value(line)
        if section is None:
            if kv:
                k, v = kv
                if k == "系統":
                    rep.system = v
                elif k == "日期":
                    rep.date = v
                elif k in ("檢查版本", "版本"):
                    rep.version = v
                elif k.lower().startswith("commit"):
                    rep.commit_range = v
                elif k == "補比對":
                    rep.backfill = True
            continue
        if item is None:
            continue
        if kv and kv[0] in _DAILY_KEYS:
            key, v = _DAILY_KEYS[kv[0]], kv[1]
            if key == "commits":
                item["commits"] += [x for x in re.split(r"[,\s，、]+", v) if x and not x.startswith("（")]
            else:
                item[key] = v
            last_key = key if key != "commits" else None
        elif kv and len(kv[0]) <= 8:
            last_key = None
        elif last_key and line.strip():
            item[last_key] = (item[last_key] + "\n" + re.sub(r"^\s*[-*]\s*", "", line).strip()).strip()
    placeholder = re.compile(r"^（[^）]*）$")
    for lst in (rep.resolved, rep.partial, rep.features, rep.others):
        for it in lst:
            for k in ("how", "where", "basis", "by", "fixed_at", "pushed_at"):
                if placeholder.match(it[k]):
                    it[k] = ""
    for lst in ("features", "others"):     # 「（無）」之類的空項目
        setattr(rep, lst, [x for x in getattr(rep, lst) if x["title"] and not placeholder.match(x["title"])])
    if not rep.system:
        rep.errors.append("沒有寫「- 系統：」")
    if rep.date and not re.match(r"^\d{4}-\d{2}-\d{2}$", rep.date):
        rep.errors.append(f"日期格式要是 YYYY-MM-DD（目前是 {rep.date}）")
    return rep
