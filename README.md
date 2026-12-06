# applykit

自動巡查職缺、評分、填表、送出，並且追蹤哪一筆真的有回應。

全部在你自己的電腦上跑。你的履歷、信箱密碼、個人資料不會上傳到任何地方，
開發者也看不到。代價是你要自己裝幾個東西，大約二十分鐘。

---

## 你要先準備的（跟電腦無關的部分）

這五樣東西沒有的話，裝完工具也動不了。先準備好再開始。

**1. 一份 PDF 履歷，5MB 以內。**
有些 ATS 會拒收超過 5MB 的檔案。檔名用英文，有些系統會把中文檔名吃掉。

**2. 一個專門收求職信的 Gmail。**
不要用日常信箱。原因有兩個：工具會讀這個信箱來判斷哪一筆投遞有回應，
你不會想讓它讀你的私人信件；而且求職信量很大，混在一起你會漏掉面試邀約。

**3. 那個 Gmail 的「應用程式密碼」。**
在 [myaccount.google.com/apppasswords](https://myaccount.google.com/apppasswords) 產生一組 16 碼，
只給「郵件」權限。這不是你的 Google 密碼，可以隨時撤銷。
需要先開啟兩步驟驗證才看得到這個選項。

**4. 你的工作許可身分講清楚。**
Student Pass？Employment Pass？公民？需不需要雇主協辦？
這是表單上最常用來篩人的題目，答錯比誠實回答「需要協辦」更糟——
對方事後發現，等於你在申請表上說了假話。

**5. 一個 LinkedIn 帳號，而且你已經在自己的瀏覽器裡登入。**
工具用你已經登入的瀏覽器工作階段，不會問你 LinkedIn 密碼。

---

## 電腦上要裝的

只要有 Python 3.10 以上，剩下的交給安裝器。

### macOS

在 Finder 裡**雙擊 `install.command`**，或在終端機執行：

```bash
./install.sh
```

它會建立一個獨立的 Python 環境（`~/.applykit/venv`），裝好相依、下載瀏覽器核心、
產生 `./applykit` 啟動器，然後帶你建立個人檔案。不會汙染系統 Python，也不會跟 conda 打架。

沒有 Python 的話它會告訴你去哪裝：[python.org 下載](https://www.python.org/downloads/)
最簡單，有 Homebrew 的話 `brew install python@3.12` 也行。

鑰匙圈是系統內建的，不用裝。

### Windows

在 PowerShell 裡執行原生安裝器（**未在 Windows 實機驗證**）：

```powershell
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

若執行原則已允許本機腳本，也可以直接跑 `.\install.ps1`。它會建立獨立環境（`%USERPROFILE%\.applykit\venv`）、
安裝相依套件與瀏覽器核心、檢查或產生 `.\applykit.cmd` 啟動器，並帶你建立個人檔案。

沒有 Python 的話，安裝器會提示去 [python.org 下載](https://www.python.org/downloads/)
（記得勾選 Add python.exe to PATH）或用 `winget install -e --id Python.Python.3.12`。
Windows 憑證管理員透過 `keyring` 套件支援，會隨相依套件一併安裝，不用另外設。

安裝後用 `.\applykit.cmd` 取代 `./applykit`：

```powershell
.\applykit.cmd setup
.\applykit.cmd doctor
.\applykit.cmd scan --dry-run
```

> 備案：如果原生 PowerShell 流程在你的環境遇到問題，仍然可以在 **WSL** 或 **Git Bash** 裡跑 `./install.sh`。

### Linux

```bash
./install.sh
```

Debian/Ubuntu 可能要先 `sudo apt install python3-venv`，安裝器會提示。

### 選配：本地評分模型

職缺評分預設交給在你電腦上跑的 Qwen 模型，不送雲端，也不花錢。
沒裝的話會退化成關鍵字比對，會挑進比較多不相關的職缺。

```bash
# 從 https://ollama.com 下載安裝，然後
ollama pull qwen3:8b     # 約 5GB
```

---

## 三步開始

```bash
./applykit setup
```

問二三十個問題，建立你的個人檔案。答案存在 `~/.applykit/profile.yaml`，
權限 600（只有你讀得到）；Gmail 應用程式密碼存進系統鑰匙圈，不落地成檔案。
任何時候可以重跑來修改，按 Enter 保留原值。

```bash
./applykit doctor
```

檢查環境。每一項失敗都會告訴你缺什麼、怎麼補，不是只印個 FAIL。

```bash
./applykit scan --dry-run
```

跑一次巡查但**不送出任何申請**，只列出它會投哪些職缺、評分多少、為什麼。
第一次務必先跑這個，確認它挑的東西你認得。

確認沒問題之後把 `--dry-run` 拿掉，它就會開始投。

---

## 不想開終端機的話

```bash
./applykit ui
```

起一個只在這台電腦跑的網頁，印出網址（帶一次性 token，每次啟動都不一樣），
自動開瀏覽器。三個畫面：

- **審核** —— 跑 dry-run，把它打算投的每一筆列出來，附上評分、走哪條通道、
  模型為什麼挑它、以及它自己標出的落差。這是上面那句「確認它挑的東西你認得」
  真正能做的地方。
- **設定** —— `setup` 的問答變成表單，寫回同一份 `profile.yaml`，
  旁邊附 `doctor` 的檢查結果。
- **追蹤** —— 投遞按階段列出來。

**這個網頁不會送出任何申請。** 審核頁只跑 dry-run，沒有送出鈕。
要實際投遞，仍然只能你自己到終端機跑不帶 `--dry-run` 的 `./applykit scan`。

這不是偷懶。README 要你先看幾天再放手，而一顆網頁上的送出鈕會讓那個判斷期
變成一次點擊就跳過——跳過的代價是替你送出錯的申請，而送出去的申請收不回來。
介面該讓判斷變容易，不是讓判斷變得可以省略。

---

## 每天自動跑（排程）

```bash
./applykit schedule add --at 09:00
```

預設只會排程執行 `scan.py --dry-run`（**只巡查與評分，不送出任何申請**），
讓你每天早上固定看一次清單確認它挑的職缺正不正常。

常用子命令：

```bash
./applykit schedule add --at 09:00   # 設定每日 09:00 排程（預設 --dry-run）
./applykit schedule list             # 查看目前排程、模式、後端與啟用狀態
./applykit schedule status           # 查看後端、模式、下次與上次執行結果
./applykit schedule remove           # 移除排程設定與系統排程工作
```

要讓排程真的自動送出申請，必須明確加上 `--i-know-this-submits`：

```bash
./applykit schedule add --at 09:00 --i-know-this-submits
```

> **警告**：啟用 `--i-know-this-submits` 後，排程執行時**不會帶 `--dry-run`**，
> 會在你不在電腦前的時候自動送出申請。請務必先用預設的 `--dry-run` 排程跑幾天、
> 確認挑選結果沒問題後再開啟。

跨平台後端會依作業系統自動選擇（也可以 `--backend` 指定）：

- **macOS**：`launchd`（寫入 `~/Library/LaunchAgents/com.applykit.scan.plist` 並用 `launchctl` 載入）
- **Windows**：工作排程器（產生 `schtasks` 指令與 Task Scheduler XML；在 Windows 上會直接透過 `schtasks` 套用）
- **Linux**：優先使用 `systemd --user` timer（`~/.config/systemd/user/applykit-scan.*`）；若系統沒有可用的 `systemd --user`，會自動退回 `crontab`（只管理帶有 `# applykit-schedule` 標記的那一行，不會覆蓋其他既有排程）
- **無法偵測或未支援的平台**：印出原因與完整的手動設定指令

執行紀錄與日誌預設存在 `~/.applykit/`（或 `APPLYKIT_DIR` 環境變數指定的目錄）下的 `schedule.json`、`schedule_status.json` 與 `logs/schedule.log`。

---

## 這個工具不做的四件事

這不是還沒做，是刻意不做。

**一、不填證件號碼。** NRIC、FIN、護照號一律不存、不填、不碰。
遇到要求證件號的表單，它會把其他欄位填完、把瀏覽器留在那一頁、通知你本人輸入。
證件號外洩等於身分被盜用，而自動填表填錯對象無法回收。

**二、不建帳號、不輸入密碼、不過 CAPTCHA。**
碰到要註冊或出現驗證就停下來通知你。
一個真實數字：307 筆投遞裡有 21 筆卡在這裡，佔 7%。這是邊界，不是缺陷。

**三、不簽任何同意書。**
背景調查授權、醫療聲明、「本人未使用 AI 工具完成此申請」之類的宣告，
一律停下來問你。那是你簽的，不是工具簽的。

**四、不碰財務與身分資料。** 銀行帳號、CPF、稅號一概不填。

**還有一條不是邊界、是前提：它不會替你編經歷。**
「描述一個你做過的專案」這種題目，答案只會從 `experience` 那一段長出來。
那段留空的話，本地模型手上什麼都沒有，它會生一個沒發生過的專案——
真實模擬時就發生過一次，它寫了一份不存在的 IoT 能耗分析。
所以現在是：`experience` 空的時候，這類題目直接留給你自己答。

---

## 可以期待什麼

這些數字來自同一個人在新加坡投遞 307 份實習的完整紀錄
（2026 年 10 月至 12 月），不是行銷文案：

| | |
|---|---|
| 完全沒有回音的比例 | **85%** |
| 收到任何真實回應 | 27 筆 / 307 |
| 進到面試 | 11 場 |
| 拿到 offer | 1 個 |

**85% 沒有回音是正常的分母。** 投了三十份沒消息不代表你有問題。

另外三件從那份資料學到、工具已經照著做的事：

- **公司自家 ATS 的回應率是 LinkedIn 一鍵投遞的 1.6 倍**（15.6% 對 9.8%）。
  所以同一個職缺有兩條路時，工具優先走外部網站，即使那要多花十五分鐘填表。
- **LinkedIn 的「已查看您的應徵資料」不算回應。** 那是平台通知，不是雇主在看你。
  工具不把它算進回應率。
- **會動的在第 14 天之前就動了。** 那份資料裡 17 筆推進到測驗或面試的投遞，
  中位數是投遞後 4 天，12 筆在一週內，而最慢的一筆是第 14 天——之後一筆都沒有。
  所以追蹤表會在第 14 天把投遞標成冷卻，讓你知道該往前看了。

---

## 風險告知

**自動化投遞違反 LinkedIn 的使用者條款。** 帳號有可能被限制或停用。
工具已經加了節流和隨機延遲降低風險，但不能保證。
你的 LinkedIn 帳號是你的資產，這個決定要你自己做。

**全自動模式會在你不在電腦前的時候送出申請。** 它會投錯職缺，
也會對開放式問答給出平庸的答案。先用 `--dry-run` 跑幾天，
看它挑的東西你認不認得，再決定要不要放手。

**你的個資留在你的電腦，但備份也會帶走它。**
`~/.applykit/profile.yaml` 裡有你的地址和電話。
如果你的家目錄會同步到雲端，它也會跟著上去。

---

## 檔案

### 設定層
| 檔案 | 作用 |
|---|---|
| `setup.py` | 建立個人檔案的互動式嚮導 |
| `doctor.py` | 環境與設定檢查 |
| `applykit_profile.py` | 個人檔案載入層，管線只跟這支說話 |
| `secrets_store.py` | 憑證存取，一律走系統鑰匙圈 |
| `profile.example.yaml` | 個人檔案的完整欄位說明 |
| `install.ps1` / `applykit.cmd` | Windows 原生 PowerShell 安裝器與啟動器（未在 Windows 實機驗證） |

### 管線
| 檔案 | 作用 |
|---|---|
| `scan.py` | **單一入口**：巡查、評分、路由、派送 |
| `scheduler.py` | 跨平台每日排程（launchd / Windows 工作排程器 / systemd / crontab），預設 `--dry-run` |
| `ui.py` / `ui_index.html` | 本機網頁介面，只綁 127.0.0.1，不送出申請 |
| `local_fast_scan.py` | 巡查職缺並用本地模型評分 |
| `form_harness.py` | 表單抽象層與送出前的不變量檢查 |
| `answer_facts.py` | 表單題目的答案規則 |
| `shared_apply_core.py` | 兩種投遞通道共用的核心 |
| `playwright_direct_apply.py` | LinkedIn 一鍵投遞 |
| `external_apply_agent.py` | 公司自家 ATS 投遞 |
| `tracker.py` | 投遞狀態機與 CLI |
| `local_mail_tracker.py` | 讀信判斷哪一筆有回應 |
| `gmail_verifier.py` | 投遞結果的信件驗證 |
| `chrome_search.py` / `db_manager.py` | 搜尋與本機資料庫 |

### 工具
| 檔案 | 作用 |
|---|---|
| `profile_schema.py` | 欄位定義與驗證規則，終端機與網頁共用的單一來源 |
| `tools/pii_gate.py` | 個資閘門，綁成 pre-commit hook |
| `tools/port.py` | 從舊管線搬移並替換個人資料 |
| `regions/*.yaml` | 各地區的答題規則，`_default.yaml` 是保守退路 |
| `answerers/` | 開放式問答的可抽換後端：Claude CLI、Ollama、純規則 |

佔位模組：`langfuse_tracer.py` 與 `vanda_model_bridge.py` 都是 no-op，
不連任何外部服務。要接自己的觀測後端或本地模型就改這兩支。

---

## 目前狀態

整條鏈實測跑通過一次：在一份全新的個人檔案下，`setup` → `doctor` →
`scan --dry-run` 走完，巡查抓到職缺、本地模型評了分、通道路由選了外部 ATS、
列出會投的三筆，而且沒有建立 `state.json`。74 個離線測試全過，個資閘門乾淨。

`--dry-run` 的保證是程式層面的，不是靠自律：`dispatch_apply()` 第一行就在
`dry_run` 時直接回傳，連投遞模組的 `import` 都不會執行，所以瀏覽器沒有機會被啟動。

證件號碼那一欄永遠回傳 `ASK_USER`，三個獨立位置都擋。遇到要填證件號的表單，
它停下來讓你自己填，不會猜、也不會從個人檔案裡讀——因為那裡根本不存。

還沒做的：

- 其他無法自動偵測或未支援的作業系統環境，排程仍需依 `./applykit schedule` 輸出的指令手動設定（macOS launchd、Windows 工作排程器與 Linux systemd／crontab 已支援）
- 網頁介面只涵蓋設定、審核與追蹤，排程與投遞仍然在終端機
- Windows 原生 PowerShell 安裝器（`install.ps1` 與 `applykit.cmd`）已加上，但尚未在 Windows 實機驗證
- 地區包目前有新加坡、台灣、美國、英國、歐盟五個（`regions/*.yaml`），
  其他地區退回 `_default.yaml`，地區專屬題目回 `ASK_USER` 讓你自己答。
  五個包裡拿不準的題目也一律是 `ASK_USER`——工作許可題答錯等於在申請表上說假話，
  寧可少答一題
- **全自動送出路徑沒有在真實 ATS 上跑過。** 已經在本機架一份假 ATS，用
  `dry_run=False` 真的把整份表單填完、按下送出鈕、收到確認頁，證件號邊界也確實
  在那條路徑上停了下來。那一輪抓到三個只有真跑才會現形的 bug：追蹤器的 no-op
  佔位物件缺方法、背景調查同意書被自動勾選、`Expected Graduation (YYYY-MM)` 被
  填成只有年份。三個都修了並補上回歸測試。但假 ATS 不是真 ATS，真實的 DOM 千奇
  百怪。第一次拿掉 `--dry-run` 時請自己在旁邊看著
