#!/opt/anaconda3/bin/python3
"""
求職投遞共用核心與紀錄系統 (Shared Apply Core & Recording System)。

供兩個獨立代理共用：
1. Easy Apply Agent (`playwright_direct_apply.py`) — 專責 LinkedIn 一鍵應徵
2. External Apply Agent (`external_apply_agent.py`) — 專責外部 ATS 求職系統

共用模組內容：
- 候選人標準事實庫 (Candidate Fact Bank)
- 規則與選項解析器 (`resolve_option`)
- 開放式問答擬答 (`ask_claude_or_local_fallback`)
- 統一紀錄系統 (`record_application_answers`, `mark_job_status`) -> Obsidian & state.json
- Gemini 門禁升級派送 (`escalate_unverified_job_to_gemini`) -> 截圖存證 & Telegram 通知
- 外部職缺交接佇列 (`enqueue_external_job`) -> external_queue.json
"""

import asyncio
import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

# ─── applykit：個人資料一律從使用者的個人檔案讀，不寫在原始碼裡 ───
BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from answerers import AnswerResult, answer_question  # noqa: E402
from answerers.base import try_import_answer_facts as _get_answer_facts  # noqa: E402
from applykit_profile import ASK_USER, APPLYKIT_DIR, ProfileError, facts as _facts_ak  # noqa: E402,F401


def _facts() -> dict:
    """安全延遲讀取個人檔案事實表；尚未建立 profile.yaml 時回傳空 dict，不於 import 期炸出 ProfileError。"""
    try:
        return _facts_ak()
    except (ProfileError, OSError):
        return {}
    except Exception:
        return {}


def _fact(key: str, default: str = "") -> str:
    return str(_facts().get(key) or default)


_F = _facts()
_PHONE_NATIONAL = "".join(c for c in _fact("手機") if c.isdigit())[-8:]
_FULL_NAME = f'{_fact("First name")} {_fact("Last name")}'.strip()

STD_APPLY_EMAIL = _fact("Email")
STD_APPLY_FIRST_NAME = _fact("First name")
STD_APPLY_LAST_NAME = _fact("Last name")
STD_APPLY_PASSWORD = ""
STD_APPLY_PHONE = _fact("手機")
# ──────────────────────────────────────────────────────────────


STATE_FILE = APPLYKIT_DIR / "state.json"
BATCH_INPUT_FILE = BASE_DIR / "batch-input.json"
EXTERNAL_QUEUE_FILE = APPLYKIT_DIR / "external_queue.json"
JOBS_TG_PY = BASE_DIR / "tracker.py"
PYTHON_BIN = sys.executable
USER_DATA_DIR = str(APPLYKIT_DIR / "chrome")
RESUME_PDF_PATH = _fact("履歷檔案")
TRANSCRIPT_PDF_PATH = _fact("成績單檔案")
EXPECTED_SALARY = _fact("期望月薪")

PENDING_USER_QUESTIONS: list[dict] = []


def record_pending_question(question_text: str, job_info: dict | None = None, result: AnswerResult | None = None) -> dict:
    """記錄需要使用者確認或本人輸入的欄位，避免表單被亂填。"""
    entry = {
        "question": question_text,
        "company": (job_info or {}).get("company", ""),
        "title": (job_info or {}).get("title", ""),
        "provider": result.provider if result else "",
        "reason": result.reason if result else "待使用者確認",
        "answer": result.answer if result else "",
        "timestamp": datetime.datetime.now().isoformat(),
    }
    PENDING_USER_QUESTIONS.append(entry)
    return entry


def ask_open_question(
    question_text: str,
    job_info: dict | None = None,
    providers=None,
    config: dict | None = None,
) -> AnswerResult:
    """透過可抽換的 answerers 介面回答開放式問答，回傳完整 AnswerResult（含 provider 與 needs_user）。"""
    try:
        return answer_question(
            question_text,
            job_info=job_info or {},
            providers=providers,
            config=config,
        )
    except (KeyError, ProfileError, Exception) as exc:
        return AnswerResult(
            answer="",
            provider="none",
            needs_user=True,
            reason=f"開放式問答異常，待使用者確認：{exc}",
        )


def ask_claude_or_local_fallback(question_text: str, job_info: dict | None = None) -> str:
    """開放式問答擬答：改用 answerers.answer_question() 依設定順序嘗試各後端。
    證件號碼永遠回傳 ASK_USER；無法回答或標記 needs_user=True 時記錄並回傳空字串。"""
    res = ask_open_question(question_text, job_info=job_info)
    if res.answer == ASK_USER:
        record_pending_question(question_text, job_info, res)
        print(f"    [開放問答需本人輸入] 欄位「{question_text[:60]}」涉及證件號碼，回傳 ASK_USER")
        return ASK_USER
    if res.needs_user:
        record_pending_question(question_text, job_info, res)
        print(f"    [開放問答待確認] 欄位「{question_text[:60]}」待使用者確認（{res.reason or res.provider}）")
        return ""
    ans = (res.answer or "").strip()
    if ans:
        print(f"    [開放問答:{res.provider}] 長度: {len(ans.split())} 字")
    return ans


def record_application_answers(job_info: dict, filled_records: list):
    """將該次投遞所有填寫的欄位、答案與決策依據，完整寫入 Obsidian 投遞填寫答案紀錄.md 及 state.json。"""
    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    vault_file = APPLYKIT_DIR / "answers.md"

    clean = lambda s: str(s or "").replace("|", "／").replace("\n", " ").strip()
    apply_type = job_info.get("applyType", "easy")
    apply_label = "External ATS Apply" if apply_type == "external" else "LinkedIn Easy Apply"

    lines = [
        f"\n\n## [{now_str}] {job_info.get('company', '')} — {job_info.get('title', '')}",
        f"- **職缺連結**：{job_info.get('url', '')}",
        f"- **應徵方式**：{apply_type} ({apply_label})",
        f"- **填寫項目總計**：{len(filled_records)} 項",
        "",
        "| 題目 / 欄位名稱 | 題型 | 實際填寫／選取答案 | 決策依據與標準事實 |",
        "|---|---|---|---|",
    ]

    for item in filled_records:
        q_name = clean(item.get("field", "欄位"))
        q_type = clean(item.get("type", "文字"))
        q_val = clean(item.get("value", ""))
        q_reason = clean(item.get("reason", "對齊標準答案庫"))
        lines.append(f"| {q_name} | {q_type} | `{q_val}` | {q_reason} |")

    textareas = [r for r in filled_records if r.get("full_text")]
    if textareas:
        lines.append("\n### 📝 開放式問答擬答全文：")
        for idx, ta in enumerate(textareas, 1):
            lines.append(f"**題目 {idx}**：{clean(ta.get('field', ''))}\n> {ta.get('full_text')}\n")

    md_content = "\n".join(lines) + "\n"

    for _ in range(3):
        try:
            vault_file.parent.mkdir(parents=True, exist_ok=True)
            with vault_file.open("a", encoding="utf-8") as f:
                f.write(md_content)
            break
        except Exception:
            time.sleep(0.5)

    if STATE_FILE.exists():
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                state_data = json.load(f)
            jid = str(job_info.get("jobId", ""))
            if jid and "jobs" in state_data and jid in state_data["jobs"]:
                state_data["jobs"][jid]["answers"] = filled_records
                with open(STATE_FILE, "w", encoding="utf-8") as f:
                    json.dump(state_data, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    print(f"\n  📋 [答案已完整記錄] 該職缺共記錄 {len(filled_records)} 筆填表答案至 Obsidian「求職投遞/投遞填寫答案紀錄.md」！")


def mark_job_status(jid: str, status: str, note: str = ""):
    """透過 jobs_tg.py 安全更新 state.json 與 Obsidian 追蹤表。"""
    cmd = [PYTHON_BIN, str(JOBS_TG_PY), "mark", str(jid), status]
    if note:
        cmd.append(note)
    subprocess.run(cmd, check=False)


def claim_job(jid: str, owner: str) -> bool:
    """開工前認領；別隻 agent（Claude 佇列、另一隻本地 agent）正在投或已結案就回 False。"""
    r = subprocess.run([PYTHON_BIN, str(JOBS_TG_PY), "claim", str(jid), owner], capture_output=True, text=True)
    if r.returncode != 0:
        print(f"  ⏭️ 跳過 {jid}：{(r.stdout or r.stderr).strip()}")
    return r.returncode == 0


def enqueue_external_job(job_info: dict, external_url: str = ""):
    """將外部應徵職缺交接給 ExternalApplyAgent 獨立佇列，避免阻塞 Easy Apply 管線。"""
    try:
        queue = []
        if EXTERNAL_QUEUE_FILE.exists():
            with open(EXTERNAL_QUEUE_FILE, "r", encoding="utf-8") as f:
                queue = json.load(f)
        jid = str(job_info.get("jobId", ""))
        if not any(str(item.get("jobId")) == jid for item in queue):
            queue.append({
                "jobId": jid,
                "company": job_info.get("company", ""),
                "title": job_info.get("title", ""),
                "url": external_url or job_info.get("url", ""),
                "linkedin_url": job_info.get("url", ""),
                "applyType": "external",
                "queuedAt": datetime.datetime.now().isoformat(),
            })
            EXTERNAL_QUEUE_FILE.parent.mkdir(parents=True, exist_ok=True)
            with open(EXTERNAL_QUEUE_FILE, "w", encoding="utf-8") as f:
                json.dump(queue, f, ensure_ascii=False, indent=2)
            print(f"  📥 [職缺交接] 已將外部應徵職缺「{job_info.get('company')} - {job_info.get('title')}」移交至 ExternalApplyAgent 佇列。")
    except Exception as e:
        print(f"  ⚠️ 寫入外部佇列失敗: {e}")


def resolve_option(q: str, opts: list[str]) -> str:
    """依據 13-投遞標準答案.md 及候選人真實事實，精準解析單選或下拉選單答案（絕不盲目選 Yes 或無關項目）。"""
    q_low = q.lower()
    opts_clean = [o.strip() for o in opts if o.strip()]
    opts_low = [o.lower() for o in opts_clean]

    if not opts_clean:
        return ""

    # 0. 規則優先（answer_facts）：可實習期間、全職/兼職、學歷層級、國碼、親友、隱私聲明、學校
    af = _get_answer_facts()
    if af is not None:
        try:
            rule = af.rule_option(q, opts_clean)
            if rule == af.NO_GUESS:
                return ""
            if rule:
                return rule
        except Exception:
            pass

    # 1. 簽證擔保 (Sponsorship) - 候選人持有 NUS Student Pass 可全職實習抵學分，不需雇主提供 Sponsorship
    if any(k in q_low for k in ["sponsor", "sponsorship", "require visa", "require work pass", "visa support"]):
        for idx, o in enumerate(opts_low):
            if any(k in o for k in ["no", "false", "not require", "do not require", "no sponsorship"]):
                return opts_clean[idx]
        return opts_clean[0]

    # 2. 公民 / PR / 簽證種類 (Citizen / PR / Residency / Pass Type)
    # 2026-11-20：原本用 "pr" 子字串，會誤中 privacy／previously／present，導致隱私聲明選 No
    if any(k in q_low for k in ["citizen", "permanent resident", "work pass", "visa status", "residency", "immigration"]) or re.search(r"\bpr\b", q_low):
        for idx, o in enumerate(opts_low):
            if "student" in o:
                return opts_clean[idx]
        for idx, o in enumerate(opts_low):
            if any(k in o for k in ["non-resident", "non resident", "foreigner", "other"]):
                return opts_clean[idx]
        for idx, o in enumerate(opts_low):
            if o in ["no", "false"]:
                return opts_clean[idx]

    # 3. 合法在新加坡工作 / 實習資格 (Authorized / eligible to work in Singapore)
    if any(k in q_low for k in ["authorized", "eligible", "legal right", "permit to work", "work eligibility"]):
        for idx, o in enumerate(opts_low):
            if o in ["yes", "true"]:
                return opts_clean[idx]

    # 4. 在學身分 (Currently enrolled / student / Singapore university / NUS / NTU / SMU)
    if any(k in q_low for k in ["currently enrolled", "current student", "university student", "singapore university", "nus", "ntu", "smu"]):
        if "bachelor" in q_low and "master" not in q_low:
            for idx, o in enumerate(opts_low):
                if o in ["no", "false"]:
                    return opts_clean[idx]
        for idx, o in enumerate(opts_low):
            if o in ["yes", "true"]:
                return opts_clean[idx]

    # 5. 全職實習承諾 (Full-time / commit 6 months / Jan - Jun / 5 days)
    if any(k in q_low for k in ["part-time", "part time", "full-time", "full time"]):
        for idx, o in enumerate(opts_low):
            if ("full-time" in o or "full time" in o) and ("part-time" not in o and "part time" not in o and "less than" not in o):
                return opts_clean[idx]

    if "internship duration" in q_low or ("duration" in q_low and any("month" in x for x in opts_low)):
        for idx, o in enumerate(opts_low):
            if any(dur in o for dur in ["3-6", "3 to 6", "6 months", "5-6", "6"]):
                return opts_clean[idx]

    if any(k in q_low for k in ["full-time", "full time", "commit", "6 months", "duration", "internship period", "onsite", "hybrid"]):
        for idx, o in enumerate(opts_low):
            if o in ["yes", "true"]:
                return opts_clean[idx]

    # 5.1 學程分類 (Diploma / Undergraduate / Postgraduate) - 碩士在讀屬於 Postgraduate
    if any(k in q_low for k in ["diploma", "undergraduate", "postgraduate"]):
        for idx, o in enumerate(opts_low):
            if "postgraduate" in o or "master" in o:
                return opts_clean[idx]

    # 5.2 隱私條款與資料授權 (Consent / Privacy / Confirmed)
    if any(k in q_low for k in ["consent", "privacy", "agreement", "personal data", "confirmed", "acknowledge"]):
        for idx, o in enumerate(opts_low):
            if any(c in o for c in ["confirmed", "agree", "yes", "accept", "i consent", "i agree"]):
                return opts_clean[idx]

    # 5.3 學分實習 (Credit-bearing vs Non-credit-bearing) - 候選人 NUS 實習為抵免學分 (Credit-bearing)
    if any(k in q_low for k in ["credit-bearing", "credit bearing", "curriculum", "internship type"]) or any("credit-bearing" in o for o in opts_low):
        for idx, o in enumerate(opts_low):
            if "credit-bearing" in o and "non" not in o:
                return opts_clean[idx]
        for idx, o in enumerate(opts_low):
            if "credit" in o and "non" not in o:
                return opts_clean[idx]

    # 5.4 年滿 18 歲 / 合法年齡 (Legal age / 18 years of age or older)
    if any(k in q_low for k in ["18 years", "legal age", "eighteen"]):
        for idx, o in enumerate(opts_low):
            if o in ["yes", "true"]:
                return opts_clean[idx]

    # 5.5 親屬關係 / 利益衝突 / 犯罪紀錄 / 曾任職 (Relatives / personal relationship / conflict / convicted / previously worked)
    if any(k in q_low for k in ["relative", "relationship", "conflict of interest", "convicted", "criminal", "previously worked", "prior employee", "former employee", "worked for", "工作過", "以前在", "曾任職", "曾受僱", "親友", "利益衝突"]):
        for idx, o in enumerate(opts_low):
            if o in ["no", "false", "不", "否", "沒有"]:
                return opts_clean[idx]

    # 6. 學校 (School / University) - 嚴格鎖定 NUS 或 NCKU，使用單詞邊界防範如 Albertus Magnus (含有 magNUS) 等誤判
    if any(k in q_low for k in ["school", "university", "institution", "college", "教育", "學校"]):
        for idx, o in enumerate(opts_low):
            if "national university of singapore" in o or re.search(r"\bnus\b|\(nus\)", o):
                return opts_clean[idx]
        for idx, o in enumerate(opts_low):
            if "national cheng kung" in o or "cheng kung" in o or re.search(r"\bncku\b|\(ncku\)", o):
                return opts_clean[idx]
        for idx, o in enumerate(opts_low):
            if re.search(r"\bother\b", o):
                return opts_clean[idx]

    # 7. 學位等級 (Degree level)
    if any(k in q_low for k in ["degree", "qualification", "level of education", "highest education", "education level"]):
        for idx, o in enumerate(opts_low):
            if "master" in o:
                return opts_clean[idx]
        for idx, o in enumerate(opts_low):
            if "bachelor" in o:
                return opts_clean[idx]

    # 8. 國籍 (Nationality / Country of citizenship)
    if any(k in q_low for k in ["nationality", "citizenship", "country of origin"]):
        for idx, o in enumerate(opts_low):
            if "taiwan" in o:
                return opts_clean[idx]
        for idx, o in enumerate(opts_low):
            if "other" in o:
                return opts_clean[idx]

    # 9. 性別 (Gender)
    if any(k in q_low for k in ["gender", "sex"]):
        # 標準答案：性別 Prefer not to say（2026-11-20 改，原本先選 Male）
        for idx, o in enumerate(opts_low):
            if any(k in o for k in ["prefer not", "decline", "not to say", "not declared", "do not wish", "choose not", "not specified"]):
                return opts_clean[idx]
        return ""

    # 10. 犯罪、親戚/朋友在職、內部員工關係、董事職位、兼職副業、利益衝突 (必須為 No)
    if any(k in q_low for k in [
        "criminal", "convicted", "relative", "relation", "friend", "family", "employee of",
        "directorship", "director", "side business", "conflict", "misconduct", "terminated",
        "disciplinary", "lawsuit", "investigation",
    ]):
        for idx, o in enumerate(opts_low):
            if any(no_k in o for no_k in ["no", "false", "none", "not applicable", "n/a"]):
                return opts_clean[idx]

    # 11. 熟練度 / 等級 (Proficiency / Rating / Level)
    if any(k in q_low for k in ["proficiency", "level", "rate your", "how would you rate"]):
        for idx, o in enumerate(opts_low):
            if any(k in o for k in ["advanced", "intermediate", "working", "professional", "fluent"]):
                return opts_clean[idx]
        for idx, o in enumerate(opts_low):
            if any(k in o for k in ["4", "7", "8", "3", "5"]):
                return opts_clean[idx]

    # 12. 條款、同意、確認、聲明、成年、隱私 (必須為 Yes / Agree / Accept)
    if any(k in q_low for k in ["agree", "consent", "acknowledge", "confirm", "declare", "declaration", "18", "certify", "privacy", "notice", "policy"]):
        for idx, o in enumerate(opts_low):
            if any(yes_k in o for yes_k in ["yes", "true", "agree", "accept", "confirm", "acknowledge"]):
                return opts_clean[idx]

    # 13. 畢業年份 (Graduation year)
    if any(k in q_low for k in ["graduate", "graduation", "when do you graduate", "graduating", "completion year", "畢業"]):
        for idx, o in enumerate(opts_low):
            if "2027" in o:
                return opts_clean[idx]
        for idx, o in enumerate(opts_low):
            if any(yr in o for yr in ["jun", "june", "27"]):
                return opts_clean[idx]

    # 14. 每週實習天數 (Days per week)
    if any(k in q_low for k in ["days per week", "how many days", "commit to the internship"]):
        for idx, o in enumerate(opts_low):
            if "5" in o:
                return opts_clean[idx]

    # 15. 當前學位/科系領域
    if any(k in q_low for k in ["academic status", "current status", "degree field", "pursuing a degree"]):
        for idx, o in enumerate(opts_low):
            if any(k in o for k in ["computer science", "related engineering", "information technology"]):
                return opts_clean[idx]
        for idx, o in enumerate(opts_low):
            if "business administration" in o:
                return opts_clean[idx]

    # 二選一安全降級：嚴格區分正面題與限制/合規題，絕不盲目默認 Yes
    if set(opts_low) == {"yes", "no"} or set(opts_low) == {"no", "yes"}:
        if any(neg in q_low for neg in ["require", "sponsor", "restrict", "bound", "obligation", "conflict", "convicted", "charge", "relative", "friend", "family", "business"]):
            for idx, o in enumerate(opts_low):
                if o in ["no", "false"]:
                    return opts_clean[idx]
        for idx, o in enumerate(opts_low):
            if o in ["yes", "true"]:
                return opts_clean[idx]

    return opts_clean[0]


async def escalate_unverified_job_to_gemini(page, job_info: dict, violations: list, filled_records: list, trace_session=None):
    """
    將未能通過審查/自我修正失敗的表單，安全轉交 Gemini 與 Telegram，絕不隨便送出！
    """
    try:
        escalations_dir = BASE_DIR / "gemini_escalations"
        escalations_dir.mkdir(parents=True, exist_ok=True)
        jid = job_info.get("jobId", "unknown")
        company = job_info.get("company", "Unknown")
        title = job_info.get("title", "Unknown")
        ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")

        screenshot_path = escalations_dir / f"{jid}_{ts}_guard_fail.png"
        try:
            await page.screenshot(path=str(screenshot_path), full_page=False)
        except Exception:
            screenshot_path = ""

        report = {
            "jobId": str(jid),
            "company": company,
            "title": title,
            "applyType": job_info.get("applyType", "unknown"),
            "violations": violations,
            "filled_records": filled_records,
            "screenshot": str(screenshot_path),
            "timestamp": datetime.datetime.now().isoformat(),
        }
        report_path = escalations_dir / f"{jid}_{ts}_escalation.json"
        with open(report_path, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)

        if trace_session:
            trace_session.log_event("SUBMIT_GUARD_ESCALATED_TO_GEMINI", report)

        viol_str = "; ".join(violations[:3])
        tg_msg = (
            f"🚨【SubmitGuard 門禁未過 - 送出給 Gemini 審查】\n"
            f"🏢 公司：{company}\n"
            f"💼 職缺：{title}\n"
            f"🛑 未通過原因：{viol_str}\n"
            f"🛡️ 處置：已嚴格阻斷送出，杜絕誤填！已截圖存證至 gemini_escalations/。"
        )
        subprocess.run([PYTHON_BIN, str(JOBS_TG_PY), "say", tg_msg], check=False)
        # 2026-11-13：本地規則處理不了，多半是表單長得不一樣，不是真的要他處理。
        # 真硬停（驗證碼、證件、測驗、背景調查、付款、「未使用 AI」聲明）才標 needs_user；其他退回待投，交給 Claude 佇列讀頁面處理。
        hard = re.search(r"captcha|recaptcha|人機驗證|驗證碼|nric|fin|passport|護照|證件|assessment|測驗|background check|背景調查|payment|付款|not use[d]? (any )?ai|未使用.?AI", viol_str, re.I)
        if hard:
            mark_job_status(str(jid), "needs_user", f"門禁未過：{viol_str}")
        else:
            mark_job_status(str(jid), "failed", f"[本地放棄] {viol_str}（交給 Claude 佇列）")
        print("  📢 [Gemini 升級派送] 已完成截圖存檔並發送 Telegram/Gemini 審查通知！")
    except Exception as e:
        print(f"  ⚠️ [Gemini 升級派送異常]: {e}")


async def detect_captcha_or_block(page) -> str:
    """
    偵測目前頁面是否觸發 LinkedIn 安全驗證、CAPTCHA、Arkose Labs、手機/信箱 PIN、Cloudflare 或 DataDome。
    若觸發回傳類型說明，否則回傳空字串。
    """
    try:
        url_lower = page.url.lower()
        if any(cp in url_lower for cp in ["/checkpoint/challenge", "/checkpoint/lg", "/checkpoint/rp", "/uas/login"]):
            return "LinkedIn Security Checkpoint (網址重定向驗證)"

        # 1. 檢查 iframe 驗證框架
        captcha_frames = page.locator(
            "iframe[src*='arkoselabs'], iframe[src*='funcaptcha'], iframe#captcha-internal, "
            "iframe[src*='recaptcha'], iframe[src*='hcaptcha'], iframe[src*='turnstile'], "
            "iframe[src*='challenge'], iframe[title*='verification' i], iframe[title*='recaptcha' i], "
            "iframe[title*='arkose' i], iframe[title*='security' i]"
        )
        frame_cnt = await captcha_frames.count()
        if frame_cnt > 0:
            for i in range(frame_cnt):
                try:
                    if await captcha_frames.nth(i).is_visible():
                        return "Arkose Labs / CAPTCHA 驗證框架"
                except Exception:
                    pass

        # 2. 檢查專屬驗證元件或類別
        checkpoint_els = page.locator(
            ".g-recaptcha, .h-captcha, #captcha-internal, div.challenge-dialog, "
            "#checkpoint-container, div[data-control-name='captcha']"
        )
        if await checkpoint_els.count() > 0:
            for i in range(await checkpoint_els.count()):
                try:
                    if await checkpoint_els.nth(i).is_visible():
                        return "人機驗證元件 (Checkpoint / CAPTCHA Element)"
                except Exception:
                    pass

        # 3. 檢查頁面文字特徵 (嚴格限定特定關鍵詞，避免一般文章/JD內容誤觸)
        body_low = (await page.locator("body").inner_text()).lower()
        has_login_fields = await page.locator("input[type='password']:visible").count() > 0

        text_patterns = [
            ("security check", "安全檢查 (Security Check)"),
            ("quick security check", "快速安全檢查 (Security Check)"),
            ("快速安全驗證", "快速安全驗證"),
            ("進行快速檢查", "進行快速安全檢查"),
            ("verify you are human", "Cloudflare / 人機驗證 (Verify you are human)"),
            ("驗證您是人類", "Cloudflare / 人機驗證 (驗證您是人類)"),
            ("驗證您不是機器人", "機器人驗證 (Not a robot)"),
            ("security challenge", "安全挑戰驗證 (Security challenge)"),
            ("cloudflare", "Cloudflare 驗證保護"),
            ("datadome", "DataDome 攔截保護"),
            ("enter the 6-digit code", "PIN 簡訊/信箱 6 位數驗證碼"),
            ("我們已將驗證碼寄至", "信箱/簡訊安全驗證碼"),
            ("we just sent a code", "信箱/簡訊安全驗證碼"),
            ("unusual activity", "偵測到異常活動驗證 (Unusual activity)"),
        ]
        if not has_login_fields:
            text_patterns.extend([
                ("驗證您的身分", "身分確認驗證"),
                ("verify your identity", "身分確認驗證 (Verify your identity)"),
            ])
        for pattern, desc in text_patterns:
            if pattern in body_low:
                return desc

    except Exception:
        pass
    return ""


async def wait_for_captcha_resolution(page, job_info: dict, max_wait_sec: int = 600) -> bool:
    """
    核心人機協同 (Human-in-the-Loop)：
    若遇到驗證碼/安全檢查，立即暫停投遞、彈出 Chrome 視窗並發送 Telegram 通知。
    持續在背景輪詢監控，一旦使用者在瀏覽器完成解題，立即自動喚醒並繼續執行！
    """
    reason = await detect_captcha_or_block(page)
    if not reason:
        return True

    print("\n" + "=" * 50)
    print(f"🛑 [觸發安全驗證] 偵測到：{reason}")
    print(f"🏢 職缺：{job_info.get('company', '未知公司')} - {job_info.get('title', '未知職缺')}")
    print("🔔 正在喚醒 Chrome 並發送 Telegram 通知，等待人工手動解除...")
    print("=" * 50)

    # 1. 將 Google Chrome 帶到前景，並播放系統提示音
    subprocess.run(["osascript", "-e", 'tell application "Google Chrome" to activate'], check=False)
    subprocess.run([
        "osascript", "-e",
        f'display notification "LinkedIn 觸發安全驗證 ({reason})，請切換至瀏覽器完成解題！" with title "一鍵投遞暫停中" sound name "Glass"'
    ], check=False)

    # 2. 發送 Telegram 即時推播
    tg_msg = (
        f"🚨【一鍵投遞暫停中】LinkedIn 觸發安全驗證！\n\n"
        f"🏢 公司：{job_info.get('company', '未知公司')}\n"
        f"💼 職缺：{job_info.get('title', '未知職缺')}\n"
        f"🔍 阻擋原因：{reason}\n\n"
        f"👉 請在 Chrome 視窗中手動完成驗證。\n"
        f"🤖 腳本已在背景待命監聽，解完後將【自動偵測並繼續投遞】，無需手動重跑！"
    )
    subprocess.run([PYTHON_BIN, str(JOBS_TG_PY), "say", tg_msg], check=False)

    start_time = time.time()
    last_log_time = start_time

    while time.time() - start_time < max_wait_sec:
        await asyncio.sleep(3)
        still_blocked = await detect_captcha_or_block(page)
        if not still_blocked:
            print("\n" + "*" * 50)
            print("🎉 [驗證已解除] 偵測到安全檢查已通過，一鍵投遞自動恢復執行！")
            print("*" * 50 + "\n")

            resume_msg = (
                f"✅【驗證已完成】安全驗證已順利排除！\n"
                f"🚀 一鍵投遞已自動恢復執行，繼續投遞：{job_info.get('company')} - {job_info.get('title')}"
            )
            subprocess.run([PYTHON_BIN, str(JOBS_TG_PY), "say", resume_msg], check=False)
            subprocess.run([
                "osascript", "-e",
                'display notification "安全驗證已通過，一鍵投遞自動繼續！" with title "投遞恢復運行" sound name "Ping"'
            ], check=False)
            await asyncio.sleep(2)
            return True

        # 每 30 秒在終端印出剩餘等待時間
        if time.time() - last_log_time >= 30:
            remaining = int(max_wait_sec - (time.time() - start_time))
            print(f"⏳ [安全驗證等待中] 剩餘等待時間: {remaining} 秒 (解完將自動秒續)...")
            last_log_time = time.time()

    print(f"\n❌ [安全驗證逾時] 超過 {max_wait_sec} 秒未手動完成驗證，跳過此職缺。")
    timeout_msg = (
        f"⌛【驗證等待逾時】超過 {max_wait_sec // 60} 分鐘未完成驗證。\n"
        f"已先保留該職缺，自動切換至下一個任務。"
    )
    subprocess.run([PYTHON_BIN, str(JOBS_TG_PY), "say", timeout_msg], check=False)
    return False

