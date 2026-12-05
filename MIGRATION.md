# 從 linkedin-job-apply 搬過來要做的事

現有管線（`~/.claude/scheduled-tasks/linkedin-job-apply/`，約 400KB Python）
是整套最難的部分，但它現在跟一個特定的人綁在一起。發佈之前必須處理這些。

## 一、先清掉原始碼裡的個資（擋住發佈，優先做）

| 位置 | 內容 | 處理 |
|---|---|---|
| `answer_facts.py` 的 `_DEFAULTS` | **證件號碼、手機、地址、郵遞區號、信箱、姓名、GPA** | 整塊刪掉，改成 `from profile import facts` |
| `secret_config.py` | Gmail 應用程式密碼、`STD_APPLY_EMAIL`、`STD_APPLY_PASSWORD` | 改成 `profile.gmail_credentials()`，密碼進鑰匙圈 |
| 16 個檔案裡寫死的家目錄 | 絕對路徑與個人 vault 位置 | 改成 `Path.home()` 或設定檔欄位 |
| `answer_facts.STANDARD_ANSWERS_MD` | 指向個人 Obsidian vault 的絕對路徑 | 來源改成 `profile.facts()` |
| `jobs_tg.py` 的 Telegram 設定 | 指向 `~/Projects/tg-antigravity-bot/config.json` | 改成選配，token 進鑰匙圈 |

檢查方式（不要用 grep 手寫樣式，那等於把個資再抄一次）：

```bash
python3 tools/pii_gate.py /path/to/linkedin-job-apply
```

這行要回傳空的才能給別人看。

2026-12-06 掃過的實際結果：

- **證件號** 出現在 3 個檔案：`executor-prompt.md`、`answer_facts.py`、`test_answer_rules.py`
- **手機號** 出現在 10 個檔案，包括 `state.json`、`apply_queue.log`、
  和三個 `.bak-*` 備份檔

備份檔和 log 最容易漏。`.bak-20261113`、`.bak-20261120` 這些要一起刪或排除。

好消息：那個目錄目前不是 git repo，所以沒有歷史殘留問題。
**第一次 git init 之前要先清乾淨**，否則 PII 就永久留在歷史裡了。

## 二、把新加坡專屬的假設抽出來

`answer_facts.rule_option()` 裡的規則有不少是針對新加坡實習寫的：
Student Pass、本地薪資區間、NUS 學制、SC/PR 題目的答法。
這些要變成 `profile.yaml` 的欄位或地區設定檔，不然非新加坡的使用者會答出錯誤答案。

## 三、拿掉對你個人環境的依賴

- `executor-prompt.md` 靠 Claude Code CLI 跑開放式問答。每個使用者都要自己的額度，
  而且目前是 `claude -p` 的硬編碼呼叫。要改成可抽換：Claude CLI、本地 Ollama、或純規則。
- `langfuse_tracer.py`、`export_to_tableau.py`、`build_dashboard.py` 連到你自己的服務，
  發佈版應該整批移除或改成選配。
- launchd 排程（`com.user.linkedin-*`）是 macOS 專屬。Windows 要用工作排程器，
  安裝器要處理這段。

## 四、還沒有的東西

- `scan.py` —— README 裡承諾的單一入口，現在實際上是 `local_fast_scan.py`
  加 `playwright_direct_apply.py` 加 `external_apply_agent.py` 三支分開跑。
  要包成一支吃 `profile.yaml` 的指令。
- 追蹤表 —— 現在輸出到你個人的 Artifact。發佈版要改成本機 HTML 或 SQLite。
- 安裝器 —— README 要使用者自己跑五行 pip。非技術使用者會卡在這裡。
  這是「造福每個人」和「造福會用終端機的人」之間的差距。
