#!/usr/bin/env python3
"""每日更新：在你的 Mac 上執行，把 ~/workspace/ 裡的系統更新到 Bitbucket 最新版，比對 David 的未解決問題，結果上傳給 David。

用法（在終端機）：
    python3 ~/feedback-bot/tools/david_sync.py --check     # 只檢查：每個資料夾對應哪個系統、目前狀態、執行時會做什麼（不改任何東西）
    python3 ~/feedback-bot/tools/david_sync.py             # 更新＋比對＋上傳
    python3 ~/feedback-bot/tools/david_sync.py --only daycare   # 只跑某個系統

每個系統做的事：
    1. 從 Bitbucket 抓下所有分支（git fetch），找出主分支（通常是 master）
    2. 更新你的資料夾：
       - 停在已經合併進 master 的分支（例如修完問題沒切回來）→ 自動切回 master
       - 正在開發、還沒合併的分支或有未 commit 的修改 → 不動你的資料夾，只提醒
       - 所有追蹤 Bitbucket 的本機分支都快轉到最新（不會合併、不會蓋掉你的修改）
       David 有、但 ~/workspace/ 裡沒有的系統 → 自動 git clone 下來
    3. 一律用「Bitbucket 最新的 master」比對：資料夾不在 master 時，改用 ~/.david-sync/worktrees/ 裡的獨立比對資料夾
    4. 有新的 commit、或有還沒用最新版比對過的問題 → 用 Claude Code（唯讀）比對所有未解決問題；
       不是收集到的問題的修改列為新功能。沒有任何變化 → 不呼叫 Claude Code，只記一筆「今日無更新」
    5. 每項修改補上「更新到 Bitbucket」的時間（進入 master 的時間），把「# 每日更新報告」上傳給 David；
       報告也存一份在 ~/david-sync-reports/

需要：git、Claude Code（claude 指令）、已登入的 gcloud（用來取得上傳密碼 task-token）。
只用 Python 內建模組，macOS 內建的 python3（3.9）就能跑。
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_URL = "https://hokiyachatbot.web.app"
DEFAULT_DIR = Path.home() / "workspace"
REPORT_DIR = Path.home() / "david-sync-reports"
WORKTREE_DIR = Path.home() / ".david-sync" / "worktrees"
CLAUDE_TOOLS = ["Read", "Grep", "Glob", "Bash(git log:*)", "Bash(git show:*)", "Bash(git diff:*)", "Bash(git blame:*)"]
HEADER = "# 每日更新報告"
PUSH_KEY = "更新到 Bitbucket"
FIRST_RUN_DAYS = 14          # 第一次比對（還沒有上次版本）看最近幾天的 commit
TW = dt.timezone(dt.timedelta(hours=8))


def run(cmd, cwd=None, timeout=300, stdin=None):
    # 沒有要餵的輸入時接 /dev/null：輸出被收起來，指令若停下來等人輸入（例如 gcloud 要重新登入）
    # 畫面上看不到提示，只會卡住；接 /dev/null 讓它直接失敗、印出原因
    kw = {"input": stdin} if stdin is not None else {"stdin": subprocess.DEVNULL}
    p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout, **kw)
    return p.returncode, (p.stdout or "").strip(), (p.stderr or "").strip()


def git(repo, *args, timeout=300):
    return run(["git", "-C", str(repo), *args], timeout=timeout)


def last_line(text):
    lines = [x for x in (text or "").splitlines() if x.strip()]
    return lines[-1] if lines else ""


# ---------------------------------------------------------------- David
class David:
    def __init__(self, url, token):
        self.url, self.token = url.rstrip("/"), token

    def _req(self, method, path, body=None, ctype="text/plain; charset=utf-8"):
        req = urllib.request.Request(self.url + path, method=method, data=body,
                                     headers={"X-Task-Token": self.token, "User-Agent": "david-sync",
                                              "Content-Type": ctype, "X-Author": os.environ.get("USER", "")[:40]})
        try:
            with urllib.request.urlopen(req, timeout=90) as r:
                return r.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            if e.code == 403:
                sys.exit("❌ David 拒絕連線（403）：上傳密碼不對。請確認 gcloud 登入的是 hokiyachatbot 專案。")
            raise

    def status(self):
        return json.loads(self._req("GET", "/sync/status"))["systems"]

    def prompt(self, sid, since, head):
        return self._req("GET", f"/sync/prompt/{sid}?since={since}&head={head}")

    def upload(self, md):
        return json.loads(self._req("POST", "/sync/report", md.encode("utf-8")))


def get_token(project):
    if os.environ.get("DAVID_TOKEN"):
        return os.environ["DAVID_TOKEN"].strip()
    relogin = ("   多半是 gcloud 的登入過期了。請先執行下面這行，在瀏覽器登入後再跑一次：\n"
               "     gcloud auth login\n"
               "   （或不用 gcloud：export DAVID_TOKEN=上傳密碼 再執行）")
    try:
        code, out, err = run(["gcloud", "secrets", "versions", "access", "latest", "--secret=task-token",
                              f"--project={project}", "--quiet"], timeout=60)
    except FileNotFoundError:
        sys.exit("❌ 找不到 gcloud 指令。請先安裝並登入 gcloud（部署 David 時用的那個）。")
    except subprocess.TimeoutExpired:
        sys.exit("❌ 向 gcloud 取上傳密碼（task-token）等了 60 秒沒有回應。\n" + relogin)
    if code != 0 or not out:
        sys.exit(f"❌ 取不到上傳密碼（task-token）：{last_line(err)[:300]}\n" + relogin)
    return out


# ---------------------------------------------------------------- 資料夾
SKIP_DIRS = {"node_modules", "vendor", "venv", ".venv", "__pycache__", "storage", "dist", "build", "Library"}


def find_repos(base: Path, max_depth: int = 5):
    """找出 base 底下所有 git 資料夾（最多往下 max_depth 層；找到 repo 就不再往裡面找）。"""
    if not base.is_dir():
        sys.exit(f"❌ 找不到資料夾：{base}")
    repos = []

    def walk(d: Path, depth: int):
        try:
            children = sorted(d.iterdir())
        except (PermissionError, OSError):
            return
        for x in children:
            if not x.is_dir() or x.is_symlink() or x.name.startswith(".") or x.name in SKIP_DIRS:
                continue
            if (x / ".git").exists():
                repos.append(x)
            elif depth < max_depth:
                walk(x, depth + 1)

    if (base / ".git").exists():
        return [base]
    walk(base, 1)
    return repos


def explain_empty(base: Path):
    """找不到任何 git 資料夾時，列出看到的內容，方便判斷原因。"""
    print("沒有找到任何 git 資料夾（含 .git 的資料夾）。這個資料夾裡看到的是：")
    try:
        items = sorted(base.iterdir())
    except OSError as e:
        print(f"  （無法讀取：{e}）")
        return
    for x in items[:30]:
        kind = "📁" if x.is_dir() else "📄"
        print(f"  {kind} {x.name}")
    if not items:
        print("  （空的）")
    print("\n可能原因：① 系統資料夾在更深的地方 → 用 --dir 指定，例如 --dir ~/workspace/福氣科技"
          "\n          ② 搬家時沒有帶到隱藏的 .git 資料夾（例如用 Finder 複製）→ 這些資料夾要重新 git clone"
          "\n          ③ macOS 沒給終端機讀取權限 → 系統設定 → 隱私權與安全性 → 完整磁碟取用權限 → 打開「終端機」")


def origin_url(repo):
    # 讀設定裡原本的網址（get-url 會套用 insteadOf 改寫，可能看不出是哪個 Bitbucket repo）
    code, url, _ = git(repo, "config", "--get", "remote.origin.url", timeout=30)
    return url if code == 0 else ""


def slug_of(url):
    m = re.search(r"(?:bitbucket\.org|github\.com)[:/]+([^/]+/[^/]+?)(?:\.git)?/?$", url or "")
    return m.group(1).lower() if m else ""


def repo_slug(repo):
    url = origin_url(repo)
    return slug_of(url), re.sub(r"//[^@/]+@", "//", url)   # 不顯示網址裡的帳號密碼


def clone_url(template, slug):
    """照現有資料夾的 Bitbucket 網址格式（ssh／https、主機名稱）組出另一個 repo 的網址。"""
    if template:
        new = re.sub(r"[^/:]+/[^/:]+?(\.git)?/?$", slug + ".git", template)
        if new != template:
            return new
    return f"git@bitbucket.org:{slug}.git"


# ---------------------------------------------------------------- git 狀態
def rev(repo, ref):
    code, out, _ = git(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    return out if code == 0 else ""


def short(repo, ref):
    code, out, _ = git(repo, "rev-parse", "--short=8", f"{ref}^{{commit}}")
    return out if code == 0 else ""


def is_ancestor(repo, a, b):
    return git(repo, "merge-base", "--is-ancestor", a, b)[0] == 0


def count(repo, rng):
    code, out, _ = git(repo, "rev-list", "--count", rng)
    return int(out) if code == 0 and out.isdigit() else 0


def is_dirty(repo):
    _, out, _ = git(repo, "status", "--porcelain", "--untracked-files=no")
    return bool(out)


def fetch(repo):
    code, _, err = git(repo, "fetch", "origin", "--prune", "--quiet", timeout=600)
    return code == 0, last_line(err)


def main_ref(repo):
    """Bitbucket 的主分支（origin/HEAD 指向的，通常是 origin/master）。"""
    for attempt in range(2):
        code, out, _ = git(repo, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
        if code == 0 and out and rev(repo, out):
            return out
        if attempt == 0:
            git(repo, "remote", "set-head", "origin", "--auto", timeout=120)
    for b in ("master", "main"):
        if rev(repo, f"refs/remotes/origin/{b}"):
            return f"origin/{b}"
    return ""


def current_branch(repo):
    code, out, _ = git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    return out if code == 0 else "HEAD"


def tracking_branches(repo):
    """本機有追蹤 Bitbucket 的分支：[(分支, 遠端分支)]，遠端已刪除的不列。"""
    _, out, _ = git(repo, "for-each-ref", "--format=%(refname:short)|%(upstream:short)|%(upstream:track)", "refs/heads")
    rows = []
    for line in out.splitlines():
        b, up, track = (line.split("|") + ["", ""])[:3]
        if up.startswith("origin/") and "gone" not in track:
            rows.append((b, up))
    return rows


def inspect(repo, main):
    """看資料夾目前的狀態，決定執行時要做什麼（不改任何東西）。"""
    mb = main.split("/", 1)[1]
    cur = current_branch(repo)
    dirty = is_dirty(repo)
    on_main = cur == mb
    merged = (not on_main) and is_ancestor(repo, "HEAD", main)
    local_main = rev(repo, f"refs/heads/{mb}")
    st = {"branch": cur, "main_branch": mb, "dirty": dirty, "on_main": on_main, "merged": merged,
          "main_behind": count(repo, f"{mb}..{main}") if local_main else count(repo, main),
          "head_behind": count(repo, f"HEAD..{main}"),
          "will_switch": (not on_main) and merged and not dirty}
    behind = sum(1 for b, up in tracking_branches(repo) if b not in (cur, mb) and count(repo, f"{b}..{up}"))
    st["other_behind"] = behind
    return st


def describe(st):
    """inspect() 的結果寫成給人看的一兩句話。"""
    mb, cur = st["main_branch"], st["branch"]
    where = "detached HEAD" if cur == "HEAD" else f"{cur} 分支"
    if st["on_main"]:
        s = f"在 {mb}" + (f"，Bitbucket 有 {st['head_behind']} 個新 commit → 會更新" if st["head_behind"] else "，已是最新")
        if st["dirty"]:
            s += "（有未 commit 的修改；不衝突就照常更新）"
    elif st["will_switch"]:
        s = f"停在 {where}（已合併進 {mb}）→ 會自動切回 {mb} 並更新"
        if st["head_behind"]:
            s += f"（{mb} 比目前多 {st['head_behind']} 個 commit）"
    else:
        why = "有未 commit 的修改" if st["dirty"] else f"還有沒合併進 {mb} 的 commit"
        s = f"停在 {where}（{why}）→ 不動你的資料夾；{mb} 會快轉到最新，比對用獨立資料夾"
    if st["other_behind"]:
        s += f"；另有 {st['other_behind']} 個分支會快轉到最新"
    return s


def update_workspace(repo, main):
    """把你的資料夾更新到 Bitbucket 最新版。回傳 (notes, warnings)。不會合併、不會蓋掉未 commit 的修改。"""
    notes, warns = [], []
    mb = main.split("/", 1)[1]
    st = inspect(repo, main)
    cur = st["branch"]
    where = "detached HEAD" if cur == "HEAD" else f"{cur} 分支"
    if st["will_switch"]:
        args = ["checkout", "--quiet", mb] if rev(repo, f"refs/heads/{mb}") else ["checkout", "--quiet", "-b", mb, "--track", main]
        code, _, err = git(repo, *args)
        if code == 0:
            notes.append(f"↩️ 資料夾原本停在 {where}（已合併進 {mb}），已切回 {mb}")
            cur = mb
        else:
            warns.append(f"資料夾停在 {where}，想切回 {mb} 但失敗：{last_line(err)}")
    elif not st["on_main"]:
        why = "有未 commit 的修改" if st["dirty"] else f"還有沒合併進 {mb} 的 commit"
        warns.append(f"資料夾停在 {where}（{why}），沒有幫你切換；比對改用 Bitbucket 最新的 {mb}")
    # 所有追蹤 Bitbucket 的分支快轉到最新
    moved = 0
    for b, up in tracking_branches(repo):
        behind, ahead = count(repo, f"{b}..{up}"), count(repo, f"{up}..{b}")
        if not behind:
            continue
        if ahead:
            warns.append(f"{b} 分支本機有 {ahead} 個沒推上去的 commit、Bitbucket 也有 {behind} 個新的，需要手動合併")
            continue
        if b == cur:
            code, _, err = git(repo, "merge", "--ff-only", "--quiet", up, timeout=600)
        else:
            code, _, err = git(repo, "fetch", "--quiet", ".", f"refs/remotes/{up}:refs/heads/{b}")
        if code != 0:
            warns.append(f"{b} 分支無法更新：{last_line(err)}")
        elif b == cur:
            notes.append(f"⬇️ {b} 更新了 {behind} 個 commit")
        else:
            moved += 1
    # 主分支沒有設定追蹤時也要更新
    if rev(repo, f"refs/heads/{mb}") and is_ancestor(repo, mb, main) and rev(repo, mb) != rev(repo, main):
        if cur == mb:
            code, _, err = git(repo, "merge", "--ff-only", "--quiet", main, timeout=600)
        else:
            code, _, err = git(repo, "fetch", "--quiet", ".", f"refs/remotes/{main}:refs/heads/{mb}")
        if code != 0:
            warns.append(f"{mb} 無法更新：{last_line(err)}")
    if moved:
        notes.append(f"⬇️ 另外 {moved} 個分支快轉到最新")
    return notes, warns


def compare_dir(repo, main, sid):
    """Claude Code 比對用的資料夾：一定是 Bitbucket 最新的主分支。
    你的資料夾就在最新的主分支、沒有未 commit 的修改 → 直接用；否則用 ~/.david-sync/worktrees/ 的獨立資料夾。"""
    mb = main.split("/", 1)[1]
    if current_branch(repo) == mb and rev(repo, "HEAD") == rev(repo, main) and not is_dirty(repo):
        return repo, False
    WORKTREE_DIR.mkdir(parents=True, exist_ok=True)
    wt = WORKTREE_DIR / sid
    git(repo, "worktree", "prune")
    if (wt / ".git").exists():
        code, _, _ = git(wt, "checkout", "--quiet", "--detach", "--force", main)
        if code == 0 and rev(wt, "HEAD") == rev(repo, main):
            return wt, True
    if wt.exists():
        shutil.rmtree(wt)        # 我們自己的比對資料夾（壞掉或屬於別的 repo），重建
        git(repo, "worktree", "prune")
    code, _, err = git(repo, "worktree", "add", "--quiet", "--detach", str(wt), main, timeout=600)
    if code != 0:
        raise RuntimeError(f"建立比對資料夾失敗：{last_line(err)}")
    return wt, True


def since_version(repo, main, last, days=0):
    """這次要看的 commit 起點：上次比對的版本；找不到就用分岔點；第一次則看最近幾天。回傳 (起點, 說明)。
    days > 0（--days）：不管上次版本，直接從 days 天前開始看（補列之前漏掉的新功能；已經列過的伺服器會略過）。"""
    if days > 0:
        _, old, _ = git(repo, "rev-list", "-1", f"--before={days} days ago", main)
        if not old:
            _, roots, _ = git(repo, "rev-list", "--max-parents=0", main)
            old = last_line(roots)
        return short(repo, old), f"補比對：從 {days} 天前開始看（已經列過的新功能不會重複列）"
    if last and rev(repo, last):
        if is_ancestor(repo, last, main):
            return short(repo, last), ""
        code, mb, _ = git(repo, "merge-base", last, main)
        if code == 0 and mb:
            return short(repo, mb), f"上次比對的版本 {last} 不在主分支上，改從分岔點 {short(repo, mb)} 開始"
    _, old, _ = git(repo, "rev-list", "-1", f"--before={FIRST_RUN_DAYS} days ago", main)
    if not old:
        _, roots, _ = git(repo, "rev-list", "--max-parents=0", main)
        old = last_line(roots)
    note = (f"找不到上次比對的版本 {last}" if last else "第一次比對") + f"，看最近 {FIRST_RUN_DAYS} 天的 commit"
    return short(repo, old), note


# ---------------------------------------------------------------- 更新到 Bitbucket 的時間
def landed_at(repo, commit, main):
    """commit 進入 Bitbucket 主分支的時間：直接推上去的＝commit 時間；經由合併的＝合併 commit 的時間。
    回傳 epoch 秒，還沒進主分支（或找不到）回傳 0。"""
    full = rev(repo, commit)
    if not full or not is_ancestor(repo, full, main):
        return 0
    _, out, _ = git(repo, "rev-list", "--ancestry-path", "--first-parent", f"{full}..{main}")
    chain = out.split()
    land = full
    if chain:
        oldest = chain[-1]
        land = full if rev(repo, f"{oldest}^1") == full else oldest
    _, ts, _ = git(repo, "log", "-1", "--format=%ct", land)
    return int(ts) if ts.isdigit() else 0


def fmt_time(epoch):
    return dt.datetime.fromtimestamp(epoch, TW).strftime("%Y-%m-%d %H:%M")


def fill_pushed(md, when):
    """每一項（### 標題）依「- commit：」補上「- 更新到 Bitbucket：」。when(commits) 回傳時間字串，算不出來回傳空字串
    （這時保留 Claude 原本寫的）。"""
    out, block = [], []
    key_re = re.compile(rf"^\s*[-*]\s*\**{re.escape(PUSH_KEY)}\**\s*[:：]")

    def flush():
        if block and block[0].startswith("### "):
            commits = []
            for line in block:
                m = re.match(r"^\s*[-*]\s*\**commit\**\s*[:：]\s*(.*)$", line, re.I)
                if m:
                    commits += re.findall(r"\b[0-9a-f]{7,40}\b", m.group(1))
            t = when(commits) if commits else ""
            if t:
                body = [x for x in block if not key_re.match(x)]
                i = len(body)
                while i > 1 and not body[i - 1].strip():
                    i -= 1
                body.insert(i, f"- {PUSH_KEY}：{t}")
                out.extend(body)
            else:
                out.extend(block)
        else:
            out.extend(block)
        block.clear()

    for line in md.splitlines():
        if line.startswith("#"):
            flush()
        block.append(line)
    flush()
    return "\n".join(out).rstrip() + "\n"


def resolved_titles(md):
    """報告「## 已解決的問題」裡每題的 {編號: 標題}。"""
    out, section = {}, False
    for line in md.splitlines():
        if line.startswith("## "):
            section = line[3:].strip().startswith("已解決")
        elif section:
            m = re.match(r"^###\s+#?(\d+)\b\s*(.*)$", line)
            if m:
                out[int(m.group(1))] = m.group(2).strip()
    return out


def claude_login_expired(text):
    """Claude Code 因為登入過期／沒登入而失敗。"""
    t = (text or "").lower()
    return any(k in t for k in ("failed to authenticate", "claude auth login", "not logged in", "/login",
                                "oauth token has expired", "invalid api key"))


def next_steps(url, to_announce, features):
    """執行完要做什麼：列出這次進入「待公告」的問題與連結。"""
    lines = []
    if to_announce:
        lines.append(f"📣 這次有 {len(to_announce)} 題進入「待公告」，確認後發公告給群組（點連結直接打開）：")
        for iid, title, name in to_announce:
            lines.append(f"   #{iid} {title}（{name}）".replace(" （", "（"))
            lines.append(f"      {url}/admin/issues/{iid}")
        lines.append(f"   全部待公告：{url}/admin/issues?stage=fixed")
    else:
        lines.append("📣 這次沒有新解決的問題，不用發公告。")
    if features:
        lines.append(f"✨ 新功能 {features} 項，可以在公告頁一起公告：{url}/admin/announcements")
    lines.append(f"📅 每日更新紀錄：{url}/admin/daily")
    return lines


def extract_report(text):
    i = text.find(HEADER)
    if i < 0:
        return ""
    body = text[i:]
    return re.sub(r"\n```\s*$", "", body.strip()) + "\n"


# ---------------------------------------------------------------- 主程式
def map_repos(repos, by_repo):
    """資料夾 → 系統。同一個系統有好幾個資料夾時，用第一個，其他的提醒。"""
    mapped, extra, unknown = {}, [], []
    for r in repos:
        slug, url = repo_slug(r)
        s = by_repo.get(slug)
        if not s:
            unknown.append((r, url))
        elif s["id"] in mapped:
            extra.append((r, s))
        else:
            mapped[s["id"]] = r
    return mapped, extra, unknown


def check(base, repos, systems, by_repo):
    mapped, extra, unknown = map_repos(repos, by_repo)
    template = next((origin_url(r) for r in mapped.values()), "")
    ok_n = 0
    for s in systems:
        if not s.get("repo"):
            continue
        r = mapped.get(s["id"])
        if not r:
            dest = base / s["repo"].split("/")[0] / s["repo"].split("/")[-1]
            print(f"📥 {s['name']}（{s['id']}）\n    本機沒有這套系統 → 執行時會自動下載到 {dest}"
                  f"\n    網址：{clone_url(template, s['repo'].lower())}\n")
            continue
        _, url = repo_slug(r)
        ok, err = fetch(r)
        main = main_ref(r) if ok else ""
        if not ok or not main:
            print(f"❌ {s['name']}（{s['id']}）　{r}\n    遠端：{url}\n    "
                  + (f"git fetch 失敗：{err}" if not ok else "找不到 Bitbucket 的主分支（origin/master）") + "\n")
            continue
        st = inspect(r, main)
        mark = "✅" if st["on_main"] or st["will_switch"] else "⚠️"
        ok_n += 1
        print(f"{mark} {s['name']}（{s['id']}）　{r}\n    遠端：{url}\n    Bitbucket 主分支：{main}（{short(r, main)}）"
              f"\n    本機：{describe(st)}\n")
    for r, s in extra:
        print(f"ℹ️  {r}：和 {mapped[s['id']]} 是同一套系統（{s['name']}），只會用前者比對\n")
    for r, url in unknown:
        print(f"⏭  {r}\n    遠端：{url or '（沒有 origin）'}\n    不在 David 的系統清單（會跳過）\n")
    total = sum(1 for s in systems if s.get("repo"))
    print(f"結果：{total} 套系統中，{ok_n} 套可以更新比對、{total - len(mapped)} 套會自動下載。")


def clone_missing(base, systems, mapped):
    template = next((origin_url(r) for r in mapped.values()), "")
    for s in systems:
        if not s.get("repo") or s["id"] in mapped:
            continue
        owner, name = s["repo"].split("/")[0], s["repo"].split("/")[-1]
        dest = base / owner / name
        url = clone_url(template, s["repo"].lower())
        if dest.exists():
            print(f"⚠️ {s['name']}：{dest} 已存在但不是這個 repo，沒有下載\n")
            continue
        print(f"📥 {s['name']}：本機沒有，下載到 {dest}…")
        dest.parent.mkdir(parents=True, exist_ok=True)
        code, _, err = run(["git", "clone", "--quiet", url, str(dest)], timeout=1800)
        if code != 0:
            print(f"   ❌ 下載失敗：{last_line(err)}\n")
            continue
        mapped[s["id"]] = dest
        print("   ✅ 完成\n")


def main():
    ap = argparse.ArgumentParser(description="David 每日更新：更新到 Bitbucket 最新版＋比對問題＋上傳")
    ap.add_argument("--check", action="store_true", help="只檢查每個資料夾的狀態與執行時會做什麼，不做任何修改")
    ap.add_argument("--dir", default=os.environ.get("DAVID_WORKSPACE", str(DEFAULT_DIR)), help="系統資料夾的上層")
    ap.add_argument("--url", default=os.environ.get("DAVID_URL", DEFAULT_URL))
    ap.add_argument("--project", default="hokiyachatbot", help="Firebase / GCP 專案（取上傳密碼用）")
    ap.add_argument("--only", default="", help="只跑這個系統代號，例如 daycare")
    ap.add_argument("--no-clone", action="store_true", help="本機沒有的系統不要自動下載")
    ap.add_argument("--days", type=int, default=0,
                    help="補比對：這次不管上次比對到哪，直接看最近 N 天的 commit（補列之前漏掉的新功能，已列過的不重複）")
    args = ap.parse_args()

    base = Path(os.path.expanduser(args.dir))
    repos = find_repos(base)
    david = David(args.url, get_token(args.project))
    systems = david.status()
    if args.only:
        systems = [s for s in systems if s["id"] == args.only]
        if not systems:
            sys.exit(f"❌ David 沒有系統代號「{args.only}」")
    by_repo = {(s.get("repo") or "").lower(): s for s in systems if s.get("repo")}
    today = dt.date.today().isoformat()
    print(f"📂 {base}：找到 {len(repos)} 個 git 資料夾；David 有 {len(systems)} 套系統\n")
    if not repos and not by_repo:
        explain_empty(base)
        return

    if args.check:
        check(base, repos, systems, by_repo)
        return

    try:
        run(["claude", "--version"], timeout=60)
    except FileNotFoundError:
        sys.exit("❌ 找不到 claude 指令（Claude Code）。請先安裝並登入。")
    REPORT_DIR.mkdir(exist_ok=True)
    mapped, extra, unknown = map_repos(repos, by_repo)
    if args.only:
        unknown = []          # 只跑一套時，其他資料夾不用列「跳過」
    for r, url in unknown:
        print(f"⏭  {r.name}：不在 David 的系統清單，跳過")
    for r, s in extra:
        print(f"ℹ️  {r}：和 {mapped[s['id']]} 是同一套系統，只用前者")
    if unknown or extra:
        print()
    if not args.no_clone:
        clone_missing(base, systems, mapped)

    totals = {"resolved": 0, "features": 0}
    login_expired = False
    to_announce = []      # (編號, 標題, 系統名稱)
    summary = []          # (圖示, 系統名稱, 說明)
    for s in systems:
        r = mapped.get(s["id"])
        if not r:
            if s.get("repo"):
                summary.append(("❌", s["name"], "本機沒有這套系統的資料夾"))
            continue
        sid = s["id"]
        print(f"🔄 {s['name']}（{r}）")
        ok, err = fetch(r)
        main = main_ref(r) if ok else ""
        if not ok or not main:
            why = f"無法連到 Bitbucket：{err}" if not ok else "找不到 Bitbucket 的主分支"
            print(f"   ❌ {why}，這套系統今天跳過\n")
            summary.append(("❌", s["name"], why))
            continue
        notes, warns = update_workspace(r, main)
        for n in notes:
            print(f"   {n}")
        for w in warns:
            print(f"   ⚠️ {w}")
        head = short(r, main)
        since, since_note = since_version(r, main, s.get("last_version") or "", args.days)
        if since_note:
            print(f"   ℹ️ {since_note}")
        new_commits = bool(since) and since != head
        print(f"   Bitbucket {main}：{since or '（第一次）'} → {head}"
              + (f"（{count(r, f'{since}..{main}')} 個新 commit）" if new_commits else "（沒有新的 commit）"))
        if not new_commits and s.get("unchecked", 0) == 0 and s.get("last_version") and not args.days:
            md = f"{HEADER}\n- 系統：{sid}\n- 日期：{today}\n- commit 範圍：無更新\n- 檢查版本：{head}\n"
        else:
            try:
                cwd, separate = compare_dir(r, main, sid)
            except RuntimeError as e:
                print(f"   ❌ {e}，這套系統今天跳過\n")
                summary.append(("❌", s["name"], str(e)))
                continue
            if separate:
                print(f"   📁 用獨立比對資料夾（Bitbucket 最新 {main}）：{cwd}")
            print(f"   🤖 Claude Code 比對 {s['open']} 個未解決問題" + ("、整理新的修改" if new_commits else "") + "…（可能要幾分鐘）")
            prompt = david.prompt(sid, since if new_commits else "", head)
            try:
                code, out, err = run(["claude", "-p", "--output-format", "text", "--allowedTools", *CLAUDE_TOOLS],
                                     cwd=str(cwd), timeout=3600, stdin=prompt)
            except subprocess.TimeoutExpired:
                print("   ❌ Claude Code 超過 1 小時沒有完成，這套系統今天跳過\n")
                summary.append(("❌", s["name"], "Claude Code 超過 1 小時沒有完成"))
                continue
            md = extract_report(out)
            if code != 0 or not md:
                if claude_login_expired(err + "\n" + out):
                    print("   ❌ Claude Code 的登入過期了，沒辦法比對。\n")
                    summary.append(("❌", s["name"], "Claude Code 登入過期，沒有比對"))
                    login_expired = True
                    break             # 後面的系統也會一樣失敗，不用再試
                print(f"   ❌ Claude Code 沒有產生報告：{(err or out)[-300:]}\n")
                summary.append(("❌", s["name"], "Claude Code 沒有產生報告"))
                continue

            def when(commits, _r=r, _main=main):
                ts = [landed_at(_r, c, _main) for c in commits]
                return fmt_time(max(ts)) if any(ts) else ""
            md = fill_pushed(md, when)
            if args.days:  # 讓 David 知道這是補比對：版本沒變也要列新功能（已經列過的仍會略過）
                md = md.replace(HEADER + "\n", f"{HEADER}\n- 補比對：最近 {args.days} 天\n", 1)
        path = REPORT_DIR / f"{today}-{dt.datetime.now().strftime('%H%M')}-{sid}.md"
        path.write_text(md, encoding="utf-8")
        res = david.upload(md)
        if res.get("ok"):
            totals["resolved"] += len(res.get("resolved") or [])
            totals["features"] += res.get("features") or 0
            titles = resolved_titles(md)
            to_announce += [(i, titles.get(i, ""), s["name"]) for i in res.get("resolved") or []]
            print(f"   ✅ {res['summary']}")
            for w in res.get("warnings") or []:
                print(f"   ⚠️ {w}")
            summary.append(("⚠️" if warns else "✅", s["name"], res["summary"] + ("；" + "；".join(warns) if warns else "")))
        else:
            errs = "；".join(res.get("errors") or [])
            print(f"   ❌ David 沒有接受報告：{errs}（報告存在 {path}）")
            summary.append(("❌", s["name"], f"David 沒有接受報告：{errs}"))
        print()
    print("—— 總結 ——")
    for mark, name, text in summary:
        print(f"{mark} {name}：{text}")
    failed = sum(1 for mark, _, _ in summary if mark == "❌")
    if login_expired:
        print("\n⚠️ Claude Code 的登入過期了。請先執行下面這行，在瀏覽器登入後再跑一次這個工具：\n"
              "     claude auth login\n")
    elif failed:
        print(f"\n⚠️ 有 {failed} 套系統沒有比對成功（上面標 ❌ 的），那幾套今天沒有上傳任何結果。")
    print(f"\n完成：解決 {totals['resolved']} 題、新功能 {totals['features']} 項。"
          + ("成功的結果已自動上傳到 David。" if failed or login_expired else "結果已自動上傳到 David，不用再手動上傳。") + "\n")
    for line in next_steps(args.url, to_announce, totals["features"]):
        print(line)


if __name__ == "__main__":
    main()
