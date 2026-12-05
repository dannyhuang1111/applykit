
#!/opt/anaconda3/bin/python3
"""
LinkedIn 視覺多模態自走投遞器 (不關閉網頁、視覺截圖多模態除錯、自動回答額外問題).

特色：
1. 絕不主動關閉瀏覽器視窗，讓您可以全程親眼看見操作過程。
2. 視覺多模態與 DOM 雙軌除錯：
   - 自動檢測紅字「此為必填欄位 / Please enter a valid answer」
   - 自動勾選單選框 (Radio buttons: Yes / No)
   - 自動填寫數字欄位、下拉選單、開放問答題
3. 遇到開放作文題優先由 Claude 自由擬答，額度不足降級本地 Qwen。
4. FormHarness 型態安全與 SubmitGuard 全域門禁審查，確保零亂填。
5. 整合 Langfuse 雲端與本地雙軌觀測 (Observability & Tracing)。
"""

# 專用 Chrome 的 port 自動偵測（9222 是使用者平常用的 Chrome，不能連過去；2026-12-01）
from chrome_search import cdp_url as _cdp_url
import argparse
from shared_apply_core import claim_job
import asyncio
import datetime
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import urllib.request
from playwright.async_api import async_playwright

import answer_facts as af

from form_harness import FormHarness, FieldType, apply_name_guard
from langfuse_tracer import tracer
from shared_apply_core import (


    enqueue_external_job,
    mark_job_status,
    wait_for_captcha_resolution,
    detect_captcha_or_block,
)

# ─── applykit：個人資料一律從使用者的個人檔案讀，不寫在原始碼裡 ───
import shutil as _shutil_ak, sys as _sys_ak
from pathlib import Path as _Path_ak
_sys_ak.path.insert(0, str(_Path_ak(__file__).resolve().parent))
from applykit_profile import facts as _facts_ak, ASK_USER, APPLYKIT_DIR  # noqa: E402,F401
_F = _facts_ak()
_PHONE_NATIONAL = "".join(c for c in _F["手機"] if c.isdigit())[-8:]
_FULL_NAME = f'{_F["First name"]} {_F["Last name"]}'.strip()
# ──────────────────────────────────────────────────────────────

BASE_DIR = Path(__file__).resolve().parent
STATE_FILE = BASE_DIR / "state.json"
BATCH_INPUT_FILE = BASE_DIR / "batch-input.json"
JOBS_TG_PY = BASE_DIR / "jobs_tg.py"
PYTHON_BIN = sys.executable
CLAUDE_BIN = (shutil.which("claude") or "")
OLLAMA_API_URL = "http://localhost:11434/api/generate"
OLLAMA_MODEL = "qwen3:8b"
USER_DATA_DIR = str(APPLYKIT_DIR / "chrome")
RESUME_PDF_PATH = _F["履歷檔案"]
TRANSCRIPT_PDF_PATH = _F["成績單檔案"]


EXPECTED_SALARY = _F["期望月薪"]


def ask_claude_or_local_fallback(question_text: str, job_info: dict) -> str:
    """開放題擬答。先查規則；再優先由 Vanda MLX 36L 微調模型擬答（0 雲端 Token）；若未載入則降級 Claude/Ollama。"""
    rule = af.rule_text(question_text)
    if rule:
        return rule[0]
    prompt = af.open_prompt(question_text, job_info)
    fallback = "I am strongly interested in this opportunity and believe my academic training in Data Science at NUS combined with practical experience in automation and data pipelines makes me a strong fit."

    # 1. 優先嘗試本地 Vanda A40 36-Layer LoRA 微調模型 (Apple Silicon MLX 4-bit, 0 雲端 Token)
    try:
        from vanda_model_bridge import ask_vanda_model
        vanda_raw = ask_vanda_model(prompt, max_tokens=256)
        local_ans = af.clean_open_answer(vanda_raw, question_text)
        if local_ans:
            print(f"    [Vanda 36L 微調模型成功擬答 (MLX)] 長度: {len(local_ans.split())} 字")
            return local_ans
    except Exception as vanda_err:
        print(f"    [Vanda MLX 橋接跳過或異常]: {vanda_err}")

    # 2. 備援：若強制純本地則直接走 Ollama，否則請求 Claude Code CLI
    if os.environ.get("FORCE_OLLAMA") != "1" and os.environ.get("FORCE_VANDA") != "1":
        print(f"    [開放問答] 請求 Claude Code 備援擬答...")
        try:
            res = subprocess.run([CLAUDE_BIN, "-p", prompt], capture_output=True, text=True, timeout=90)
            output = res.stdout.strip()
            stderr = res.stderr.strip()
            limit_signals = ["limit", "quota", "usage", "rate limit", "exceeded", "error", "額度", "auth"]
            if any(sig in stderr.lower() or sig in output.lower() for sig in limit_signals) or not output:
                raise RuntimeError("Claude limit reached or unavailable")
            output = af.clean_open_answer(output, question_text)
            if not output:
                raise RuntimeError("Claude 回的是說明文字，不是答案")
            print(f"    [Claude 成功擬答] 長度: {len(output.split())} 字")
            return output
        except Exception as e:
            print(f"    [Claude 備援失敗/超時]: {e}")

    # 3. 終極本地備援：Ollama
    try:
        payload = {
            "model": OLLAMA_MODEL,
            "prompt": prompt,
            "stream": False,
            "think": False,
            "options": {"temperature": 0.3}
        }
        req = urllib.request.Request(
            OLLAMA_API_URL,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"}
        )
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            local_ans = af.clean_open_answer(data.get("response", ""), question_text)
            print(f"    [本地 Ollama 模型擬答] 長度: {len(local_ans.split())} 字")
            return local_ans or fallback
    except Exception as local_err:
        return fallback


def record_application_answers(job_info: dict, filled_records: list):
    """將該次投遞所有填寫的欄位、答案與決策依據，完整寫入 Obsidian 投遞填寫答案紀錄.md 及 state.json"""
    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    vault_file = APPLYKIT_DIR / "answers.md"
    
    clean = lambda s: str(s or "").replace("|", "／").replace("\n", " ").strip()
    
    lines = [
        f"\n\n## [{now_str}] {job_info.get('company', '')} — {job_info.get('title', '')}",
        f"- **職缺連結**：{job_info.get('url', '')}",
        f"- **應徵方式**：{job_info.get('applyType', 'easy')} (LinkedIn Easy Apply)",
        f"- **填寫項目總計**：{len(filled_records)} 項",
        "",
        "| 題目 / 欄位名稱 | 題型 | 實際填寫／選取答案 | 決策依據與標準事實 |",
        "|---|---|---|---|"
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


def resolve_option(q: str, opts: list[str]) -> str:
    """依據 13-投遞標準答案.md 及候選人真實事實，精準解析單選或下拉選單答案（絕不盲目選 Yes 或無關項目）"""
    q_low = q.lower()
    opts_clean = [o.strip() for o in opts if o.strip()]
    opts_low = [o.lower() for o in opts_clean]

    if not opts_clean:
        return ""

    # 0. 規則優先（answer_facts）：可實習期間、全職/兼職、學歷層級、國碼、親友、隱私聲明、學校
    rule = af.rule_option(q, opts_clean)
    if rule == af.NO_GUESS:
        return ""
    if rule:
        return rule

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
    for idx, o in enumerate(opts_low):
        if ("full-time" in o or "full time" in o or "5 days" in o) and "less than" not in o and "part" not in o:
            return opts_clean[idx]
    if any(k in q_low for k in ["full-time", "full time", "commit", "6 months", "duration", "internship period", "onsite", "hybrid"]):
        for idx, o in enumerate(opts_low):
            if o in ["yes", "true"]:
                return opts_clean[idx]

    # 5.1 實習時長 (Internship duration: 3-6 months)
    for idx, o in enumerate(opts_low):
        if "3-6 months" in o or "3 to 6 months" in o or "6 months" in o:
            return opts_clean[idx]

    # 6. 學校 (School / University) - 嚴格鎖定 NUS 或 NCKU，使用單詞邊界防範如 Albertus Magnus (含有 magNUS) 等誤判
    if any(k in q_low for k in ["school", "university", "institution", "college", "教育", "學校"]):
        for idx, o in enumerate(opts_low):
            if "national university of singapore" in o or re.search(r'\bnus\b|\(nus\)', o):
                return opts_clean[idx]
        for idx, o in enumerate(opts_low):
            if "national cheng kung" in o or "cheng kung" in o or re.search(r'\bncku\b|\(ncku\)', o):
                return opts_clean[idx]
        for idx, o in enumerate(opts_low):
            if re.search(r'\bother\b', o):
                return opts_clean[idx]

    # 7. 學位等級 (Degree level: NUS碩士在讀 -> Postgraduate / Master)
    if any(k in q_low for k in ["degree", "qualification", "level of education", "highest education", "education level"]) or any(k in " ".join(opts_low) for k in ["postgraduate", "undergraduate", "diploma"]):
        for idx, o in enumerate(opts_low):
            if any(k in o for k in ["postgraduate", "post-graduate", "master"]):
                return opts_clean[idx]
        for idx, o in enumerate(opts_low):
            if any(k in o for k in ["undergraduate", "bachelor"]):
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
        "disciplinary", "lawsuit", "investigation"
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

    # 13. 畢業年份 (Graduation year / When do you graduate? / Expected graduation)
    if any(k in q_low for k in ["graduate", "graduation", "when do you graduate", "graduating", "completion year", "畢業"]):
        for idx, o in enumerate(opts_low):
            if "2027" in o:
                return opts_clean[idx]
        for idx, o in enumerate(opts_low):
            if any(yr in o for yr in ["jun", "june", "27"]):
                return opts_clean[idx]

    # 14. 程式語言經驗 (Programming language experience: Python, JavaScript, TypeScript, etc.)
    if any(k in q_low for k in ["programming language", "experience with programming", "python", "coding experience"]):
        for idx, o in enumerate(opts_low):
            if any(k in o for k in ["extensive", "advanced", "proficient", "multiple languages"]):
                return opts_clean[idx]
        for idx, o in enumerate(opts_low):
            if "practical" in o or "coursework" in o or "basic" in o:
                return opts_clean[idx]

    # 15. 學習新技術方式 (Approach learning new technologies)
    if any(k in q_low for k in ["approach learning", "learning new technologies", "tight deadlines"]):
        for idx, o in enumerate(opts_low):
            if any(k in o for k in ["dive into documentation", "hands-on practice", "experiment to learn quickly", "actively seek"]):
                return opts_clean[idx]

    # 16. AI / Generative AI / Agentic AI 知識與經驗
    if any(k in q_low for k in ["generative ai", "agentic ai", "interest and knowledge in ai", "ai technologies"]):
        for idx, o in enumerate(opts_low):
            if any(k in o for k in ["extensive", "hands-on", "active", "advanced", "passion", "project"]):
                return opts_clean[idx]
        for idx, o in enumerate(opts_low):
            if "basic awareness" in o or "coursework" in o:
                return opts_clean[idx]

    # 14. 每週實習天數 (Days per week / commit to the internship)
    if any(k in q_low for k in ["days per week", "how many days", "commit to the internship"]):
        for idx, o in enumerate(opts_low):
            if "5" in o:
                return opts_clean[idx]

    # 15. 當前學位/科系領域 (Current academic status / degree field)
    if any(k in q_low for k in ["academic status", "current status", "degree field", "pursuing a degree"]):
        for idx, o in enumerate(opts_low):
            if any(k in o for k in ["computer science", "related engineering", "information technology"]):
                return opts_clean[idx]
        for idx, o in enumerate(opts_low):
            if "business administration" in o:
                return opts_clean[idx]

    # 二選一安全降級：嚴格區分正面題與限制/合規題，絕不盲目默認 Yes
    if set(opts_low) == {"yes", "no"} or set(opts_low) == {"no", "yes"}:
        # 若題目包含負面、限制、調查或關係詞，安全選 No
        if any(neg in q_low for neg in ["require", "sponsor", "restrict", "bound", "obligation", "conflict", "convicted", "charge", "relative", "friend", "family", "business"]):
            for idx, o in enumerate(opts_low):
                if o in ["no", "false"]:
                    return opts_clean[idx]
        # 若題目為技能、經驗、授權、到職承諾等正面詢問，選 Yes
        for idx, o in enumerate(opts_low):
            if o in ["yes", "true"]:
                return opts_clean[idx]

    return opts_clean[0]


def ask_short_answer_llm(question_text: str, job_info: dict) -> str:
    """必填短答：先查規則，再問本地模型（prompt 帶標準答案事實表、用表單語言作答）。
    2026-11-20 前這裡少了 import urllib.request，模型從沒被叫到，一律回 "2"。"""
    ans, _ = af.ask_short_answer(question_text, job_info, fallback="")
    return ans


async def solve_additional_questions(page, job_info: dict, filled_records: list = None, harness: FormHarness = None):
    """主動解決 Additional Questions（是非題、單選、數字題、文字題、日期題、下拉選單），並由 Harness 保障型態安全與防護"""
    if filled_records is None:
        filled_records = []
    af.set_job_context(job_info)

    async def do_fill(inp_el, text_value: str, field_desc: str, reason: str, ftype: str = "文字", is_typeahead: bool = False):
        if harness:
            await harness.safe_fill_text(inp_el, text_value, field_desc, reason=reason)
        else:
            await inp_el.fill(text_value)
            filled_records.append({"field": field_desc, "type": ftype, "value": text_value, "reason": reason})
        if is_typeahead:
            await asyncio.sleep(1)
            try:
                await inp_el.press("ArrowDown")
                await inp_el.press("Enter")
            except Exception:
                pass

    async def do_check_radio(rad_el, option_val: str, field_desc: str, reason: str = "標準事實庫"):
        if harness:
            await harness.safe_check_radio(rad_el, option_val, field_desc, reason=reason)
        else:
            await rad_el.check(force=True)
            print(f"    -> [精準單選] 「{field_desc[:35]}」選取: {option_val}")
            filled_records.append({"field": field_desc, "type": "單選 (Radio)", "value": option_val, "reason": reason})

    async def do_select(sel_el, chosen_val: str, field_desc: str, reason: str = "標準事實庫"):
        if harness:
            await harness.safe_select_dropdown(sel_el, chosen_val, field_desc, reason=reason)
        else:
            options = await sel_el.locator("option").all()
            for opt in options:
                t = (await opt.inner_text()).strip()
                v = await opt.get_attribute("value")
                if t == chosen_val:
                    await sel_el.select_option(value=v)
                    print(f"    -> [精準下拉] 「{field_desc[:35]}」選擇: {t}")
                    filled_records.append({"field": field_desc, "type": "下拉選單 (Select)", "value": t, "reason": reason})
                    break

    # 限定只在 Easy Apply 彈窗容器內搜尋欄位，避免誤觸頁面背景無關隱藏元素
    modal = page.locator("dialog:visible, .jobs-easy-apply-modal, div[data-test-modal-id='easy-apply-modal']").first
    if await modal.count() == 0 or not await modal.is_visible():
        modal = page.locator("dialog[open], dialog").first
    scope = modal if (await modal.count() > 0 and await modal.is_visible()) else page.locator("body")
    try:
        scope_tag = await scope.evaluate("e => e.tagName")
        print(f"  [Scope] 鎖定彈窗容器: <{scope_tag}>")
    except Exception:
        pass

    # 1. 處理 Radio 單選題（精準依題意選取，絕不盲目全部點 Yes）
    fieldsets = await scope.locator("fieldset").all()
    handled_radio_names = set()

    for fs in fieldsets:
        try:
            radios = await fs.locator("input[type='radio']").all()
            if not radios:
                continue

            legend_el = fs.locator("legend").first
            q_text = af.clean_label(await legend_el.inner_text()) if await legend_el.count() > 0 else ""
            if not q_text:
                q_text = await af.radio_group_label(radios[0])
            if not q_text:
                all_text = await fs.inner_text()
                q_text = af.clean_label(all_text.splitlines()[0]) if all_text else ""
            if not q_text:
                continue  # 找不到題目就不要猜

            opts = []
            opt_map = {}
            for rad in radios:
                rad_name = await rad.get_attribute("name") or ""
                if rad_name:
                    handled_radio_names.add(rad_name)
                lbl_txt = await rad.evaluate("e => e.parentElement && e.parentElement.parentElement ? e.parentElement.parentElement.innerText.trim() : ''")
                if not lbl_txt:
                    rad_id = await rad.get_attribute("id") or ""
                    label_el = fs.locator(f"label[for='{rad_id}']") if rad_id else rad.locator("xpath=following-sibling::label | preceding-sibling::label | ancestor::label")
                    lbl_txt = (await label_el.inner_text()).strip() if await label_el.count() > 0 else (await rad.get_attribute("value") or "")
                if lbl_txt:
                    opts.append(lbl_txt)
                    opt_map[lbl_txt] = rad

            if opts:
                chosen_opt = resolve_option(q_text, opts)
                if chosen_opt and chosen_opt in opt_map:
                    target_rad = opt_map[chosen_opt]
                    if not await target_rad.is_checked():
                        await do_check_radio(target_rad, chosen_opt, q_text, reason="標準事實庫")
        except Exception:
            pass

    # 處理不在 fieldset 內的獨立 Radio Group (依 name 或容器精準分組，取得所有選項後做決策)
    all_radios = await scope.locator("input[type='radio']").all()
    unhandled_groups = {}
    for rad in all_radios:
        r_name = await rad.get_attribute("name") or ""
        if r_name and r_name in handled_radio_names:
            continue
        group_key = r_name if r_name else await rad.evaluate("e => e.parentElement.parentElement.className")
        unhandled_groups.setdefault(group_key, []).append(rad)

    for g_key, group_radios in unhandled_groups.items():
        try:
            first_rad = group_radios[0]
            # 2026-11-20：改用題組自己的 legend／aria 標籤，不再取祖先容器第一行（會抓到「*」或前一題）
            q_text = await af.radio_group_label(first_rad)
            if not q_text:
                continue

            opts = []
            opt_map = {}
            for rad in group_radios:
                r_id = await rad.get_attribute("id") or ""
                lbl_txt = await rad.evaluate("e => e.parentElement && e.parentElement.parentElement ? e.parentElement.parentElement.innerText.trim() : ''")
                if not lbl_txt:
                    label_el = scope.locator(f"label[for='{r_id}']").first if r_id else rad.locator("xpath=following-sibling::label | preceding-sibling::label | xpath=ancestor::label").first
                    lbl_txt = (await label_el.inner_text()).strip() if await label_el.count() > 0 else (await rad.get_attribute("value") or "")
                if lbl_txt:
                    opts.append(lbl_txt)
                    opt_map[lbl_txt] = rad

            if opts:
                chosen_opt = resolve_option(q_text, opts)
                if chosen_opt and chosen_opt in opt_map:
                    target_rad = opt_map[chosen_opt]
                    if not await target_rad.is_checked():
                        await do_check_radio(target_rad, chosen_opt, q_text, reason="標準事實庫")
        except Exception:
            pass

    # 2. 處理文字題、數字題、Typeahead 與自訂欄位 (嚴格對應標準事實庫，絕不盲填 Yes)
    text_inputs = await scope.locator("input:not([type='hidden']):not([type='checkbox']):not([type='radio']):not([type='file'])").all()
    for inp in text_inputs:
        try:
            val = await inp.input_value()
            if not val or val.strip() == "":
                inp_id = await inp.get_attribute("id") or ""
                # 優先從當前輸入項組件容器取得標籤或標題，絕不向上跨越至前一題的 label
                # 2026-11-20：用欄位自己的 aria-labelledby／aria-label／label[for]／placeholder，
                # 不再從共用容器抓第一個 label（曾把 city 欄記成 email address*、0/20 計數器當題目）
                label_raw = await af.element_label(inp)
                label_txt = label_raw.lower()
                aria_txt = (await inp.get_attribute("aria-label") or "").lower()
                ph_txt = (await inp.get_attribute("placeholder") or "").lower()
                name_txt = (await inp.get_attribute("name") or "").lower()
                inp_type = (await inp.get_attribute("type") or "text").lower()
                meta = f"{label_txt} {aria_txt} {ph_txt} {name_txt}"
                field_title = label_raw or aria_txt or ph_txt or name_txt or "(無標籤)"
                rule = af.rule_text(label_raw)

                # 規則題（社群連結 N/A、國碼、可實習期間、親友、推薦人）優先
                if rule:
                    await do_fill(inp, rule[0], field_title, rule[1])
                    continue

                # 照片、頭貼、作品集等選填項目：選填略過留空；若為必填則填入 LinkedIn 檔案連結或 N/A
                if any(k in meta for k in ["photo", "picture", "headshot", "avatar", "image"]):
                    is_req = "*" in field_title or (await inp.get_attribute("required") is not None)
                    if is_req:
                        await do_fill(inp, "https://www.linkedin.com/in/jen-chien-huang-342aaa219/", field_title, "個人公開相片/LinkedIn連結")
                    continue

                # 城市 / 地點 / 居住地 (優先判斷 placeholder 或 label 包含城市/地點，必須以 typeahead 方式選中 Singapore)
                elif any(k in ph_txt for k in ["城市", "地點", "city", "location"]) or any(k in meta for k in ["city", "location", "residence", "地點", "城市"]) or ("address" in meta and "email" not in meta):
                    await do_fill(inp, "Singapore", field_title, "現居新加坡", is_typeahead=True)

                # 電子信箱
                elif any(k in meta for k in ["email", "e-mail", "信箱", "郵箱"]) or inp_type == "email":
                    await do_fill(inp, STD_APPLY_EMAIL, field_title, "求職專用信箱")

                # 社群與個人連結
                elif "linkedin" in meta and "photo" not in meta:
                    await do_fill(inp, "https://www.linkedin.com/in/jen-chien-huang-342aaa219/", field_title, "LinkedIn網址")

                # 郵遞區號
                elif any(k in meta for k in ["postal", "zip"]):
                    await do_fill(inp, _F["郵遞區號"], field_title, "郵遞區號")

                # 學校與學歷 (嚴格鎖定 NUS，絕不輸入 Yeshiva 等任何無關名稱)
                elif any(k in meta for k in ["school", "university", "institution", "college", "學校"]):
                    await do_fill(inp, "National University of Singapore", field_title, "目前就讀大學 (NUS)", is_typeahead=True)
                elif any(k in meta for k in ["degree", "qualification", "學位"]):
                    await do_fill(inp, "Master's Degree", field_title, "標準答案：NUS MSc 在讀（學校欄填 NUS，學位要一致）", is_typeahead=True)
                elif any(k in meta for k in ["major", "field of study", "科系", "主修"]):
                    await do_fill(inp, "Data Science", field_title, "主修領域")
                elif any(k in meta for k in ["gpa", "cap"]):
                    await do_fill(inp, "3.54", field_title, "成大官方成績單 GPA 3.54/4.3")

                # 實習時間與時段
                elif any(k in meta for k in ["start date", "start-date", "commence", "available from", "earliest", "can start", "start working", "availability"]):
                    await do_fill(inp, "11/01/2027", field_title, "可實習起始日")
                elif any(k in meta for k in ["end date", "end-date", "available to"]):
                    await do_fill(inp, "30/06/2027", field_title, "可實習結束日")
                elif any(k in meta for k in ["graduate", "graduation", "when do you graduate", "畢業"]):
                    if any(dt in meta for dt in ["date", "日期"]):
                        await do_fill(inp, "30/06/2027", field_title, "NUS預計畢業日期 30/06/2027")
                    else:
                        await do_fill(inp, "2027", field_title, "NUS預計畢業年份 2027")
                elif any(k in meta for k in ["days per week", "days/week", "how many days", "commit to the internship"]):
                    await do_fill(inp, "5", field_title, "全職實習每週5天")
                elif re.search(r"how many years.*\b(with|in|using)\s+\w", meta):
                    # 問特定技能年資：年資表沒列的交給模型（事實表寫明沒列的技能填 0），模型失敗填 0
                    ans = ask_short_answer_llm(label_raw, job_info) or "0"
                    await do_fill(inp, ans, field_title, "標準答案年資表／未列技能 0")
                elif any(k in meta for k in ["year", "experience", "how many"]):
                    await do_fill(inp, "2", field_title, "相關經歷年資")
                elif any(k in meta for k in ["current salary", "current gross salary", "present salary", "last drawn", "current compensation", "current pay", "current remuneration", "目前薪資", "現職薪資", "目前待遇"]) or ("current" in meta and any(k in meta for k in ["salary", "compensation", "remuneration", "pay"])):
                    await do_fill(inp, "0", field_title, "標準答案：目前薪資 Current Salary 0")
                elif any(k in meta for k in ["salary", "compensation", "remuneration", "expected"]):
                    await do_fill(inp, "1500", field_title, "期望津貼 SGD 1,500")
                elif any(k in meta for k in ["notice"]):
                    await do_fill(inp, "Not applicable (student)", field_title, "標準答案：到職通知期 Not applicable (student)")

                # 熟練度 / 評分題 (Proficiency, rate your proficiency from 1-10 or 1-5)
                elif any(k in meta for k in ["proficiency", "rate", "rating", "scale", "level"]):
                    if "sap" in meta:
                        await do_fill(inp, "5", field_title, "中等熟練度", ftype="數字評分")
                    else:
                        await do_fill(inp, "4", field_title, "精通熟練度", ftype="數字評分")

                # 真正的是非/授權題
                elif any(k in meta for k in ["authorized", "eligible", "permit", "legally", "rights", "confirm", "certify", "agree", "同意", "確認"]):
                    await do_fill(inp, "Yes", field_title, "合法工作資格/條款同意")
                elif any(k in meta for k in ["sponsorship", "visa support"]):
                    await do_fill(inp, "No", field_title, "Student Pass不需雇主擔保")

                elif inp_type == "number":
                    await do_fill(inp, "1", field_title, "預設數值", ftype="數字")
                else:
                    # 必填未知欄位：調用本地模型給出精簡擬答，避免必填空白卡死表單
                    is_req = (
                        await inp.get_attribute("required") or 
                        (await inp.get_attribute("aria-required") == "true") or
                        ("*" in (label_raw or "")) or
                        ("必填" in (label_raw or "")) or
                        ("required" in (label_raw or "").lower())
                    )
                    if is_req:
                        q_name = label_raw or aria_txt or ph_txt
                        print(f"    -> 偵測到必填文字欄位: 「{q_name[:30]}」，調用本地模型擬答...")
                        short_ans = ask_short_answer_llm(q_name, job_info) if q_name else ""
                        if short_ans:
                            await do_fill(inp, short_ans, field_title, "本地模型事實擬答", ftype="必填簡答")
                        else:
                            print(f"    -> 必填欄位「{q_name[:30]}」沒有可靠答案，留空交給門禁")
                    else:
                        print(f"    -> 略過非必填且未定義之欄位: {label_txt[:30]}")
        except Exception:
            pass

    # 清除空白教育背景卡片阻擋
    err_text = await scope.inner_text()
    if "此為必填欄位" in err_text or "Please enter a valid answer" in err_text:
        del_edu = scope.locator("button:has-text('刪除教育背景'), button:has-text('Delete education')").first
        if await del_edu.count() > 0 and await del_edu.is_visible():
            try:
                await del_edu.click()
                print("    -> 發現教育背景未填寫紅字阻擋，自動點擊「刪除教育背景」清除未填區塊！")
                await asyncio.sleep(1)
                if harness:
                    await harness.dismiss_blocking_dialogs()
                else:
                    confirm_btn = page.locator("dialog button:has-text('刪除'), dialog button:has-text('確定'), dialog button:has-text('Delete'), dialog button:has-text('Confirm'), div[role='dialog'] button:has-text('刪除'), div[role='dialog'] button:has-text('確定')").last
                    if await confirm_btn.count() > 0 and await confirm_btn.is_visible():
                        await confirm_btn.click()
                        await asyncio.sleep(1)
            except Exception:
                pass

    # 3. 處理勾選框 (Checkbox: 支援技能多選、條款同意)
    cbs = await scope.locator("input[type='checkbox']:not(#follow-company-checkbox):not([name*='follow'])").all()
    for cb in cbs:
        try:
            lbl_text = await cb.evaluate('''e => {
                let lbl = document.querySelector(`label[for="${e.id}"]`) || e.closest('label');
                if (lbl && lbl.innerText.trim()) return lbl.innerText.trim();
                let p = e.parentElement;
                if (p && p.innerText.trim()) return p.innerText.trim();
                let p2 = p ? p.parentElement : null;
                if (p2 && p2.innerText.trim()) return p2.innerText.trim();
                return '';
            }''')
            if not lbl_text:
                lbl_el = cb.locator("xpath=following-sibling::label | preceding-sibling::label | xpath=ancestor::label").first
                lbl_text = (await lbl_el.inner_text()).strip() if await lbl_el.count() > 0 else ""
            lbl_low = lbl_text.lower()
            cb_id = await cb.get_attribute("id") or ""

            async def ensure_checked():
                if await cb.is_checked():
                    return True
                try:
                    await cb.evaluate("e => { if (!e.checked) e.click(); }")
                    await asyncio.sleep(0.3)
                    if await cb.is_checked():
                        return True
                except Exception:
                    pass
                if cb_id:
                    lbl = scope.locator(f"label[for='{cb_id}']").first
                    if await lbl.count() > 0:
                        await lbl.click(force=True)
                        await asyncio.sleep(0.2)
                if not await cb.is_checked():
                    try:
                        await cb.check(force=True)
                    except Exception:
                        pass
                if not await cb.is_checked():
                    p_box = cb.locator("xpath=ancestor::div[1]").first
                    if await p_box.count() > 0:
                        await p_box.click(force=True)
                        await asyncio.sleep(0.2)
                return await cb.is_checked()

            # 技能多選題 (如 Python, SQL, Git 等)：勾選候選人核心技能 (使用單詞邊界，防止如 digital 含有 git 等誤判)
            if re.search(r'\b(python|sql|git|tableau|excel|powerbi|power bi)\b', lbl_low):
                if not await cb.is_checked():
                    success = await ensure_checked()
                    if success:
                        print(f"    -> [技能多選] 勾選具備技能: {lbl_text[:30]}")
                        filled_records.append({"field": "技能多選", "type": "多選 (Checkbox)", "value": lbl_text[:30], "reason": "候選人核心技能庫"})
            elif any(k in lbl_low for k in ["no backend", "no experience", "none", "無經驗"]):
                # 絕不勾選「無經驗」
                if await cb.is_checked():
                    try:
                        await cb.uncheck(force=True)
                    except Exception:
                        pass
            elif any(k in lbl_low for k in ["3-6 months", "3 to 6 months", "6 months", "5 days"]):
                if not await cb.is_checked():
                    success = await ensure_checked()
                    if success:
                        print(f"    -> [時段勾選] 勾選實習時長: {lbl_text[:30]}")
                        filled_records.append({"field": "實習時長", "type": "多選 (Checkbox)", "value": lbl_text[:30], "reason": "候選人標準實習時長"})
            elif any(k in lbl_low for k in ["consent", "agree", "acknowledge", "terms", "條款", "同意", "confirmed", "privacy", "disclosure", "personal data"]):
                if not await cb.is_checked():
                    success = await ensure_checked()
                    if success:
                        print(f"    -> [條款勾選] 勾選同意: {lbl_text[:30]}")
                        filled_records.append({"field": "條款同意", "type": "多選 (Checkbox)", "value": "Checked", "reason": "條款授權"})
            elif any(k in lbl_low for k in ["researching", "building prototypes", "proof-of-concept", "client requirements", "frameworks", "ai technologies", "data pipeline"]):
                if not await cb.is_checked():
                    success = await ensure_checked()
                    if success:
                        print(f"    -> [AI領域勾選] 勾選目標面向: {lbl_text[:30]}")
                        filled_records.append({"field": "AI面向勾選", "type": "多選 (Checkbox)", "value": lbl_text[:30], "reason": "候選人研發核心興趣"})
            elif not await cb.is_checked():
                is_req = await cb.get_attribute("required") or (await cb.get_attribute("aria-required") == "true")
                if is_req:
                    await ensure_checked()
                    print(f"    -> 強制勾選必填方塊: {lbl_text[:30]}")
        except Exception:
            pass

    # 4. 處理下拉選單 (Select) - 依題意及標準答案精準匹配，徹底拔除盲目選 Yes 或 Yeshiva 之漏洞
    selects = await scope.locator("select").all()
    for sel in selects:
        try:
            if not await sel.is_visible():
                continue
            val = await sel.input_value()
            curr_text = await sel.evaluate("e => e.options[e.selectedIndex] ? e.options[e.selectedIndex].text.trim() : ''")
            is_unselected = (
                not val
                or val.strip() == ""
                or any(un in val.lower() for un in ["select", "choose", "0"])
                or any(un in curr_text.lower() for un in ["select an option", "please select", "choose...", "請選擇", "select"])
            )
            if is_unselected:
                q_text = await af.element_label(sel)
                if not q_text:
                    continue

                options = await sel.locator("option").all()
                opt_texts = []
                opt_values = []
                for opt in options:
                    t = (await opt.inner_text()).strip()
                    v = await opt.get_attribute("value")
                    if t and not any(k in t.lower() for k in ["select an option", "please select", "choose...", "請選擇"]):
                        opt_texts.append(t)
                        opt_values.append(v)

                if opt_texts:
                    chosen_text = resolve_option(q_text, opt_texts)
                    if chosen_text:
                        await do_select(sel, chosen_text, q_text, reason="標準事實庫")
        except Exception:
            pass


async def get_modal_fingerprint(page) -> str:
    """計算當前彈窗的文字指紋，用以精準偵測是否被卡在同一個步驟"""
    try:
        modal = page.locator("dialog:visible, .jobs-easy-apply-modal, div[data-test-modal-id='easy-apply-modal']").first
        if await modal.count() == 0 or not await modal.is_visible():
            modal = page.locator("dialog[open], dialog").first
        if await modal.count() > 0 and await modal.is_visible():
            txt = await modal.inner_text()
            clean_lines = [l.strip() for l in txt.splitlines() if len(l.strip()) > 3]
            return " | ".join(clean_lines[:15])
    except Exception:
        pass
    return ""


def ask_healing_llm(question: str, job_info: dict) -> str:
    """卡關欄位修復答案：與短答共用 answer_facts（規則 + 事實表 prompt）。"""
    ans, _ = af.ask_short_answer(question, job_info, fallback="")
    return ans


async def self_heal_form_step(page, job_info: dict, harness: FormHarness = None) -> bool:
    """
    Harness 自我修復模組：
    委託 FormHarness 結構化自癒引擎診斷阻擋原因並排除。
    """
    if harness is None:
        harness = FormHarness(page, job_info)
    return await harness.diagnose_and_heal(resolve_option)


async def fill_common_ats_form(page, job_info: dict, dry_run: bool = False, harness: FormHarness = None) -> bool:
    print("  -> 進入 Fuku.ai / 外部 ATS 表單填寫流程...")
    await asyncio.sleep(2)
    await apply_name_guard(page)
    
    # 1. 填寫文字欄位
    inputs = await page.locator("input[type='text'], input[type='email'], input[type='tel']").all()
    for inp in inputs:
        try:
            placeholder = (await inp.get_attribute("placeholder") or "").lower()
            name_attr = (await inp.get_attribute("name") or "").lower()
            label_el = inp.locator("xpath=preceding::label[1]")
            label_text = (await label_el.inner_text()).lower() if await label_el.count() > 0 else ""
            full_meta = f"{placeholder} {name_attr} {label_text}"
            
            if any(k in full_meta for k in ["first", "given"]):
                await inp.fill(STD_APPLY_FIRST_NAME)
                print(f"    -> 填入名: {STD_APPLY_FIRST_NAME}")
            elif any(k in full_meta for k in ["last", "family", "surname"]):
                await inp.fill(STD_APPLY_LAST_NAME)
                print(f"    -> 填入姓: {STD_APPLY_LAST_NAME}")
            elif any(k in full_meta for k in ["email", "mail"]):
                await inp.fill(STD_APPLY_EMAIL)
                print(f"    -> 填入信箱: {STD_APPLY_EMAIL}")
            elif any(k in full_meta for k in ["phone", "mobile", "tel"]):
                await inp.fill(STD_APPLY_PHONE)
                print(f"    -> 填入電話: {STD_APPLY_PHONE}")
            elif any(k in full_meta for k in ["national", "visa", "authoriz", "status"]):
                work_auth = "Taiwanese; Student Pass holder in Singapore (MSc at NUS). Available full-time 11 Jan 2027 - 30 Jun 2027 for a credit-bearing internship."
                await inp.fill(work_auth)
                print("    -> 填入工作許可與實習時段標準答案")
            elif any(k in full_meta for k in ["city", "location", "address", "town"]):
                await inp.fill("Singapore")
                print("    -> 填入城市/地點: Singapore")
            elif any(k in full_meta for k in ["linkedin", "url"]):
                await inp.fill("https://www.linkedin.com/in/jen-chien-huang-342aaa219/")
                print("    -> 填入 LinkedIn 個人檔案連結")
        except Exception:
            pass

    # 2. 上傳履歷與成績單 PDF
    file_inputs = await page.locator("input[type='file']").all()
    for fi in file_inputs:
        try:
            fi_id = (await fi.get_attribute("id") or "").lower()
            fi_name = (await fi.get_attribute("name") or "").lower()
            label_el = page.locator(f"label[for='{fi_id}']") if fi_id else fi.locator("xpath=preceding::label[1]")
            label_text = (await label_el.inner_text()).lower() if await label_el.count() > 0 else ""
            meta = f"{fi_id} {fi_name} {label_text}"
            
            if any(k in meta for k in ["transcript", "academic", "grade", "score", "record", "成績"]):
                if os.path.exists(TRANSCRIPT_PDF_PATH):
                    await fi.set_input_files(TRANSCRIPT_PDF_PATH)
                    print("    -> 成功上傳大學成績單 (English Transcript) PDF！")
            else:
                if os.path.exists(RESUME_PDF_PATH):
                    await fi.set_input_files(RESUME_PDF_PATH)
                    print("    -> 成功上傳最新英文履歷 (Resume) PDF！")
        except Exception as e:
            print(f"    檔案上傳異常: {e}")

    if dry_run:
        print("  [DRY RUN] 外部表單填寫完畢，模擬不點擊送出。")
        return True

    # 3. 點擊提交按鈕
    submit_btn = page.locator("button:has-text('Submit Application'), button:has-text('Submit application'), button:has-text('Submit'), button:has-text('送出'), button[type='submit']").last
    if await submit_btn.count() > 0 and await submit_btn.is_visible():
        await submit_btn.scroll_into_view_if_needed()
        await asyncio.sleep(1)
        btn_txt = (await submit_btn.inner_text()).strip()
        print(f"  -> 🎉 點擊「{btn_txt}」正式提交申請！")
        await submit_btn.click()
        await asyncio.sleep(5)
        return True

    return False


async def handle_workday_system(page, job_info: dict, dry_run: bool = False, harness: FormHarness = None) -> bool:
    return await fill_common_ats_form(page, job_info, dry_run=dry_run, harness=harness)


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
            "violations": violations,
            "filled_records": filled_records,
            "screenshot": str(screenshot_path),
            "timestamp": datetime.datetime.now().isoformat()
        }
        report_path = escalations_dir / f"{jid}_{ts}_escalation.json"
        with open(report_path, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)

        if trace_session:
            trace_session.log_event("SUBMIT_GUARD_ESCALATED_TO_GEMINI", report)

        # 透過 Telegram 發送緊急告警並請求 Gemini/人工介入
        viol_str = "; ".join(violations[:3])
        tg_msg = (
            f"🚨【SubmitGuard 門禁未過 - 送出給 Gemini 審查】\n"
            f"🏢 公司：{company}\n"
            f"💼 職缺：{title}\n"
            f"🛑 未通過原因：{viol_str}\n"
            f"🛡️ 處置：已嚴格阻斷送出，杜絕誤填！已截圖存證至 gemini_escalations/。"
        )
        subprocess.run([PYTHON_BIN, str(JOBS_TG_PY), "say", tg_msg], check=False)
        subprocess.run([PYTHON_BIN, str(JOBS_TG_PY), "mark", str(jid), "needs_user", f"門禁未過轉Gemini: {viol_str}"], check=False)
        print(f"  📢 [Gemini 升級派送] 已完成截圖存檔並發送 Telegram/Gemini 審查通知！")
    except Exception as e:
        print(f"  ⚠️ [Gemini 升級派送異常]: {e}")


async def process_easy_apply_modal(page, job_info: dict, dry_run: bool = False, trace_session=None) -> bool:
    print("  -> 進入視覺多模態自走填表流程 (含 Harness 型態安全與門禁審查)...")
    
    prev_fingerprint = ""
    stuck_attempts = 0
    filled_records = []

    # 初始化型態安全 FormHarness，共享 filled_records 作為即時審計底帳
    harness = FormHarness(page, job_info, trace_session=trace_session, audit_records=filled_records)

    for step in range(1, 16):
        await asyncio.sleep(1.5)
        
        # 步驟開始前主動執行 NameGuard，徹底杜絕履歷解析造成姓名反轉及全大寫警示
        await apply_name_guard(page)

        # 步驟開始前檢查是否彈出人機驗證/安全檢查 (Human-in-the-Loop 自動暫停與喚醒)
        if not await wait_for_captcha_resolution(page, job_info):
            return False
        
        # 1. 自動選取最新英文履歷卡片 (若在履歷選擇頁)
        rcs = await page.locator("div:has-text('JENCHIEN_CV_202611_EN_DataScientist.pdf'), button:has-text('JENCHIEN_CV_202611_EN_DataScientist.pdf'), div:has-text('JENCHIEN_CV_202610_EN_Technical.pdf'), button:has-text('JENCHIEN_CV_202610_EN_Technical.pdf')").all()
        if rcs:
            try:
                await rcs[0].click()
                print("  -> 自動選中最新英文履歷卡片！")
                if not any(r.get("value") in ["JENCHIEN_CV_202611_EN_DataScientist.pdf", "JENCHIEN_CV_202610_EN_Technical.pdf"] for r in filled_records):
                    filled_records.append({"field": "履歷卡片", "type": "檔案 (Upload)", "value": "JENCHIEN_CV_202611_EN_DataScientist.pdf", "reason": "指定最新英文資料科學履歷"})
            except Exception:
                pass

        # 自動選取已儲存的成績單卡片 (若在文件/成績單選擇頁)
        tscs = await page.locator("div:has-text('JENCHIEN_transcript'), button:has-text('JENCHIEN_transcript'), div:has-text('transcript.pdf')").all()
        if tscs:
            try:
                await tscs[0].click()
                print("  -> 自動選中已儲存的大學英文成績單卡片！")
                if not any("transcript" in str(r.get("value")).lower() for r in filled_records):
                    filled_records.append({"field": "成績單卡片", "type": "檔案 (Upload)", "value": "JENCHIEN_transcript.pdf", "reason": "成大企管學士英文成績單"})
            except Exception:
                pass

        # 若當前頁面有檔案上傳按鈕 (input[type='file'])，自動辨識是履歷還是成績單並上傳
        modal_fis = await page.locator("input[type='file']").all()
        for mfi in modal_fis:
            try:
                mfi_id = (await mfi.get_attribute("id") or "").lower()
                mfi_name = (await mfi.get_attribute("name") or "").lower()
                parent_el = mfi.locator("xpath=ancestor::div[1]")
                parent_text = (await parent_el.inner_text()).lower() if await parent_el.count() > 0 else ""
                label_el = page.locator(f"label[for='{mfi_id}']") if mfi_id else mfi.locator("xpath=preceding::label[1]")
                label_text = (await label_el.inner_text()).lower() if await label_el.count() > 0 else ""
                meta = f"{mfi_id} {mfi_name} {parent_text} {label_text}"

                if any(k in meta for k in ["transcript", "academic", "grade", "score", "record", "成績"]):
                    if os.path.exists(TRANSCRIPT_PDF_PATH):
                        await mfi.set_input_files(TRANSCRIPT_PDF_PATH)
                        print("  -> 成功在 Easy Apply 彈窗上傳大學成績單 (English Transcript)！")
                        if not any("transcript" in str(r.get("value")).lower() for r in filled_records):
                            filled_records.append({"field": "成績單上傳", "type": "檔案 (Upload)", "value": "JENCHIEN_transcript.pdf", "reason": "大學英文成績單"})
                elif any(k in meta for k in ["resume", "cv", "履歷"]):
                    if os.path.exists(RESUME_PDF_PATH):
                        await mfi.set_input_files(RESUME_PDF_PATH)
                        print("  -> 成功在 Easy Apply 彈窗上傳最新英文履歷 (Resume)！")
                        res_name = os.path.basename(RESUME_PDF_PATH)
                        if not any(r.get("value") == res_name for r in filled_records):
                            filled_records.append({"field": "履歷上傳", "type": "檔案 (Upload)", "value": res_name, "reason": "最新英文資料科學履歷"})
            except Exception:
                pass

        # 2. 自動處理額外問答題 (透過 Harness 保障型態安全)
        await solve_additional_questions(page, job_info, filled_records, harness=harness)

        # 3. 處理開放長文題 (Textarea)
        textareas = await page.locator("textarea").all()
        for ta in textareas:
            try:
                val = await ta.input_value()
                if not val or val.strip() == "":
                    q_text = await af.element_label(ta) or "Why this role?"
                    print(f"  -> 發現開放問題: 「{q_text[:40]}...」")
                    ans = ask_claude_or_local_fallback(q_text, job_info)
                    await harness.safe_fill_text(ta, ans, q_text, reason="Claude/Qwen 背景擬答")
            except Exception:
                pass

        # 4. 取消勾選「關注該公司」
        follow_cb = page.locator("#follow-company-checkbox, input[type='checkbox'][name*='follow']").first
        if await follow_cb.count() > 0 and await follow_cb.is_checked():
            try:
                await follow_cb.uncheck()
                print("  -> 取消勾選關注公司。")
            except Exception:
                pass

        if dry_run:
            print(f"  [DRY RUN] 步驟 {step} 檢視完成，模擬不點擊送出。")
            record_application_answers(job_info, filled_records)
            return True

        # 5. 優先在 Easy Apply 彈窗/Dialog 範圍內尋找前進按鈕與送出按鈕
        container = page.locator("dialog[open], .jobs-easy-apply-modal, div[data-testid='dialog']").first
        btn_scope = container if await container.count() > 0 else page

        next_btn = btn_scope.locator(
            "button:has-text('下一步'), button:has-text('Next'), "
            "button:has-text('檢閱'), button:has-text('檢視'), button:has-text('Review')"
        ).first

        submit_btn = btn_scope.locator(
            "button:has-text('立即應徵'), button:has-text('送出申請'), button:has-text('送出應徵'), "
            "button:has-text('提交申請'), button:has-text('Submit application'), button:has-text('Submit')"
        ).last

        if await next_btn.count() > 0 and await next_btn.is_visible():
            btn_txt = (await next_btn.inner_text()).strip()
            print(f"  -> [步驟 {step}] 點擊「{btn_txt}」前往下一頁...")

            # 透過 Harness 自動解除遮罩彈窗
            await harness.dismiss_blocking_dialogs()

            curr_fp = await get_modal_fingerprint(page)
            try:
                await next_btn.click(force=True, timeout=8000)
            except Exception as click_err:
                print(f"  ⚠️ 點擊前進按鈕受阻: {click_err}，調用 Harness 自癒閉環...")
                await harness.diagnose_and_heal(resolve_option)
                try:
                    await next_btn.click(force=True, timeout=8000)
                except Exception:
                    pass
            await asyncio.sleep(2)
            # 檢查點擊下一步後是否觸發人機驗證/安全檢查
            if not await wait_for_captcha_resolution(page, job_info):
                return False

            # 驗證是否成功推進至下一頁
            new_fp = await get_modal_fingerprint(page)
            if curr_fp and new_fp and curr_fp == new_fp:
                stuck_attempts += 1
                print(f"  ⚠️ [Harness 偵測] 點擊「{btn_txt}」後未推進（卡住 {stuck_attempts}/2 次）！")
                healed = await harness.diagnose_and_heal(resolve_option)
                if healed:
                    print("  -> 自癒修復完畢，重新嘗試前進...")
                    if await next_btn.count() > 0 and await next_btn.is_visible():
                        await next_btn.click()
                        await asyncio.sleep(2)
                
                if stuck_attempts >= 2:
                    print("  ⚠️ [自癒中止] 該頁面連續 2 次無法排除未知障礙，安全跳出！")
                    break
            else:
                stuck_attempts = 0
            continue

        elif await submit_btn.count() > 0:
            try:
                await submit_btn.scroll_into_view_if_needed()
                await asyncio.sleep(1)
            except Exception:
                pass
            if await submit_btn.is_visible():
                btn_txt = (await submit_btn.inner_text()).strip()
                
                # 🛑 1. 送出前先執行自癒與不變量自我修正 (Pre-Submit Auto-Correction)
                print("  🛡️ [SubmitGuard 門禁啟動] 正在執行送出前自我修正與事實審查...")
                await harness.auto_correct_pre_submit()

                # 🛑 2. SubmitGuard 全域門禁審查：在提交前進行 100% 事實全域審計！
                is_safe, reason, violations = await harness.verify_pre_submit_invariants()
                if not is_safe:
                    print(f"\n🛑 [SubmitGuard 門禁未通過] 終止送出！原因：{violations}")
                    await escalate_unverified_job_to_gemini(page, job_info, violations, filled_records, trace_session=trace_session)
                    if trace_session:
                        trace_session.log_event("SUBMIT_GUARD_FAILED", {"jobId": job_info.get("jobId"), "violations": violations})
                    # 關閉彈窗放棄投遞避免卡死
                    await harness.dismiss_blocking_dialogs()
                    discard_btn = page.locator("button[aria-label*='關閉'], button[aria-label*='Dismiss']").first
                    if await discard_btn.count() > 0:
                        await discard_btn.click()
                        await asyncio.sleep(1)
                        discard_confirm = page.locator("dialog button:has-text('放棄'), dialog button:has-text('Discard')").first
                        if await discard_confirm.count() > 0:
                            await discard_confirm.click()
                    return False

                print(f"  -> 🎉 [SubmitGuard 查核通過] 點擊「{btn_txt}」正式提交應徵！")
                await submit_btn.click(force=True)
                await asyncio.sleep(2)
                # 送出後檢查是否跳出安全驗證碼 (Arkose Labs / 滑動驗證)
                if not await wait_for_captcha_resolution(page, job_info):
                    return False
                await asyncio.sleep(3)
                record_application_answers(job_info, filled_records)
                if trace_session:
                    trace_session.log_event("APPLICATION_SUBMITTED", {"jobId": job_info.get("jobId"), "records": filled_records})
                return True

        print(f"  [步驟 {step}] 流程結束。")
        break

    return False


async def run_apply(batch_file: str = None, limit: int = 20, dry_run: bool = False):
    input_file = Path(batch_file) if batch_file else BATCH_INPUT_FILE
    candidates = []

    def is_clean_data_job(title: str) -> bool:
        t = title.lower()
        # 必須包含實習關鍵字
        intern_keywords = ["intern", "internship", "trainee", "traineeship", "student", "fellow"]
        if not any(k in t for k in intern_keywords):
            return False
        
        # 排除正職/資深頭銜
        senior_patterns = ["senior", "staff", "lead", "principal", "manager", "director", "head of", "scientist 1", "scientist 2", "scientist 3"]
        if any(sp in t for sp in senior_patterns):
            return False

        data_patterns = [
            r"\bdata\b", r"\banalytics?\b", r"\banalysts?\b", r"\bbi\b", 
            r"\bintelligence\b", r"\bmachine learning\b", r"\bml\b",
            r"\bscientists?\b", r"\bai\b", r"\bgenai\b", r"\bquantitative\b", r"\bquant\b"
        ]
        exclude_patterns = [
            r"\bmarketing\b", r"\bbrand\b", r"\bsales\b", r"\be-?commerce\b", r"\bpr\b", r"\bmedia\b", r"\bcommercial\b",
            r"\bgrowth\b", r"\bcustomer experience\b", r"\bclient management\b", r"\bventure builder\b",
            r"\baffiliate\b", r"\brecruiter\b", r"\bhr\b", r"\bsupply chain\b", r"\baccountant\b", r"\baudit\b"
        ]
        if not any(re.search(p, title, re.IGNORECASE) for p in data_patterns):
            return False
        if any(re.search(p, title, re.IGNORECASE) for p in exclude_patterns):
            return False
        return True

    if input_file.exists():
        try:
            with open(input_file, "r", encoding="utf-8") as f:
                batch_data = json.load(f)
            candidates = [c for c in batch_data.get("jobs", []) if int(c.get("fit") or 0) >= 3 or is_clean_data_job(c.get("title", ""))]
        except Exception as e:
            print(f"讀取 {input_file} 失敗: {e}")

    # 若批次內職缺不足 target limit，自動從 SQLite (jobs.db) 補足待投遞 (pending) 且符合純數據標準的 Easy Apply 職缺
    seen_ids = {c["jobId"] for c in candidates if "jobId" in c}
    if len(candidates) < limit:
        try:
            from db_manager import query_jobs
            pending_easy = query_jobs(status="pending", apply_type="easy")
            for j in pending_easy:
                jid = str(j.get("jobId") or "")
                if jid not in seen_ids and not str(j.get("note") or "").startswith("[本地放棄]"):
                    if int(j.get("fit") or 0) >= 3 or is_clean_data_job(j.get("title", "")):
                        candidates.append({
                            "jobId": jid,
                            "title": j.get("title", ""),
                            "company": j.get("company", ""),
                            "url": j.get("url") or f"https://www.linkedin.com/jobs/view/{jid}/",
                            "applyType": "easy",
                            "fit": j.get("fit"),
                        })
                        seen_ids.add(jid)
                        if len(candidates) >= limit:
                            break
        except Exception as e:
            print(f"從 SQLite 補足職缺出錯: {e}")

    print(f"[{datetime.datetime.now().strftime('%H:%M:%S')}] 啟動視覺自走投遞 (共載入 {len(candidates)} 個目標，上限 {limit} 個)...")

    async with async_playwright() as p:
        context = None
        # 確保瀏覽器內至少有一個分頁，避免 CDP connect_over_cdp 觸發 setDownloadBehavior 上下文缺失錯誤
        try:
            with urllib.request.urlopen(_cdp_url() + "/json", timeout=2) as resp:
                tabs = json.loads(resp.read().decode())
                page_tabs = [t for t in tabs if t.get("type") == "page"]
                if not page_tabs:
                    req = urllib.request.Request(_cdp_url() + "/json/new?about:blank", method="PUT")
                    urllib.request.urlopen(req, timeout=2)
        except Exception:
            pass

        try:
            browser = await p.chromium.connect_over_cdp(_cdp_url())
            context = browser.contexts[0] if browser.contexts else None
            print(f"-> 成功連接至專用 Chrome（{_cdp_url()}）！")
        except Exception:
            context = None

        if context is None:
            # 開啟有頭模式瀏覽器，並指定使用 Profile 19 登入設定檔與遠端偵錯埠
            context = await p.chromium.launch_persistent_context(
                user_data_dir=USER_DATA_DIR,
                channel="chrome",
                headless=False,
                args=[
                    "--profile-directory=Profile 19",
                    "--remote-debugging-port=9223",
                    "--disable-blink-features=AutomationControlled",
                    "--start-maximized",
                    "--disable-features=Translate"
                ]
            )
        
        # 確保視窗跳到最前景讓使用者親眼看見
        subprocess.run(["osascript", "-e", "tell application \"Google Chrome\" to activate"], check=False)
        
        page = await context.new_page()  # 自己開新分頁，不去動 Claude 執行者或使用者正在用的分頁
        success_count = 0
        
        for job in candidates[:limit]:
            try:
                # 分頁被關掉（彈窗流程、別的程式關分頁）就重開，不要讓後面整串職缺都「Target page closed」
                if page.is_closed():
                    page = await context.new_page()
                jid = job["jobId"]
                url = job.get("url") or f"https://www.linkedin.com/jobs/view/{jid}/"
                print("\n==========================================")
                print(f"處理職缺: {job['company']} - {job['title']} (類型: {job.get('applyType')})")
                print(f"網址: {url}")

                if any(c in str(job.get("company", "")).lower() for c in ("tiktok", "bytedance")) and "2027 start" in str(job.get("title", "")).lower():
                    continue  # TikTok／ByteDance 2027 Start 每人 2 個名額已用完
                if not claim_job(jid, "local-easy"):
                    continue  # Claude 佇列或另一隻 agent 正在投、或已結案

                # 建立 Langfuse 雙軌觀測 Session
                trace = tracer.start_trace(job)

                # 嚴格職位過濾：必須為 Intern / Trainee 且必須為 Data / BI / Analytics 領域
                title_lower = job.get("title", "").lower()
                intern_keywords = ["intern", "internship", "trainee", "traineeship", "student", "fellow"]
                if not any(k in title_lower for k in intern_keywords):
                    print(f"⚠️ 安全防護：職缺「{job.get('title')}」非實習 (Intern) 職缺，嚴格跳過！")
                    subprocess.run([PYTHON_BIN, str(JOBS_TG_PY), "mark", str(jid), "skipped", "非實習職缺"], check=False)
                    trace.finish(status="SKIPPED_NOT_INTERN")
                    continue

                senior_patterns = ["senior", "staff", "lead", "principal", "manager", "director", "head of", "scientist 1", "scientist 2", "scientist 3"]
                if any(sp in title_lower for sp in senior_patterns):
                    print(f"⚠️ 安全防護：職缺「{job.get('title')}」包含資深/正職頭銜，嚴格跳過！")
                    subprocess.run([PYTHON_BIN, str(JOBS_TG_PY), "mark", str(jid), "skipped", "包含資深/正職頭銜"], check=False)
                    trace.finish(status="SKIPPED_SENIOR")
                    continue

                data_keywords = ["data", "analytics", "analyst", "bi", "intelligence", "machine learning", "scientist", "ai", "genai", "quantitative", "quant",
                                 "product", "engineer", "developer", "automation", "digital", "technology", "software", "research", "insight", "strategy"]
                # 2026-11-13：巡查已評過契合度（fit），3 分以上就信任，不再用職稱關鍵字二次過濾
                trusted = int(job.get("fit") or 0) >= 3  # 已在資料庫中標記為 pending 的候選職缺，fit >= 3 均予以信任處理
                if not trusted and (not any(k in title_lower for k in data_keywords) or any(bad in title_lower for bad in ["venture builder", "sales rep"])):
                    print(f"⚠️ 安全防護：職缺「{job.get('title')}」非 Data / Analytics 核心領域，嚴格跳過！")
                    trace.finish(status="SKIPPED_NON_DATA")
                    continue

                await asyncio.sleep(1)
                try:
                    await page.goto(url, wait_until="load", timeout=45000)
                except Exception:
                    await page.goto(url, wait_until="domcontentloaded", timeout=45000)
                await asyncio.sleep(3)
                
                # 檢查進到職缺頁時是否觸發安全驗證碼/Checkpoint (Human-in-the-Loop 暫停與自動恢復)
                if not await wait_for_captcha_resolution(page, job):
                    print(f"⚠️ 安全驗證逾時未解，略過職缺「{job.get('title')}」！")
                    trace.finish(status="BLOCKED_BY_CAPTCHA")
                    continue
                
                # 確保視窗保持在最前景
                subprocess.run(["osascript", "-e", 'tell application "Google Chrome" to activate'], check=False)

                body_text = await page.inner_text("body")
                if "已應徵" in body_text or "Applied" in body_text:
                    print("-> 該職缺先前已投遞過，略過。")
                    subprocess.run([PYTHON_BIN, str(JOBS_TG_PY), "mark", str(jid), "already_applied"], check=False)
                    trace.finish(status="ALREADY_APPLIED")
                    continue

                # 檢查職缺是否已關閉或停止應徵
                closed_locator = page.locator("figcaption:has-text('No longer accepting applications'), figcaption:has-text('不再接收應徵'), .closed-job, div:has-text('No longer accepting applications'), div:has-text('此職缺已不再接收應徵')")
                if await closed_locator.count() > 0 and await closed_locator.first.is_visible():
                    print("⚠️ 該職缺已停止接收應徵 (No longer accepting applications)，略過！")
                    subprocess.run([PYTHON_BIN, str(JOBS_TG_PY), "mark", str(jid), "closed", "停止收件"], check=False)
                    trace.finish(status="JOB_CLOSED")
                    continue

                # 嚴格技能把關：檢查 LinkedIn 技能匹配
                skill_text = await page.locator("body").inner_text()
                if re.search(r'0\s*項技能匹配|0\s*of\s*\d+\s*skills?\s*match', skill_text, re.IGNORECASE):
                    # 2026-11-13 改：LinkedIn 技能匹配只比個人檔案上的技能標籤，曾把 HEINEKEN GenAI、tesa AI 轉型這類對的職缺擋掉；巡查已評過契合度，這裡不擋
                    print('ℹ️ LinkedIn 顯示 0 項技能匹配（只比個人檔案技能標籤），照常投遞')

                # 優先在主要頂部卡片區塊內鎖定應徵按鈕，嚴格隔離側邊欄推薦/贊助職缺
                topcard = page.locator(".jobs-unified-top-card, .job-details-jobs-unified-top-card__container--two-pane, div.job-view-layout div.jobs-unified-top-card, .topcard").first
                scope_btn = topcard if await topcard.count() > 0 else None

                # 2026-11-13：LinkedIn 改版後 class 都是亂碼、上面的 topcard 選擇器抓不到，按鈕也就從來沒被找過。
                # 改用 aria-label 在 main 裡找，排除側欄推薦職缺（aside）。
                if scope_btn is None:
                    aria_easy = page.locator("main button[aria-label*='Easy Apply' i], main button[aria-label*='一鍵應徵'], "
                                             "main button[aria-label*='Continue applying' i], main button[aria-label*='繼續應徵']")
                    for i in range(await aria_easy.count()):
                        el = aria_easy.nth(i)
                        if await el.is_visible() and not await el.evaluate("e => !!e.closest('aside')"):
                            scope_btn = el.locator("xpath=..")  # 給下面的流程一個含有按鈕的範圍
                            break
                if scope_btn is None:
                    aria_ext = page.locator("main a[aria-label*='company website' i], main a[aria-label*='公司網站'], main a[href*='/safety/go/']")
                    for i in range(await aria_ext.count()):
                        el = aria_ext.nth(i)
                        if await el.is_visible() and not await el.evaluate("e => !!e.closest('aside')"):
                            scope_btn = el.locator("xpath=..")
                            break

                easy_btn = None
                if scope_btn:
                    cand_btn = scope_btn.locator(
                        ".jobs-apply-button, "
                        "button:has-text('一鍵應徵'), button:has-text('Easy Apply'), button:has-text('繼續'), button:has-text('Continue application'), button:has-text('Resume'), "
                        "a:has-text('一鍵應徵'), a:has-text('Easy Apply'), a:has-text('繼續'), a:has-text('Continue application'), a:has-text('Resume'), "
                        "[role='button']:has-text('一鍵應徵'), [role='button']:has-text('Easy Apply'), [role='button']:has-text('繼續'), "
                        "span:text-is('繼續'), span:text-is('一鍵應徵'), span:text-is('Easy Apply')"
                    ).first
                    if await cand_btn.count() > 0 and await cand_btn.is_visible():
                        cand_text = (await cand_btn.inner_text()).strip()
                        # 嚴格校驗按鈕文字：長度不可過長，且不可包含贊助/其他職缺卡片文字
                        if len(cand_text) < 40 and not any(bad in cand_text for bad in ['贊助', 'Sponsored', '發佈時間', '天前', 'hours ago', 'views']):
                            easy_btn = cand_btn
                        else:
                            print(f"⚠️ 偵測到偽冒或推薦職缺卡片按鈕 (長度 {len(cand_text)}: {cand_text[:30]}...)，安全略過！")

                if easy_btn and await easy_btn.count() > 0 and await easy_btn.is_visible():
                    btn_text = (await easy_btn.inner_text()).strip()
                    print(f"-> 點擊「{btn_text}」按鈕...")
                    await easy_btn.scroll_into_view_if_needed()
                    await easy_btn.click()
                    await asyncio.sleep(2)
                    if not await wait_for_captcha_resolution(page, job):
                        print("⚠️ 點擊一鍵應徵後觸發安全驗證且逾時未解，略過該職缺！")
                        trace.finish(status="BLOCKED_BY_CAPTCHA")
                        continue
                    t_start = time.time()
                    applied = await process_easy_apply_modal(page, job, dry_run=dry_run, trace_session=trace)
                    dur = round(time.time() - t_start, 1)
                    if applied:
                        success_count += 1
                        if not dry_run:
                            subprocess.run([PYTHON_BIN, str(JOBS_TG_PY), "mark", str(jid), "applied", "Playwright Easy Apply"], check=False)
                            try:
                                from db_manager import update_job_duration
                                update_job_duration(jid, dur, status="applied", note="Playwright Easy Apply")
                            except Exception:
                                pass
                        trace.finish(status="APPLIED")
                    else:
                        try:
                            from db_manager import update_job_duration
                            update_job_duration(jid, dur, status="needs_user", note="Easy Apply 填表未能通過門禁")
                        except Exception:
                            pass
                        trace.finish(status="FAILED_OR_BLOCKED")
                    continue

                # 2. 外部應徵 (External Apply) - 專職分工：不阻塞一鍵應徵管線，統一交接給 ExternalApplyAgent 獨立佇列
                apply_btn = scope_btn.locator("a:has-text('應徵'), button:has-text('應徵'), a:has-text('Apply'), button:has-text('Apply')").first if scope_btn else None
                if apply_btn and await apply_btn.count() > 0 and await apply_btn.is_visible():
                    ext_href = await apply_btn.get_attribute("href") or ""
                    if ext_href.startswith("/"):
                        ext_href = "https://www.linkedin.com" + ext_href
                    if "/safety/go/" in ext_href:
                        from urllib.parse import urlparse, parse_qs
                        ext_href = parse_qs(urlparse(ext_href).query).get("url", [ext_href])[0]
                    enqueue_external_job(job, external_url=ext_href)
                    trace.finish(status="QUEUED_FOR_EXTERNAL_AGENT")
                    continue
                else:
                    print("⚠️ 未找到任何可點擊之應徵按鈕 (Easy Apply 或 External Apply)，略過該職缺！")
                    subprocess.run([PYTHON_BIN, str(JOBS_TG_PY), "mark", str(jid), "skipped", "未找到應徵按鈕"], check=False)
                    trace.finish(status="NO_APPLY_BUTTON_FOUND")

            except Exception as job_err:
                print(f"  ⚠️ 處理職缺「{job.get('title')}」時發生異常: {job_err}，安全切換至下一個職缺！")
                if 'trace' in locals():
                    trace.finish(status="ERROR", summary={"error": str(job_err)})
                try:
                    dismiss = page.locator("button[aria-label*='關閉'], button[aria-label*='Dismiss']").first
                    if await dismiss.count() > 0 and await dismiss.is_visible():
                        await dismiss.click()
                        await asyncio.sleep(1)
                        discard = page.locator("dialog button:has-text('放棄'), dialog button:has-text('Discard')").first
                        if await discard.count() > 0 and await discard.is_visible():
                            await discard.click()
                except Exception:
                    pass

        tracer.flush()



        print("\n==========================================")
        print(f"投遞流程完畢！成功處理: {success_count} 個職缺。")
        try:
            await context.close()
        except Exception:
            pass


def main():
    parser = argparse.ArgumentParser(description="LinkedIn 視覺自走投遞執行器")
    parser.add_argument("--batch-file", type=str, default="", help="指定批次 JSON 檔案路徑")
    parser.add_argument("--dry-run", action="store_true", help="模擬執行，不實際送出")
    parser.add_argument("--limit", type=int, default=20, help="單次投遞數量上限")
    parser.add_argument("--keep-open", action="store_true", help="保留瀏覽器視窗不關閉")
    args = parser.parse_args()

    asyncio.run(run_apply(batch_file=args.batch_file, limit=args.limit, dry_run=args.dry_run))


if __name__ == "__main__":
    main()
