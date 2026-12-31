"""資料存取層：所有讀寫都經過這裡，底層是 Firestore（見 store.py）。

集合：
  groups         LINE 群組（文件 id = LINE groupId）
  messages       收集到的訊息（id 為流水號）
  feedback       從訊息萃取出的回饋
  issues         歸類後的問題
  announcements  修正公告
  reports        日報／成效評估（文件 id = 檔名）
  kv             其他狀態（上次評估時間、上次處理的 commit…）

時間一律存成含時區的 ISO 字串（同一時區），可以直接用字串比較大小。
"""
from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from .store import DocStore

CLOSED = ("resolved", "wontfix", "merged")


class DB:
    def __init__(self, store: DocStore):
        self.s: DocStore = store

    # ================================================================ groups
    def upsert_group(self, group_id: str, now: datetime, name: str | None = None) -> None:
        cur = self.s.get("groups", group_id)
        if cur:
            fields: dict[str, Any] = {"active": True, "left_at": None}
            if name:
                fields["name"] = name
            self.s.update("groups", group_id, fields)
        else:
            self.s.set("groups", group_id, {"id": group_id, "name": name, "company": name, "active": True,
                                            "joined_at": now.isoformat(), "msg_count": 0, "last_msg_at": None})

    def update_group_name(self, group_id: str, name: str | None, now: datetime) -> None:
        """更新 LINE 群組名稱；還沒設定中心名稱的，中心名稱也跟著更新。"""
        g = self.group(group_id)
        if not g:
            return
        fields: dict[str, Any] = {"name_checked_at": now.isoformat()}
        if name and name != g.get("name"):
            fields["name"] = name
            if not g.get("center_set"):
                fields["company"] = name
        self.s.update("groups", group_id, fields)

    def group(self, group_id: str) -> dict | None:
        return self.s.get("groups", group_id)

    def groups(self, active_only: bool = False) -> list[dict]:
        rows = self.s.find("groups")
        if active_only:
            rows = [g for g in rows if g.get("active")]
        return sorted(rows, key=lambda g: g.get("joined_at") or "")

    MODES = ("full", "summary", "off")

    def set_group_mode(self, group_id: str, mode: str) -> bool:
        """full＝收集＋歸納＋分析；summary＝收集＋歸納、不讀程式碼分析；off＝不收集。"""
        if mode not in self.MODES or not self.group(group_id):
            return False
        self.s.update("groups", group_id, {"excluded": mode == "off", "summary_only": mode == "summary"})
        return True

    @staticmethod
    def group_mode(g: dict) -> str:
        return "off" if g.get("excluded") else ("summary" if g.get("summary_only") else "full")

    def set_group_excluded(self, group_id: str, excluded: bool) -> bool:
        """不收集：之後的訊息不記錄、不分析（機器人仍留在群組）。"""
        if not self.group(group_id):
            return False
        self.s.update("groups", group_id, {"excluded": bool(excluded)})
        return True

    def is_excluded(self, group_id: str) -> bool:
        g = self.group(group_id)
        return bool(g and g.get("excluded"))

    def set_group_systems(self, group_id: str, system_ids: list[str]) -> bool:
        """這個群組使用哪些系統（AI 判斷回饋屬於哪個系統時，優先從這些系統中選）。"""
        if not self.group(group_id):
            return False
        self.s.update("groups", group_id, {"systems": list(system_ids)})
        return True

    # 各單位登入各系統用的帳號密碼：獨立集合（id＝groupId），不放進 groups，
    # 避免跟著群組資料被列表、統計或送給 Claude。
    def group_accounts(self, group_id: str) -> list[dict]:
        doc = self.s.get("accounts", group_id) or {}
        try:
            items = json.loads(doc.get("items") or "[]")
        except ValueError:
            items = []
        return [x for x in items if isinstance(x, dict)]

    def all_group_accounts(self) -> dict[str, list[dict]]:
        out = {}
        for doc in self.s.find("accounts"):
            try:
                items = json.loads(doc.get("items") or "[]")
            except ValueError:
                items = []
            if doc.get("group_id"):
                out[doc["group_id"]] = [x for x in items if isinstance(x, dict)]
        return out

    def set_group_accounts(self, group_id: str, items: list[dict], now: datetime) -> bool:
        if not self.group(group_id):
            return False
        clean = [{"system_id": str(x.get("system_id") or ""), "account": str(x.get("account") or "").strip(),
                  "password": str(x.get("password") or ""), "note": str(x.get("note") or "").strip()}
                 for x in items]
        clean = [x for x in clean if x["account"] or x["password"]]
        self.s.set("accounts", group_id, {"group_id": group_id, "items": json.dumps(clean, ensure_ascii=False),
                                          "updated_at": now.isoformat()})
        return True

    def find_group_by_suffix(self, code: str) -> dict | None:
        return next((g for g in self.groups() if code and g["id"].endswith(code)), None)

    def set_group_company(self, group_id: str, company: str) -> bool:
        if not self.group(group_id):
            return False
        self.s.update("groups", group_id, {"company": company, "center_set": True})
        return True

    def deactivate_group(self, group_id: str, now: datetime | None = None) -> None:
        if self.group(group_id):
            self.s.update("groups", group_id, {"active": False, "left_at": now.isoformat() if now else None})

    def group_label(self, group_id: str) -> str:
        g = self.group(group_id) if group_id else None
        if not g:
            return (group_id or "")[-6:]
        return g.get("company") or g.get("name") or group_id[-6:]

    # ================================================================ messages
    def add_message(self, **m: Any) -> bool:
        """新增訊息；同一則 LINE 訊息重送時不重複存。"""
        line_id = m.get("line_message_id")
        if line_id and self.s.find("messages", [("line_message_id", "==", line_id)], limit=1):
            return False
        mid = self.s.next_id("messages")
        self.s.set("messages", mid, {
            "id": mid,
            "line_message_id": line_id,
            "group_id": m["group_id"],
            "user_id": m.get("user_id"),
            "display_name": m.get("display_name"),
            "kind": m["kind"],
            "text": m.get("text"),
            "image_ref": m.get("image_ref"),
            "quoted_message_id": m.get("quoted_message_id"),
            "created_at": m["created_at"],
            "processed": False,
        })
        if self.group(m["group_id"]):
            self.s.increment("groups", m["group_id"], "msg_count")
            self.s.update("groups", m["group_id"], {"last_msg_at": m["created_at"]})
        return True

    def message(self, mid: int) -> dict | None:
        return self.s.get("messages", mid)

    def messages_by_ids(self, ids: list[int]) -> list[dict]:
        return sorted(self.s.find("messages", [("id", "in", list(ids))]), key=lambda m: m["id"]) if ids else []

    def unprocessed_messages(self) -> dict[str, list[dict]]:
        rows = sorted(self.s.find("messages", [("processed", "==", False)]), key=lambda m: m["id"])
        out: dict[str, list[dict]] = {}
        for r in rows:
            out.setdefault(r["group_id"], []).append(r)
        return out

    def mark_processed(self, ids: list[int]) -> None:
        for i in ids:
            self.s.update("messages", i, {"processed": True})

    def count_messages(self, since: str | None = None, group_id: str | None = None,
                       unprocessed: bool = False) -> int:
        where: list = []
        if group_id:
            where.append(("group_id", "==", group_id))
        if since:
            where.append(("created_at", ">=", since))
        if unprocessed:
            where.append(("processed", "==", False))
        return self.s.count("messages", where)

    def message_times(self, since: str, group_id: str | None = None) -> list[str]:
        where: list = [("created_at", ">=", since)]
        if group_id:
            where.insert(0, ("group_id", "==", group_id))
        return [m["created_at"] for m in self.s.find("messages", where, fields=["created_at"])]

    @staticmethod
    def month_range(month: str) -> tuple[str, str]:
        """'2026-12' → ('2026-12-01', '2027-01-01')；時間字串可以直接用字串比較。"""
        y, m = (int(x) for x in month.split("-")[:2])
        ny, nm = (y + 1, 1) if m == 12 else (y, m + 1)
        return f"{y:04d}-{m:02d}-01", f"{ny:04d}-{nm:02d}-01"

    def messages_in_month(self, group_id: str | list[str], month: str) -> list[dict]:
        """某個月份的所有訊息（舊到新）。"""
        ids = [group_id] if isinstance(group_id, str) and group_id else list(group_id or [])
        where = [("group_id", "==", ids[0])] if len(ids) == 1 else ([("group_id", "in", ids)] if ids else [])
        start, end = self.month_range(month)
        where += [("created_at", ">=", start), ("created_at", "<", end)]
        return sorted(self.s.find("messages", where), key=lambda m: m["id"])

    def count_messages_between(self, group_id: str, start: str, end: str) -> int:
        """某群組在 [start, end) 期間的訊息數（日期字串 YYYY-MM-DD 即可比較）。"""
        return self.s.count("messages", [("group_id", "==", group_id), ("created_at", ">=", start),
                                         ("created_at", "<", end)])

    def count_messages_in_month(self, group_ids: list[str], month: str) -> int:
        start, end = self.month_range(month)
        return sum(self.s.count("messages", [("group_id", "==", g), ("created_at", ">=", start), ("created_at", "<", end)])
                   for g in group_ids)

    def messages_page(self, group_id: str | list[str] = "", q: str = "", page: int = 1,
                      size: int = 100, search_window: int = 3000, month: str = "") -> tuple[list[dict], int]:
        """分頁列出訊息（新到舊）。group_id 可以是一個或多個群組；month（YYYY-MM）只看那個月；
        有關鍵字時在最近 search_window 則中搜尋。"""
        ids = [group_id] if isinstance(group_id, str) and group_id else list(group_id or [])
        where = [("group_id", "==", ids[0])] if len(ids) == 1 else ([("group_id", "in", ids)] if ids else [])
        page = max(1, page)
        if month:
            rows = list(reversed(self.messages_in_month(ids, month)))
            if q:
                ql = q.lower()
                rows = [m for m in rows if ql in (m.get("text") or "").lower() or ql in (m.get("display_name") or "").lower()]
            return rows[(page - 1) * size: page * size], len(rows)
        if q:
            recent = self.s.find("messages", where, order_by="id", desc=True, limit=search_window)
            ql = q.lower()
            hits = [m for m in recent if ql in (m.get("text") or "").lower() or ql in (m.get("display_name") or "").lower()]
            return hits[(page - 1) * size: page * size], len(hits)
        total = self.s.count("messages", where)
        rows = self.s.find("messages", where, order_by="id", desc=True, limit=size, offset=(page - 1) * size)
        return rows, total

    # ================================================================ issues
    def all_issues(self) -> list[dict]:
        return sorted(self.s.find("issues"), key=lambda i: i["id"])

    def open_issues(self) -> list[dict]:
        return [i for i in self.all_issues() if i["status"] not in CLOSED]

    def issue(self, issue_id: int) -> dict | None:
        return self.s.get("issues", int(issue_id)) if issue_id else None

    def create_issue(self, title: str, kind: str, summary: str, module: str | None, now: datetime,
                     system_id: str = "unknown") -> int:
        iid = self.s.next_id("issues")
        self.s.set("issues", iid, {
            "id": iid, "system_id": system_id, "title": title, "kind": kind, "summary": summary, "module": module,
            "status": "open",
            "priority": None, "analysis": None, "resolution_note": None, "resolution_location": None,
            "resolved_at": None, "fix_commits": None, "auto_resolved": 0, "status_changed_at": now.isoformat(),
            "created_at": now.isoformat(), "updated_at": now.isoformat(),
        })
        return iid

    def update_issue(self, issue_id: int, now: datetime, **fields: Any) -> None:
        if not fields:
            return
        if "analysis" in fields and not isinstance(fields["analysis"], (str, type(None))):
            fields["analysis"] = json.dumps(fields["analysis"], ensure_ascii=False)
        fields["updated_at"] = now.isoformat()
        if "status" in fields:
            cur = self.issue(issue_id)
            if cur and cur.get("status") != fields["status"]:
                fields["status_changed_at"] = now.isoformat()   # 狀態改變的時間（列表顯示用）
        self.s.update("issues", int(issue_id), fields)

    def issues_resolved_since(self, since_iso: str) -> list[dict]:
        return [i for i in self.all_issues()
                if i["status"] in ("resolved", "wontfix") and (i.get("resolved_at") or "") > since_iso]

    # ---------------- 手動整理（協作）----------------
    def add_issue_note(self, issue_id: int, author: str, text: str, now: datetime) -> None:
        i = self.issue(issue_id)
        notes = json.loads(i.get("notes") or "[]")
        notes.append({"at": now.isoformat(), "author": author, "text": text})
        self.update_issue(issue_id, now, notes=json.dumps(notes, ensure_ascii=False))

    def move_feedback(self, feedback_id: int, issue_id: int) -> None:
        f = self.s.get("feedback", feedback_id)
        target = self.issue(issue_id)
        if not f or not target:
            raise KeyError("回饋或問題不存在")
        self.s.update("feedback", feedback_id, {"issue_id": int(issue_id), "system_id": target.get("system_id")})

    def issue_groups(self, issue_id: int) -> list[str]:
        return sorted({f["group_id"] for f in self.issue_feedback(issue_id) if f.get("group_id")})   # 空白＝已改為手動新增

    def issue_feedback(self, issue_id: int) -> list[dict]:
        return sorted(self.s.find("feedback", [("issue_id", "==", int(issue_id))]), key=lambda f: f["id"])

    def issues_for_group(self, group_id: str) -> list[dict]:
        ids = {f["issue_id"] for f in self.feedback_for_group(group_id) if f.get("issue_id")}
        return [i for i in self.all_issues() if i["id"] in ids]

    # ================================================================ feedback
    def add_feedback(self, *, group_id: str, message_ids: list[int], reporter: str | None, kind: str,
                     title: str, detail: str, severity: str | None, digest_date: str, now: datetime,
                     system_id: str = "unknown", asked_at: str | None = None) -> int:
        fid = self.s.next_id("feedback")
        self.s.set("feedback", fid, {
            "id": fid, "group_id": group_id, "issue_id": None, "system_id": system_id,
            "asked_at": asked_at or now.isoformat(), "message_ids": json.dumps(message_ids),
            "reporter": reporter, "kind": kind, "title": title, "detail": detail, "severity": severity,
            "digest_date": digest_date, "created_at": now.isoformat(),
        })
        return fid

    def link_feedback(self, feedback_id: int, issue_id: int) -> None:
        self.s.update("feedback", feedback_id, {"issue_id": int(issue_id)})

    def all_feedback(self) -> list[dict]:
        return sorted(self.s.find("feedback"), key=lambda f: f["id"])

    def unlinked_feedback(self) -> list[dict]:
        return [f for f in self.all_feedback() if not f.get("issue_id")]

    def feedback_for_group(self, group_id: str) -> list[dict]:
        return sorted(self.s.find("feedback", [("group_id", "==", group_id)]), key=lambda f: f["id"])

    # ================================================================ announcements
    def announcements(self) -> list[dict]:
        return sorted(self.s.find("announcements"), key=lambda a: a["id"], reverse=True)

    def announcement(self, ann_id: int) -> dict | None:
        return self.s.get("announcements", int(ann_id))

    def announced_issue_ids(self, group_id: str) -> set[int]:
        ids: set[int] = set()
        for a in self.s.find("announcements", [("group_id", "==", group_id)]):
            # 已發送、或管理者按了「略過」（skipped：舊版的略過也算）→ 這些問題不再為這個群組產生草稿
            if a["status"] in ("sent", "skipped", "marked"):
                ids.update(json.loads(a["issue_ids"]))
        return ids

    def pending_issue_ids(self, group_id: str) -> set[int]:
        """已經有待發草稿（還沒發送、也沒略過）的問題，不要重複產生草稿。"""
        ids: set[int] = set()
        for a in self.s.find("announcements", [("group_id", "==", group_id)]):
            if a["status"] in ("draft", "failed"):
                ids.update(json.loads(a["issue_ids"]))
        return ids

    def add_announcement(self, group_id: str, for_date: str, text: str, issue_ids: list[int], now: datetime) -> int:
        aid = self.s.next_id("announcements")
        self.s.set("announcements", aid, {
            "id": aid, "group_id": group_id, "for_date": for_date, "text": text,
            "issue_ids": json.dumps(issue_ids), "status": "draft", "error": None,
            "created_at": now.isoformat(), "sent_at": None,
        })
        return aid

    def drafts(self) -> list[dict]:
        return sorted((a for a in self.announcements() if a["status"] in ("draft", "failed")), key=lambda a: a["id"])

    def set_announcement_status(self, ann_id: int, status: str, now: datetime, error: str | None = None) -> None:
        if not self.announcement(ann_id):
            return
        self.s.update("announcements", int(ann_id), {
            "status": status, "error": error, "sent_at": now.isoformat() if status == "sent" else None})

    # ================================================================ changes（系統修改紀錄）
    def add_change(self, record: dict, now: datetime) -> int:
        cid = self.s.next_id("changes")
        self.s.set("changes", cid, {"id": cid, "created_at": now.isoformat(), **record})
        return cid

    def changes(self, system_id: str | None = None) -> list[dict]:
        where = [("system_id", "==", system_id)] if system_id else []
        return sorted(self.s.find("changes", where), key=lambda c: c["id"], reverse=True)

    # ================================================================ daily_updates（每日更新：每天每個系統一筆）
    def daily(self, date: str, system_id: str) -> dict | None:
        return self.s.get("daily_updates", f"{date}_{system_id}")

    def set_daily(self, date: str, system_id: str, data: dict) -> None:
        self.s.set("daily_updates", f"{date}_{system_id}", {"date": date, "system_id": system_id, **data})

    def dailies(self, start: str, end: str) -> list[dict]:
        """start <= 日期 < end（YYYY-MM-DD）。"""
        rows = self.s.find("daily_updates", [("date", ">=", start), ("date", "<", end)])
        return sorted(rows, key=lambda d: (d["date"], d["system_id"]), reverse=True)

    # ================================================================ events（行事曆）
    def add_event(self, data: dict, now: datetime) -> int:
        eid = self.s.next_id("events")
        self.s.set("events", eid, {"id": eid, **data, "created_at": now.isoformat(), "updated_at": now.isoformat()})
        return eid

    def event(self, event_id: int) -> dict | None:
        return self.s.get("events", int(event_id))

    def update_event(self, event_id: int, data: dict, now: datetime) -> None:
        self.s.update("events", int(event_id), {**data, "updated_at": now.isoformat()})

    def delete_event(self, event_id: int) -> None:
        self.s.delete("events", int(event_id))

    def events(self, start: str, end: str) -> list[dict]:
        """start <= 日期 < end（YYYY-MM-DD），依日期、時間排序（沒填時間的排在當天最前面）。"""
        rows = self.s.find("events", [("date", ">=", start), ("date", "<", end)])
        return sorted(rows, key=lambda e: (e["date"], e.get("start") or "", e["id"]))

    # ================================================================ reports
    def save_report(self, name: str, content: str, now: datetime) -> None:
        self.s.set("reports", name, {"name": name, "content": content, "created_at": now.isoformat()})

    def report(self, name: str) -> dict | None:
        return self.s.get("reports", name) if name else None

    def report_names(self) -> list[str]:
        return sorted((r["name"] for r in self.s.find("reports", fields=["name"])), reverse=True)

    # ================================================================ kv
    def get_kv(self, key: str) -> str | None:
        r = self.s.get("kv", key)
        return r["value"] if r else None

    def set_kv(self, key: str, value: str) -> None:
        self.s.set("kv", key, {"value": value})
