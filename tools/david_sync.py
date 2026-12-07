#!/usr/bin/env python3
"""每日更新：在你的 Mac 上執行，把 ~/workspace office/ 裡的系統更新到最新，比對 David 的未解決問題，結果上傳給 David。

用法（在終端機）：
    python3 ~/feedback-bot/tools/david_sync.py --check     # 只檢查：每個資料夾對應哪個系統、能不能 git pull（不會改任何東西）
    python3 ~/feedback-bot/tools/david_sync.py             # 更新＋比對＋上傳
    python3 ~/feedback-bot/tools/david_sync.py --only daycare   # 只跑某個系統

每個系統做的事：
    1. git pull --ff-only（有未 commit 的修改、或需要合併時會跳過，不會動到你的程式）
    2. 有新的 commit、或有還沒用最新版比對過的問題 → 用 Claude Code（唯讀）比對所有未解決問題、整理新功能
       沒有任何變化 → 不呼叫 Claude Code，只記一筆「今日無更新」
    3. 把「# 每日更新報告」上傳給 David；報告也存一份在 ~/david-sync-reports/

需要：git、Claude Code（claude 指令）、已登入的 gcloud（用來取得上傳密碼 task-token）。
只用 Python 內建模組，macOS 內建的 python3 就能跑。
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_URL = "https://hokiyachatbot.web.app"
DEFAULT_DIR = Path.home() / "workspace office"
REPORT_DIR = Path.home() / "david-sync-reports"
CLAUDE_TOOLS = ["Read", "Grep", "Glob", "Bash(git log:*)", "Bash(git show:*)", "Bash(git diff:*)", "Bash(git blame:*)"]
HEADER = "# 每日更新報告"


def run(cmd, cwd=None, timeout=300, stdin=None):
    p = subprocess.run(cmd, cwd=cwd, input=stdin, capture_output=True, text=True, timeout=timeout)
    return p.returncode, (p.stdout or "").strip(), (p.stderr or "").strip()


def git(repo, *args, timeout=300):
    return run(["git", "-C", str(repo), *args], timeout=timeout)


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
    try:
        code, out, err = run(["gcloud", "secrets", "versions", "access", "latest", "--secret=task-token",
                              f"--project={project}"], timeout=60)
    except FileNotFoundError:
        sys.exit("❌ 找不到 gcloud 指令。請先安裝並登入 gcloud（部署 David 時用的那個）。")
    if code != 0 or not out:
        sys.exit(f"❌ 取不到上傳密碼（task-token）：{err[:200]}\n   請先執行：gcloud auth login")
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
    print("\n可能原因：① 系統資料夾在更深的地方 → 用 --dir 指定，例如 --dir ~/\"workspace office\"/福氣科技"
          "\n          ② 搬家時沒有帶到隱藏的 .git 資料夾（例如用 Finder 複製）→ 這些資料夾要重新 git clone"
          "\n          ③ macOS 沒給終端機讀取權限 → 系統設定 → 隱私權與安全性 → 完整磁碟取用權限 → 打開「終端機」")


def repo_slug(repo):
    # 讀設定裡原本的網址（get-url 會套用 insteadOf 改寫，可能看不出是哪個 Bitbucket repo）
    code, url, _ = git(repo, "config", "--get", "remote.origin.url", timeout=30)
    if code != 0:
        return "", ""
    m = re.search(r"(?:bitbucket\.org|github\.com)[:/]+([^/]+/[^/]+?)(?:\.git)?/?$", url)
    return (m.group(1).lower() if m else ""), re.sub(r"//[^@/]+@", "//", url)   # 不顯示網址裡的帳號密碼


def pull_check(repo):
    """不改任何東西，只判斷能不能 git pull。回傳 (可以, 說明)。"""
    code, branch, _ = git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    if code != 0 or branch == "HEAD":
        return False, "不在任何分支上（detached HEAD）"
    code, up, _ = git(repo, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
    if code != 0:
        return False, f"分支 {branch} 沒有設定遠端追蹤"
    code, _, err = git(repo, "fetch", "--quiet", timeout=300)
    if code != 0:
        return False, f"git fetch 失敗：{err.splitlines()[-1] if err else ''}"
    _, dirty, _ = git(repo, "status", "--porcelain", "--untracked-files=no")
    _, counts, _ = git(repo, "rev-list", "--left-right", "--count", f"HEAD...{up}")
    ahead, behind = (int(x) for x in (counts.split() + ["0", "0"])[:2])
    if ahead and behind:
        return False, f"本機有 {ahead} 個沒推上去的 commit，遠端也有 {behind} 個新的，需要手動合併"
    note = f"{branch}，遠端有 {behind} 個新 commit" if behind else f"{branch}，已是最新"
    if dirty:
        return True, note + "（有未 commit 的修改；只要不衝突仍可 pull）"
    return True, note


def short(repo, rev):
    code, out, _ = git(repo, "rev-parse", "--short=8", rev)
    return out if code == 0 else ""


def extract_report(text):
    i = text.find(HEADER)
    if i < 0:
        return ""
    body = text[i:]
    return re.sub(r"\n```\s*$", "", body.strip()) + "\n"


# ---------------------------------------------------------------- 主程式
def main():
    ap = argparse.ArgumentParser(description="David 每日更新：git pull＋比對問題＋上傳")
    ap.add_argument("--check", action="store_true", help="只檢查每個資料夾能不能 git pull，不做任何修改")
    ap.add_argument("--dir", default=os.environ.get("DAVID_WORKSPACE", str(DEFAULT_DIR)), help="系統資料夾的上層")
    ap.add_argument("--url", default=os.environ.get("DAVID_URL", DEFAULT_URL))
    ap.add_argument("--project", default="hokiyachatbot", help="Firebase / GCP 專案（取上傳密碼用）")
    ap.add_argument("--only", default="", help="只跑這個系統代號，例如 daycare")
    args = ap.parse_args()

    base = Path(os.path.expanduser(args.dir))
    repos = find_repos(base)
    david = David(args.url, get_token(args.project))
    systems = david.status()
    by_repo = {(s.get("repo") or "").lower(): s for s in systems if s.get("repo")}
    today = dt.date.today().isoformat()
    print(f"📂 {base}：找到 {len(repos)} 個 git 資料夾；David 有 {len(systems)} 套系統\n")
    if not repos:
        explain_empty(base)
        return

    if args.check:
        ok_n = 0
        for r in repos:
            slug, url = repo_slug(r)
            s = by_repo.get(slug)
            can, why = pull_check(r)
            ok_n += 1 if (can and s) else 0
            mark = "✅" if can and s else ("⚠️" if can else "❌")
            print(f"{mark} {r.name}\n    遠端：{url or '（沒有 origin）'}\n    系統：{s['name'] + '（' + s['id'] + '）' if s else '不在 David 的系統清單（會跳過）'}"
                  f"\n    git pull：{'可以' if can else '不行'}－{why}\n")
        mapped = {by_repo[repo_slug(r)[0]]["id"] for r in repos if repo_slug(r)[0] in by_repo}
        missing = [s["name"] for s in systems if s.get("repo") and s["id"] not in mapped]
        print(f"結果：{ok_n}/{len(repos)} 個資料夾可以更新並對應到系統。")
        if missing:
            print("David 有、但資料夾裡找不到的系統：" + "、".join(missing))
        return

    try:
        run(["claude", "--version"], timeout=60)
    except FileNotFoundError:
        sys.exit("❌ 找不到 claude 指令（Claude Code）。請先安裝並登入。")
    REPORT_DIR.mkdir(exist_ok=True)
    done, totals = set(), {"resolved": 0, "features": 0}
    for r in repos:
        slug, _ = repo_slug(r)
        s = by_repo.get(slug)
        if not s:
            print(f"⏭  {r.name}：不在 David 的系統清單，跳過")
            continue
        sid = s["id"]
        if (args.only and sid != args.only) or sid in done:
            continue
        done.add(sid)
        print(f"🔄 {s['name']}（{r.name}）")
        before = short(r, "HEAD")
        code, _, err = git(r, "pull", "--ff-only", "--quiet", timeout=600)
        if code != 0:
            print(f"   ❌ git pull 失敗，這套系統今天跳過：{(err.splitlines() or [''])[-1]}\n")
            continue
        head = short(r, "HEAD")
        last = short(r, s["last_version"]) if s.get("last_version") else ""
        since = last if last and git(r, "merge-base", "--is-ancestor", last, "HEAD")[0] == 0 else before
        new_commits = bool(since) and since != head
        print(f"   git：{since or '（第一次）'} → {head}" + ("" if new_commits else "（沒有新的 commit）"))
        if not new_commits and s.get("unchecked", 0) == 0 and last:
            md = f"{HEADER}\n- 系統：{sid}\n- 日期：{today}\n- commit 範圍：無更新\n- 檢查版本：{head}\n"
        else:
            print(f"   🤖 Claude Code 比對 {s['open']} 個未解決問題" + ("、整理新功能" if new_commits else "") + "…（可能要幾分鐘）")
            prompt = david.prompt(sid, since if new_commits else "", head)
            try:
                code, out, err = run(["claude", "-p", "--output-format", "text", "--allowedTools", *CLAUDE_TOOLS],
                                     cwd=str(r), timeout=3600, stdin=prompt)
            except subprocess.TimeoutExpired:
                print("   ❌ Claude Code 超過 1 小時沒有完成，這套系統今天跳過\n")
                continue
            md = extract_report(out)
            if code != 0 or not md:
                print(f"   ❌ Claude Code 沒有產生報告：{(err or out)[-300:]}\n")
                continue
        path = REPORT_DIR / f"{today}-{dt.datetime.now().strftime('%H%M')}-{sid}.md"
        path.write_text(md, encoding="utf-8")
        res = david.upload(md)
        if res.get("ok"):
            totals["resolved"] += len(res.get("resolved") or [])
            totals["features"] += res.get("features") or 0
            print(f"   ✅ {res['summary']}")
            for w in res.get("warnings") or []:
                print(f"   ⚠️ {w}")
        else:
            print(f"   ❌ David 沒有接受報告：{'；'.join(res.get('errors') or [])}（報告存在 {path}）")
        print()
    print(f"完成：解決 {totals['resolved']} 題、新功能 {totals['features']} 項。")
    print(f"到後台查看：{args.url}/admin/daily　要公告的問題：{args.url}/admin/issues?stage=fixed")


if __name__ == "__main__":
    main()
