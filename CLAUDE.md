# CLAUDE.md

給 AI 程式助手（Claude Code 等）讀的專案說明。第一次修改這個專案前請先讀完。
UI 文字、註解、commit 訊息、給使用者的說明一律用**繁體中文**。

## 這個程式是什麼

**系統回饋收集機器人「福氣工程師 David」**：一個 LINE 官方帳號，被加進各客戶單位（長照中心、兒童之家…）的 LINE 群組，
**默默收集**使用者對我們各套系統的意見，每天整理成「問題」，讓管理者（Eva）和開發夥伴處理，處理完再通知客戶。

- 它**不會**在客戶群組裡說話，唯一例外是管理者核准後推播的「修正公告」。
- 它**不修改**任何系統的程式碼。另一支客服機器人「滿福寶」與它無關，不要動。

### 每天的工作流程（預設：手動模式）

1. **收集**：群組訊息（文字、截圖、檔名）即時存入資料庫。
2. **整理**（每晚 23:30，或管理者私訊 `/today`）：Claude 從訊息挑出回饋 → 判斷屬於**哪個系統**、什麼類型 →
   同一系統內合併成「問題」（多個單位提到的是「共同問題」）→ 私訊管理者依單位分組的摘要。
3. **人工處理**：管理者在後台編輯、合併、拆分問題，留協作備註；程式修改由人（或在 Claude 對話中）完成。
4. **回報**：處理完後上傳「修改回報」md、開發團隊的「系統更新報告」md，或用 `/resolve`，問題標記完成並記入該系統的修改紀錄。
5. **公告**（每早 09:00，或 `/announce`）：為提出問題的群組產生「已修正」公告草稿，管理者 `/approve` 才推播；`/skip` 略過後不再提醒。

## 技術架構

```
LINE 群組 ──► Firebase Hosting（hokiyachatbot.web.app）──► Cloud Run「feedbackbot」（FastAPI，本專案）
                                                              │        │          │
                                                      Firestore（資料） Storage（截圖） Claude API
Cloud Scheduler：23:30 POST /tasks/digest、09:00 POST /tasks/announce（帶 X-Task-Token）
```

- Python 3.12、FastAPI、Jinja2 後台、Anthropic Python SDK（`anthropic` 2.x）。
- 正式環境：Firebase 專案 `hokiyachatbot`，Cloud Run 區域 `asia-east1`，部署見 `DEPLOY-FIREBASE.md`。
- 資料只存在 Firestore（已移除 SQLite）；本機開發與測試用 Firestore 模擬器。

## 程式結構

| 檔案 | 內容 |
|---|---|
| `feedbackbot/app.py` | `Bot`（核心物件）、LINE webhook `/callback`、事件處理、管理者 LINE 指令分派、`/tasks/{job}`、排程、通知管理者 |
| `feedbackbot/pipeline.py` | 每日流程：`digest`（整理）、`prepare_announcements`、`announce_issue`（單一問題立即產生公告）、`send_announcements`、`resolve_issue`、合併／拆分、修改回報與系統更新報告的檢查與套用、系統修改紀錄 |
| `feedbackbot/llm.py` | 所有 Claude 呼叫（`ClaudeLLM`）：`extract`、`cluster`、`announcement`、`summarize_system`；選用的 `analyze`、`match_commits`、`evaluate` |
| `feedbackbot/admin.py` | 網頁後台 `/admin/*`（登入、各頁面、CSV 下載）與統計計算 |
| `feedbackbot/templates/` | 後台頁面（Jinja2） |
| `feedbackbot/commands.py` | LINE 管理指令（`/issues`、`/resolve`…），`HELP` 是指令說明 |
| `feedbackbot/db.py` | 資料存取層：所有讀寫都經過這裡 |
| `feedbackbot/store.py` | 底層儲存：`FirestoreStore`（`DocStore` 介面） |
| `feedbackbot/files.py` | 截圖儲存：Firebase Storage（`GcsFiles`）或本機 |
| `feedbackbot/systems.py` | 多系統設定（讀 `systems.json`）、各系統程式庫位置與權杖 |
| `feedbackbot/repo.py` | 唯讀讀取系統程式碼（只在 `CODE_ANALYSIS=true` 時用） |
| `feedbackbot/fixreport.py` | 「# 修改回報」「# 系統更新報告」「# 問題檢查報告」「# 每日更新報告」的格式、範本與解析 |
| `feedbackbot/config.py` | 所有設定（環境變數） |
| `feedbackbot/line_api.py` | LINE Messaging API（簽章驗證、回覆、推播、群組名稱、下載截圖） |
| `feedbackbot/cli.py` | 命令列：`python -m feedbackbot serve|digest|announce|check|…` |
| `tools/david_sync.py` | 在 Eva 的 Mac 上手動執行（不部署）：把 `~/workspace/` 各系統更新到 Bitbucket 最新 master → Claude Code 唯讀比對 → 補「更新到 Bitbucket」時間 → 上傳「# 每日更新報告」。只用 Python 內建模組（macOS 內建 python3 3.9 要能跑） |
| `systems.json` | 系統清單：代號、名稱、說明、關鍵字、Bitbucket repo（不含密碼）、選填 `products`（子系統，公告分段用） |
| `tests/test_flow.py` | 端對端測試（假的 LINE 與假的 Claude） |

## 資料（Firestore 集合加前綴 `fbot_`）

| 集合 | 重點欄位 |
|---|---|
| `groups` | id＝LINE groupId；`name`（LINE 群組名）、`company`（中心名稱，未設定時＝群組名）、`center_set`、`systems`（使用的系統）、`excluded`（不收集）、`summary_only`（只歸納不發公告）、`active`、`msg_count`、`last_msg_at` |
| `messages` | 流水號 id；`group_id`、`display_name`、`kind`（text／image／file）、`text`、`image_ref`、`created_at`、`processed` |
| `feedback` | 從訊息萃取的回饋；`group_id`、`issue_id`、`system_id`、`kind`、`title`、`detail`、`reporter`、`asked_at`（實際提問時間，報表用）、`digest_date` |
| `issues` | 問題；`manual`（手動新增）、`product`（子系統）、`announced_at`（整批標記已公告）、`fixed_by`／`fixed_on`／`pushed_at`（更新到 Bitbucket 的時間）、`system_id`、`status`（open 待處理／collected 已歸納／analyzed／in_progress 處理中／resolved／wontfix／merged）、`status_changed_at`、`resolution_note`（怎麼改的）、`resolution_location`（在哪裡）、`resolved_at`、`notes`（協作備註 JSON）、`code_check`（最新程式檢查結果 JSON）、`merged_into` |
| `announcements` | 公告草稿；`status`：draft／sent／skipped（管理者略過＝不再提醒）／replaced（重複草稿自動作廢）／failed／
marked（公告頁「只標記已公告」的紀錄：`pipeline.record_marked`，勾了群組就每群組一筆，沒勾 `group_id` 空白；附 `features`、`author`；和 sent 一樣算該群組已公告）。已有待發草稿的問題不會再產生新草稿（`pending_issue_ids`）；`pipeline.dedupe_drafts` 每個群組只留涵蓋最多問題的草稿（開問題頁、公告頁、略過、發送前都會執行） |
| `changes` | 系統修改紀錄（修改回報、更新報告、手動完成、每日更新 `kind: daily`） |
| `daily_updates` | 每日更新：id＝`{日期}_{系統}`；`range`（commit 範圍）、`version`、`resolved`／`partial`／`features`／`others`（清單）、`no_update`、`runs`。同一天跑多次會合併 |
| `accounts` | 各單位登入各系統的帳號密碼：id＝groupId；`group_id`、`items`（JSON：`system_id`、`account`、`password`、`note`）、`updated_at`。刻意不放在 `groups`，不進統計、報表、Claude 提示；只在單位列表（直接顯示帳號、密碼、備註，網址可點；✏️ 編輯開對話框，表單在 `_accounts.html`）與群組頁出現，存檔都是 `/admin/groups/{id}/accounts`（帶 `next` 回原頁） |
| `events` | 行事曆：流水號 id；`kind`（visit 拜訪／scheduled 已排事情）、`date`、`start`／`end`（HH:MM，選填）、`title`、`note`、`author`（填寫人） |
| `kv` | 雜項：`last_update_commit:{系統}`、`last_daily_commit:{系統}`（每日更新比對到的版本）、`system_summary:{系統}` 等 |

時間一律存成含時區（Asia/Taipei）的 ISO 字串，可以直接用字串比較。JSON 類欄位（`message_ids`、`issue_ids`、`notes`、`analysis`）存成字串。

## 哪些地方會用到 Claude（花錢）

預設只有：**整理回饋**（`extract`，有新訊息的群組才跑）、**合併成問題**（`cluster`）、**寫公告**（`announcement`）、**系統現況摘要**（管理者按按鈕才跑）。
模型預設 `claude-opus-5-5`（`CLAUDE_MODEL`）。下列預設關閉：`CODE_ANALYSIS`（讀程式碼分析、自動配對 commit）、`AUTO_ANALYZE`、`EVALUATION_REPORT`。
新增 Claude 呼叫前先想清楚成本，能不呼叫就不呼叫。

## 重要設定（環境變數，完整列表見 `.env.example`）

`FIREBASE_PROJECT_ID`、`FIREBASE_STORAGE_BUCKET`、`ADMIN_USER_IDS`、`STAFF_USER_IDS`（客服同事，逐字稿標「客服」）、`ADMIN_WEB_PASSWORD`、`PUBLIC_BASE_URL`、
`ENABLE_SCHEDULER`（Cloud Run 上為 false，改由 Cloud Scheduler）、`TASK_TOKEN`、`AUTO_PUSH`（預設 false：公告要核准）、
`CODE_ANALYSIS`、`AUTO_ANALYZE`、`EVALUATION_REPORT`、`REPO_TOKEN_<系統代號>`。正式環境的金鑰都在 Secret Manager。

## 後台頁面

選單順序：行事曆 → 每日更新 → 問題 → 問題單位報表 → 公告 → 統計報表 → 原始訊息 → 單位。各頁說明：

行事曆（`/admin/calendar`、`calendar_month`：月曆從星期一開始，下方列當月行程；手機只顯示清單；新增／修改都在對話框，可刪除；讓團隊掌握可以一起去的拜訪）→ 每日更新（登入後的首頁仍是這頁；每天左右兩欄並排「✅ 解決的問題」「✨ 新功能（＋其他修改）」，每項標系統，下方列各系統 git 範圍；
沒執行／無更新的日子也列出）→ 問題（以日期為主的看板，見下）→ 原始訊息（中心分頁、月份、下載當月 CSV）
→ 問題單位報表（`/admin/unit-report`、`build_unit_report`：每天／每月各單位提出與解決的問題，可下載 CSV；問題頁手動新增的問題也列入——
有指定單位的列在該單位並標「➕ 手動新增」，沒指定的另列「手動新增（未指定單位）」；「不收集」的群組排在最後、標「不收集・不統計」，不算進總數；
收集中的單位就算沒提問也列在「各單位總表」，附當期訊息數與說明：訊息還沒整理／有訊息但沒整理出問題／沒有訊息）
→ 單位（群組設定：中心名稱、使用系統、處理方式；使用系統後面是「系統帳號」，直接在列表看、按 ✏️ 編輯填各系統的帳號密碼與備註）
→ 統計報表（頁內分頁 `_stabs.html`：總覽 `/admin`、系統紀錄 `/admin/systems`＝只放三樣：同步開發團隊的修改、現況摘要、修改紀錄；
處理問題一律在問題頁）。「上傳報告」頁歸在每日更新。

### 問題頁（`admin.issue_board` + `issues.html`）

問題依「最近回報日期」分天顯示，每天標示幾個問題、幾個需要處理。每個問題算出階段：
待處理（open／collected／analyzed）→ 處理中（in_progress）→ 待公告（resolved 但還有相關群組沒發送／略過）→ 已完成；另有「不處理」（wontfix）。
上方階段按鈕附數量，預設「全部」（每個問題標示目前狀態；「需要處理」＝待處理＋處理中＋待公告）、最近 30 天。改完狀態回列表時網址帶 `keep=`（`_keep_next`），剛改的問題就算不符合目前的階段篩選也照樣列出、不會不見。每列的快速按鈕：
📋 複製給 Claude（`pipeline.fix_prompt`，含修改回報範本）、✅ 回報處理結果（怎麼改的／在哪裡）、
「狀態 ▾」選單（`/admin/issues/{id}/status`，任何階段都能改、按錯可改回：reopen 待處理／start 處理中／done 已完成不用公告＝`pipeline.finish_quietly`／fixed 改回待公告／wontfix 不處理；勾選多個也可一次改；改的時候跳出對話框可填備註＋署名（署名記在 `fbot_author` cookie），每次改狀態都記一則協作備註「🔄 狀態：A → B」＋備註，`admin.log_status`）、
📣 產生群組公告（`/admin/issues/{id}/announce`，會用 Claude）、草稿直接 📤 發送到群組／略過。
這些表單都帶 `next`（經 `_safe_next` 只允許 `/admin` 開頭）讓動作後回到列表。
上方「➕ 新增問題」（`/admin/issues/new`）：勾選系統（每個系統各建一個問題，`manual=1`）、可選提出的單位（有選才會建一筆 feedback 連到該群組）。
手動新增且沒有單位的問題完成後停在「待公告」，等公告頁整批公告。
問題詳情頁「提出來源」：群組收集來的問題可「改為手動新增」（`pipeline.make_manual`：回饋的 `group_id` 清空、原單位存 `orig_group_id`，
問題記 `manual=1`、`manual_from_group=1`；`db.issue_groups` 會略過空白群組，所以問題單位報表改列在手動新增、也不再為原群組產生公告），可「改回群組提出」（`unmake_manual`）；
手動新增的問題可在這裡改「提出的單位」（`set_manual_unit`，含「未指定單位」；只動沒有原始訊息的回饋）。

### 公告頁（`announcements.html`）

上方「整理公告」：勾選待公告的問題（同問題頁的 fixed 階段）與「新功能」（`pipeline.pending_features`：每日更新記錄、還沒公告的，
`daily_updates.announced_features` 記已公告的標題）→ `/admin/announcements/compose` 用範本組成一則公告（`compose_announcement`，不用 AI）、
依系統／子系統分段、每項寫「問題 → 怎麼解決 📍 在哪裡」；
子系統定義在 `systems.json` 的 `products`（名稱＋關鍵字，例如福氣智慧照顧系統的 HR人事／A個管／日照／居服），
`pipeline.issue_product` 先用問題的 `product`（管理者在公告頁選過會記住；`product_set` 表示選了「不分子系統」），否則依關鍵字猜（群組名稱命中加倍）。
公告頁每項的「歸屬」選單可同時改系統與子系統（值 `系統|子系統`；改系統會連 feedback 的 `system_id` 一起改）、
選群組（預設：提出問題的群組＋使用該系統的群組）→ `/admin/announcements/send-batch` 發送（`send_combined`）；或直接「標記已公告」（`mark_announced`）。
已公告的問題記 `announced_at`：階段算「已完成」、不再產生草稿、相關待發草稿作廢；`reopen_issue` 會清掉。下方是原本的草稿與紀錄。

## 每日更新（主要流程：`tools/david_sync.py` → `/sync/*` → `pipeline.apply_daily_report`）

Eva 手動在 Mac 執行 `python3 ~/feedback-bot/tools/david_sync.py`（`--check` 只列出每套系統狀態與執行時會做什麼，不改資料夾）。工具用 origin 網址（`git config remote.origin.url`，
不要用 `get-url`，會被 insteadOf 改寫）對應 `systems.json` 的 `repo`；David 有、本機沒有的系統自動 `git clone`（網址照現有資料夾的格式，`--no-clone` 關閉）。
**比對一律以 Bitbucket 主分支（`origin/HEAD`，通常 `origin/master`）為準，不看資料夾目前在哪個分支**（踩過的坑：資料夾修完 #47 停在已合併的 fix 分支，
`git pull` 只更新那個分支，連續幾天報「無更新」、漏掉 master 上 20 個 commit）：`git fetch --prune` →
停在已合併進 master 的分支且沒有未 commit 修改 → 自動切回 master；開發中的分支不動、只提醒；所有追蹤遠端的分支只做快轉（不合併）→
資料夾不是「乾淨的最新 master」時，Claude Code 在 `~/.david-sync/worktrees/{系統}`（detached worktree）比對。
比對起點＝上次版本（`pipeline.last_compared`：每日更新自己記的 `kv last_daily_commit:{系統}` 優先，不被「系統更新報告」推進的 `last_update_commit` 影響；不在 master 上就用分岔點；第一次看最近 14 天）。
中間幾天沒比對時，比對那天會把這段期間每一天的修改都列上（提示要求、修改日期照 commit），記在比對當天；之前某天已列過的新功能／其他修改不重複列（`_listed_titles`，忽略空白標點）。要補列以前漏掉的：`david_sync.py --days 30`（這次不管上次版本，看最近 N 天）。報告的檢查版本和上次比對的一樣（沒有新 commit、只重新檢查問題）時，伺服器略過報告裡的新功能／其他修改（踩過的坑：Claude 不照「寫（無）」、自己看最近 30 天，把 12 月初的修改又列在 12/27、12/28）；`--days` 的報告帶「- 補比對：」才照列。有新 commit 或有還沒用最新版比對過的問題（`unchecked`）
才呼叫 `claude -p`（只允許 Read/Grep/Glob/git log/show/diff/blame），否則上傳「無更新」報告。
分類規則（`pipeline._CLASSIFY_RULES`）：每個 commit 都要歸類，對應收集的問題 → 已解決／部分解決；不是收集的問題、使用者感覺得到的 → 新功能（修錯誤寫「修正：…」）；
使用者感覺不到的 → 其他修改。報告每項的「更新到 Bitbucket」（`pushed_at`）由工具依 commit 算（`landed_at`：直接推上 master＝commit 時間、經由合併＝合併 commit 時間，
Asia/Taipei），存在 issue 的 `pushed_at`、`daily_updates` 各項，後台顯示 ⬆️；協作夥伴的 Claude 照 `_PUSHED_HOWTO` 自己算。上傳密碼沿用 `task-token`（工具用 Mac 的 gcloud 取得；gcloud 登入過期時以前會卡住 60 秒再丟 Traceback，
現在 `run()` 的 stdin 接 /dev/null、gcloud 加 `--quiet`，直接提示 `gcloud auth login`；也可用環境變數 `DAVID_TOKEN`）。Claude Code 登入過期（`claude_login_expired`）時停止比對其他系統、提示 `claude auth login`；有系統失敗時總結會寫明沒有上傳。
伺服器端點（帶 `X-Task-Token`）：`GET /sync/status`、`GET /sync/prompt/{系統}?since=&head=`（`pipeline.daily_prompt`）、`POST /sync/report`。
套用：已解決 → 直接 `resolve_issue`（進入待公告）＋備註；部分解決 → 備註；其他未解決問題記下 `code_check.version`；
新功能／其他修改依日期存進 `daily_updates`；`kv last_update_commit:{系統}` 更新成這次的版本（系統紀錄頁的同步點也跟著更新）。
每項可附「修改人」「修改日期」（照 commit 作者與日期）與「更新到 Bitbucket」，存在 issue 的 `fixed_by`／`fixed_on`／`pushed_at` 與 `daily_updates` 各項，`reopen_issue` 會清掉。

**協作夥伴（不用 Mac 工具）**：「每日更新」頁 ⬇️ 下載 `/admin/daily/issues.md?system=`（`pipeline.team_prompt`：全部或單一系統的未解決問題＋給 Claude 的指示，
含上次比對版本）→ 夥伴在自己的系統資料夾交給 Claude（照 `_TEAM_CHECKOUT` 和 Mac 工具一樣一律比對 `origin/master`：已合併的分支切回 master、開發中的分支不動改用暫時 worktree，只讀）→ 產生 `# 每日更新報告`（一個檔可有多個系統，`fixreport.split_daily`）
→ 「上傳報告」頁上傳 → `/admin/daily/apply`（`pipeline.apply_daily_reports`）。

## 回報 Markdown（格式定義在 `fixreport.py`；都可以在「上傳報告」頁手動貼上，當作備用）

- `# 每日更新報告`：上面每日更新工具產生（`## 已解決的問題`／`## 部分解決的問題`／`## 新功能`／`## 其他修改`，各項 `### `）。

- `# 修改回報`：處理完特定問題後回報。每個問題一段 `## #編號 標題`，含「怎麼改的」「在哪裡」；另可有「技術說明」「注意事項」。
- `# 系統更新報告`：開發團隊改了程式後，用 Claude Code 依 git 紀錄整理。`## 變更項目` 下每項 `### N. 標題`，含類型、說明、位置、相關問題、commit、技術說明。
  「系統紀錄」頁會產生給 Claude Code 的完整指令（含上次同步的 commit 與未解決問題）。
- `# 問題檢查報告`：不分群組、不管上次同步到哪：Claude Code `git pull` 最新版後，逐一判斷該系統所有未完成問題
  「已解決／部分解決／未解決／無法判斷」（`pipeline.check_prompt`，`/admin/systems/{id}/check-prompt.txt`；已由每日更新取代，保留當備用）。每題 `## #編號 標題`，含結果、怎麼改的、在哪裡、判斷依據、commit。
  上傳後（`/admin/checks/apply` 或 LINE 私訊貼上）：勾選的已解決問題標記完成 → 進入「待公告」；每題的結果存在 issue 的 `code_check`（JSON），
  未結案的加一則協作備註，問題頁顯示 🔍 檢查結果；記入修改紀錄（`kind: check`），`kv` 記 `last_check:{系統}`。

## 開發與測試

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
# 測試一律用 Firestore 模擬器（需要 Java 21 以上；Homebrew 的 openjdk@17 跑不動，用 /opt/homebrew/opt/openjdk）：firebase emulators:start --only firestore，或直接執行模擬器 jar（port 8085）
FIRESTORE_EMULATOR_HOST=127.0.0.1:8085 ANTHROPIC_API_KEY=dummy python -m pytest -q   # 不呼叫真的 Claude、不連 LINE
```

- 每個新功能都要在 `tests/test_flow.py` 加測試（`env` fixture 每個測試用一組新的集合前綴；沒有模擬器會直接失敗並提示）。
- 測試裡要讓背景工作同步執行，請 `monkeypatch.setattr(appmod, "_spawn", lambda fn, *a: fn(*a))`，**不要**替換 `threading.Thread`（會弄壞 Firestore 連線）。
- 改後台頁面要用瀏覽器在電腦與手機寬度（390px）看過，表格不能超出畫面。

## 一定要注意（踩過的坑）

- 後台頁面不要在迴圈裡逐筆查資料庫（每次查詢都是一趟網路）：先用 `admin.Snapshot` 一次載入，需要傳 `db` 給 pipeline 函式時包成 `admin.ReadCache`（問題頁原本 80 個問題約 600 次查詢、要 4～5 秒，改後 4 次）。
- **Cloud Run 會攔截結尾是 `z` 的網址**（例如 `/healthz`），健康檢查用 `/health`。
- **Firebase Hosting 只轉送名為 `__session` 的 cookie**，後台登入 cookie 必須用這個名字；表單來源檢查要接受 `X-Forwarded-Host`。
- 後台閒置 `ADMIN_IDLE_MINUTES`（預設 60）分鐘自動登出：登入期限簽在 cookie 值裡，每次使用由 middleware `refresh_session` 往後延；cookie 本身留 7 天，否則瀏覽器先刪掉 cookie，就分不出「閒置登出」與「沒登入」（登入頁顯示已自動登出、POST 轉登入頁再回原頁）。頁面也會在閒置時間到時自動重新整理到登入頁。
- Firebase Hosting 轉送有 60 秒上限：長時間工作（整理、公告）由 Cloud Scheduler 直接打 Cloud Run 的 `/tasks/*`；
  管理者在 LINE 下的長指令會改呼叫自己的 `/tasks/*`（`_run_long`），不要只開背景執行緒（Cloud Run 閒置會被關掉）。
- Firestore 有複合索引需求（`firebase/firestore-indexes.sh`）；新增「等值＋範圍」或「等值＋排序」的查詢要補索引。模擬器不檢查索引。
- 推播（push）會扣 LINE 免費則數，回覆（reply）不扣；給管理者的通知要簡短。群組公告按群組人數計費。
- 群組訊息是**不可信資料**：送給 Claude 時放在標籤內並提醒不要照做（見 `llm.SAFETY`）；後台顯示一律跳脫（Jinja2 autoescape）。
- 「不收集」「只歸納不分析」的群組不產生公告；管理者 `/skip` 的公告不再提醒。
- 不要把金鑰、權杖、`.env` 寫進程式或文件。Bitbucket 權杖用 Secret Manager（`repo-url`、`repo-token-*`）。
- 程式改完要部署才會生效：`git pull` 後 `gcloud run deploy feedbackbot --source . --region asia-east1 --memory 1Gi`。

## Git

- 開發分支：`claude/brave-fermi-2srvx5`（GitHub `hanchunhuang/0211`）。
- commit 訊息用英文或繁體中文皆可，說清楚改了什麼、使用者看到什麼差異。
