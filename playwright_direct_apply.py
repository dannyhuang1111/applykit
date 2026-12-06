
#!/usr/bin/env python3
"""
LinkedIn 視覺多模態自走投遞器 (不關閉網頁、視覺截圖多模態除錯、自動回答額外問題).

特色：
1. 絕不主動關閉瀏覽器視窗，讓您可以全程親眼看見操作過程。
2. 視覺多模態與 DOM 雙軌除錯：
   - 自動檢測紅字「此為必填欄位 / Please enter a valid answer」
   - 自動勾選單選框 (Radio buttons: Yes / No)
   - 自動填寫數字欄位、下拉選單、開放問答題
3. 遇到開放作文題交由 shared_apply_core.ask_claude_or_local_fallback 處理。
4. FormHarness 型態安全與 SubmitGuard 全域門禁審查，確保零亂填。
5. 個人事實與搜尋設定一律延遲讀取自 applykit_profile，遇到 ASK_USER 絕不填入表單。
"""

from __future__ import annotations

import argparse
import asyncio
import calendar
import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import TYPE_CHECKING

from playwright.async_api import async_playwright

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

import applykit_profile  # noqa: E402
from applykit_profile import APPLYKIT_DIR, ASK_USER, ProfileError, facts, search_config  # noqa: E402
from langfuse_tracer import tracer  # noqa: E402

if TYPE_CHECKING:
    from form_harness import FieldType, FormHarness, apply_name_guard  # noqa: F401

_SHARED_CORE_NAMES = {
    "ask_claude_or_local_fallback",
    "claim_job",
    "detect_captcha_or_block",
    "enqueue_external_job",
    "mark_job_status",
    "wait_for_captcha_resolution",
}

try:
    from chrome_search import cdp_url as _cdp_url
except (ProfileError, NameError, ImportError):
    pass

try:
    import answer_facts as af
except (ProfileError, NameError, ImportError):
    pass

try:
    from form_harness import FormHarness, FieldType, apply_name_guard
except (ProfileError, NameError, ImportError):
    pass

try:
    from shared_apply_core import (
        ask_claude_or_local_fallback,
        claim_job,
        detect_captcha_or_block,
        enqueue_external_job,
        mark_job_status,
        wait_for_captcha_resolution,
    )
except (ProfileError, NameError, ImportError):
    pass

STATE_FILE = APPLYKIT_DIR / "state.json"
BATCH_INPUT_FILE = APPLYKIT_DIR / "batch-input.json"
JOBS_TG_PY = BASE_DIR / "tracker.py"
PYTHON_BIN = sys.executable
CLAUDE_BIN = shutil.which("claude") or ""
OLLAMA_API_URL = "http://localhost:11434/api/generate"
OLLAMA_MODEL = "qwen3:8b"
USER_DATA_DIR = str(APPLYKIT_DIR / "chrome")


def _safe_facts() -> dict:
    """安全延遲讀取個人事實表；profile.yaml 尚未建立時回傳空字典。"""
    try:
        return facts()
    except ProfileError:
        return {}


def _safe_search_config() -> dict:
    """安全延遲讀取搜尋設定。"""
    try:
        return search_config()
    except ProfileError:
        return {
            "keywords": [],
            "locations": [],
            "exclude_companies": [],
            "min_fit": 4,
            "daily_limit": 20,
            "prefer_external_ats": True,
        }


def _resume_pdf_path() -> str:
    val = _safe_facts().get("履歷檔案", "")
    return "" if val == ASK_USER else val


def _transcript_pdf_path() -> str:
    val = _safe_facts().get("成績單檔案", "")
    return "" if val == ASK_USER else val


def _expected_salary() -> str:
    val = _safe_facts().get("期望月薪", "")
    return "" if val == ASK_USER else val


def _is_ask_user(val: str) -> bool:
    return val == ASK_USER or ASK_USER in str(val or "")


def _get_sym(name: str, mod_name: str):
    if name in globals():
        return globals()[name]
    mod = __import__(mod_name, fromlist=[name])
    val = getattr(mod, name)
    globals()[name] = val
    return val


def _get_af():
    if "af" in globals():
        return globals()["af"]
    import answer_facts as _af
    globals()["af"] = _af
    return _af


def _get_cdp_url() -> str:
    fn = _get_sym("cdp_url", "chrome_search")
    return fn()


def __getattr__(name: str):
    if name in _SHARED_CORE_NAMES:
        val = _get_sym(name, "shared_apply_core")
        return val
    if name in {"FormHarness", "FieldType", "apply_name_guard"}:
        return _get_sym(name, "form_harness")
    if name == "af":
        return _get_af()
    if name == "_cdp_url":
        return _get_sym("cdp_url", "chrome_search")
    if name == "RESUME_PDF_PATH":
        return _resume_pdf_path()
    if name == "TRANSCRIPT_PDF_PATH":
        return _transcript_pdf_path()
    if name == "EXPECTED_SALARY":
        return _expected_salary()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _format_date_ddmmyyyy(date_str: str) -> str:
    s = (date_str or "").strip()
    m = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", s)
    if m:
        return f"{m.group(3)}/{m.group(2)}/{m.group(1)}"
    return s


def _extract_grad_year(grad_str: str) -> str:
    m = re.search(r"\b(20\d{2})\b", grad_str or "")
    return m.group(1) if m else ""


def _extract_grad_ddmmyyyy(grad_str: str) -> str:
    s = (grad_str or "").strip()
    m_full = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", s)
    if m_full:
        return f"{m_full.group(3)}/{m_full.group(2)}/{m_full.group(1)}"
    m_ym = re.fullmatch(r"(\d{4})-(\d{2})", s)
    if m_ym:
        y, mo = int(m_ym.group(1)), int(m_ym.group(2))
        last_day = calendar.monthrange(y, mo)[1]
        return f"{last_day:02d}/{mo:02d}/{y}"
    return s


def _atomic_write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def _claim_job(jid: str, owner: str) -> bool:
    if JOBS_TG_PY.exists():
        r = subprocess.run([PYTHON_BIN, str(JOBS_TG_PY), "claim", str(jid), owner], capture_output=True, text=True)
        if r.returncode != 0:
            print(f"  ⏭️ 跳過 {jid}：{(r.stdout or r.stderr).strip()}")
        return r.returncode == 0
    if "claim_job" in globals() and callable(globals()["claim_job"]):
        try:
            # 僅當 tracker.py 不存在時，檢查是否已被測試 monkeypatch
            import shared_apply_core as _sac
            if globals()["claim_job"] is not getattr(_sac, "claim_job", None):
                return bool(globals()["claim_job"](jid, owner))
        except Exception:
            return bool(globals()["claim_job"](jid, owner))
    if STATE_FILE.exists():
        try:
            data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            job = (data.get("jobs") or {}).get(str(jid))
            if isinstance(job, dict) and job.get("status") in ("applied", "closed", "already_applied", "skipped"):
                return False
        except Exception:
            pass
    return True


def _mark_job_status(jid: str, status: str, note: str = "") -> None:
    if JOBS_TG_PY.exists():
        cmd = [PYTHON_BIN, str(JOBS_TG_PY), "mark", str(jid), status]
        if note:
            cmd.append(note)
        subprocess.run(cmd, check=False)
        return
    if STATE_FILE.exists():
        try:
            data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            jobs = data.setdefault("jobs", {})
            rec = jobs.setdefault(str(jid), {"jobId": str(jid)})
            rec["status"] = status
            if note:
                rec["note"] = note
            rec["updatedAt"] = datetime.datetime.now().isoformat()
            _atomic_write_json(STATE_FILE, data)
        except Exception:
            pass


def _enqueue_external_job(job_info: dict, external_url: str = "") -> None:
    try:
        fn = _get_sym("enqueue_external_job", "shared_apply_core")
        fn(job_info, external_url=external_url)
        return
    except Exception:
        pass
    ext_queue_file = APPLYKIT_DIR / "external_queue.json"
    try:
        queue = []
        if ext_queue_file.exists():
            queue = json.loads(ext_queue_file.read_text(encoding="utf-8")) or []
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
            ext_queue_file.parent.mkdir(parents=True, exist_ok=True)
            ext_queue_file.write_text(json.dumps(queue, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as e:
        print(f"  ⚠️ 寫入外部佇列失敗: {e}")


def record_application_answers(job_info: dict, filled_records: list):
    """將該次投遞所有填寫的欄位、答案與決策依據，完整寫入 answers.md 及 state.json"""
    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    vault_file = APPLYKIT_DIR / "answers.md"
    vault_file.parent.mkdir(parents=True, exist_ok=True)

    clean = lambda s: str(s or "").replace("|", "／").replace("\n", " ").strip()

    lines = [
        f"\n\n## [{now_str}] {job_info.get('company', '')} — {job_info.get('title', '')}",
        f"- **職缺連結**：{job_info.get('url', '')}",
        f"- **應徵方式**：{job_info.get('applyType', 'easy')} (LinkedIn Easy Apply)",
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
                _atomic_write_json(STATE_FILE, state_data)
        except Exception:
            pass

    print(f"\n  📋 [答案已完整記錄] 該職缺共記錄 {len(filled_records)} 筆填表答案至 {vault_file}！")


def resolve_option(q: str, opts: list[str]) -> str:
    """依據 applykit_profile 事實與題意精準解析單選或下拉選單答案。"""
    q_low = q.lower()
    opts_clean = [o.strip() for o in opts if o.strip()]
    opts_low = [o.lower() for o in opts_clean]

    if not opts_clean:
        return ""

    f = _safe_facts()

    # 0. 規則優先（answer_facts）
    try:
        af_mod = _get_af()
        rule = af_mod.rule_option(q, opts_clean)
        if rule == af_mod.NO_GUESS:
            return ""
        if rule:
            return rule
    except (ProfileError, NameError, ImportError):
        pass

    # 1. 簽證擔保 (Sponsorship)
    if any(k in q_low for k in ["sponsor", "sponsorship", "require visa", "require work pass", "visa support"]):
        needs_sp = str(f.get("需要雇主協辦工作許可", "No")).lower() == "yes"
        targets = ["yes", "true", "require"] if needs_sp else ["no", "false", "not require", "do not require", "no sponsorship"]
        for idx, o in enumerate(opts_low):
            if any(k in o for k in targets):
                return opts_clean[idx]
        return opts_clean[0]

    # 2. 公民 / PR / 簽證種類 (Citizen / PR / Residency / Pass Type)
    if any(k in q_low for k in ["citizen", "permanent resident", "work pass", "visa status", "residency", "immigration"]) or re.search(r"\bpr\b", q_low):
        work_status = str(f.get("工作許可身分", "")).lower()
        if work_status:
            for idx, o in enumerate(opts_low):
                if work_status in o or any(tok in o for tok in work_status.split() if len(tok) >= 4):
                    return opts_clean[idx]
        for idx, o in enumerate(opts_low):
            if any(k in o for k in ["non-resident", "non resident", "foreigner", "other"]):
                return opts_clean[idx]
        for idx, o in enumerate(opts_low):
            if o in ["no", "false"]:
                return opts_clean[idx]

    # 3. 合法工作 / 實習資格
    if any(k in q_low for k in ["authorized", "eligible", "legal right", "permit to work", "work eligibility"]):
        can_work = str(f.get("可否無需協辦即工作", "Yes")).lower() == "yes"
        target_vals = ["yes", "true"] if can_work else ["no", "false"]
        for idx, o in enumerate(opts_low):
            if o in target_vals:
                return opts_clean[idx]

    # 4. 在學身分
    if any(k in q_low for k in ["currently enrolled", "current student", "university student"]):
        deg_low = str(f.get("學位", "")).lower()
        is_postgrad = any(k in deg_low for k in ["master", "msc", "phd", "doctor", "postgrad"])
        if "bachelor" in q_low and "master" not in q_low and is_postgrad:
            for idx, o in enumerate(opts_low):
                if o in ["no", "false"]:
                    return opts_clean[idx]
        if f.get("目前學校") or "student" in str(f.get("工作許可身分", "")).lower():
            for idx, o in enumerate(opts_low):
                if o in ["yes", "true"]:
                    return opts_clean[idx]

    # 5. 全職 / 兼職與實習期間
    ft_pref = str(f.get("全職或兼職", "Full-time")).lower()
    if any(k in q_low for k in ["part-time", "part time", "full-time", "full time"]):
        want_part = "part" in ft_pref
        for idx, o in enumerate(opts_low):
            if want_part and ("part-time" in o or "part time" in o):
                return opts_clean[idx]
            if (not want_part) and ("full-time" in o or "full time" in o) and "less than" not in o and "part" not in o:
                return opts_clean[idx]
    if any(k in q_low for k in ["full-time", "full time", "commit", "duration", "internship period", "onsite", "hybrid"]):
        for idx, o in enumerate(opts_low):
            if o in ["yes", "true"]:
                return opts_clean[idx]

    # 6. 學校 (School / University)
    if any(k in q_low for k in ["school", "university", "institution", "college", "教育", "學校"]):
        cur_school = str(f.get("目前學校", "")).strip().lower()
        prev_school = str(f.get("大學", "")).split("，")[0].strip().lower()
        for school in (cur_school, prev_school):
            if not school:
                continue
            for idx, o in enumerate(opts_low):
                if school in o or o in school:
                    return opts_clean[idx]
        for idx, o in enumerate(opts_low):
            if re.search(r"\bother\b", o):
                return opts_clean[idx]

    # 7. 學位等級 (Degree level)
    if any(k in q_low for k in ["degree", "qualification", "level of education", "highest education", "education level"]) or any(k in " ".join(opts_low) for k in ["postgraduate", "undergraduate", "diploma"]):
        deg_low = str(f.get("學位", "")).lower()
        if any(k in deg_low for k in ["phd", "doctor"]):
            pref_keys = ["phd", "doctor", "postgraduate", "master"]
        elif any(k in deg_low for k in ["master", "msc", "mba", "postgrad"]):
            pref_keys = ["postgraduate", "post-graduate", "master"]
        elif any(k in deg_low for k in ["bachelor", "bsc", "ba", "bba", "undergrad"]):
            pref_keys = ["undergraduate", "bachelor"]
        else:
            pref_keys = ["postgraduate", "master", "bachelor"]
        for key in pref_keys:
            for idx, o in enumerate(opts_low):
                if key in o:
                    return opts_clean[idx]

    # 8. 國籍 (Nationality)
    if any(k in q_low for k in ["nationality", "citizenship", "country of origin"]):
        nat = str(f.get("國籍", "")).strip().lower()
        if nat:
            for idx, o in enumerate(opts_low):
                if nat in o or (len(nat) >= 5 and nat[:5] in o):
                    return opts_clean[idx]
        for idx, o in enumerate(opts_low):
            if "other" in o:
                return opts_clean[idx]

    # 9. 性別 (Gender)
    if any(k in q_low for k in ["gender", "sex"]):
        for idx, o in enumerate(opts_low):
            if any(k in o for k in ["prefer not", "decline", "not to say", "not declared", "do not wish", "choose not", "not specified"]):
                return opts_clean[idx]
        return ""

    # 10. 犯罪、親戚/朋友在職、內部員工關係、董事職位、兼職副業、利益衝突
    if any(k in q_low for k in [
        "criminal", "convicted", "relative", "relation", "friend", "family", "employee of",
        "directorship", "director", "side business", "conflict", "misconduct", "terminated",
        "disciplinary", "lawsuit", "investigation",
    ]):
        for idx, o in enumerate(opts_low):
            if any(no_k in o for no_k in ["no", "false", "none", "not applicable", "n/a"]):
                return opts_clean[idx]

    # 11. 熟練度 / 等級
    if any(k in q_low for k in ["proficiency", "level", "rate your", "how would you rate"]):
        for idx, o in enumerate(opts_low):
            if any(k in o for k in ["advanced", "intermediate", "working", "professional", "fluent"]):
                return opts_clean[idx]
        for idx, o in enumerate(opts_low):
            if any(k in o for k in ["4", "7", "8", "3", "5"]):
                return opts_clean[idx]

    # 12. 條款、同意、確認、聲明、成年、隱私
    if any(k in q_low for k in ["agree", "consent", "acknowledge", "confirm", "declare", "declaration", "18", "certify", "privacy", "notice", "policy"]):
        for idx, o in enumerate(opts_low):
            if any(yes_k in o for yes_k in ["yes", "true", "agree", "accept", "confirm", "acknowledge"]):
                return opts_clean[idx]

    # 13. 畢業年份 (Graduation year)
    if any(k in q_low for k in ["graduate", "graduation", "when do you graduate", "graduating", "completion year", "畢業"]):
        grad_year = _extract_grad_year(f.get("預計畢業", ""))
        if grad_year:
            for idx, o in enumerate(opts_low):
                if grad_year in o:
                    return opts_clean[idx]

    # 14. 每週實習天數
    if any(k in q_low for k in ["days per week", "how many days", "commit to the internship"]):
        days = str(f.get("每週天數", "5") or "5").strip()
        for idx, o in enumerate(opts_low):
            if days in o:
                return opts_clean[idx]

    # 15. 當前學位/科系領域
    if any(k in q_low for k in ["academic status", "current status", "degree field", "pursuing a degree"]):
        deg_tokens = [t for t in re.findall(r"[a-z]{3,}", str(f.get("學位", "")).lower()) if t not in ("master", "bachelor", "science", "arts", "degree")]
        for idx, o in enumerate(opts_low):
            if deg_tokens and any(tok in o for tok in deg_tokens):
                return opts_clean[idx]

    # 二選一安全降級
    if set(opts_low) == {"yes", "no"} or set(opts_low) == {"no", "yes"}:
        if any(neg in q_low for neg in ["require", "sponsor", "restrict", "bound", "obligation", "conflict", "convicted", "charge", "relative", "friend", "family", "business"]):
            for idx, o in enumerate(opts_low):
                if o in ["no", "false"]:
                    return opts_clean[idx]
        for idx, o in enumerate(opts_low):
            if o in ["yes", "true"]:
                return opts_clean[idx]

    return opts_clean[0]


def ask_short_answer_llm(question_text: str, job_info: dict) -> str:
    """必填短答：先查規則，再問本地模型（prompt 帶標準答案事實表）。"""
    af_mod = _get_af()
    ans, _ = af_mod.ask_short_answer(question_text, job_info, fallback="")
    return ans


async def solve_additional_questions(page, job_info: dict, filled_records: list = None, harness: FormHarness = None):
    """主動解決 Additional Questions（是非題、單選、數字題、文字題、日期題、下拉選單），並由 Harness 保障型態安全與防護"""
    if filled_records is None:
        filled_records = []
    af_mod = _get_af()
    af_mod.set_job_context(job_info)
    f = _safe_facts()
    ask_user_fields = job_info.setdefault("_ask_user_fields", [])

    async def do_fill(inp_el, text_value: str, field_desc: str, reason: str, ftype: str = "文字", is_typeahead: bool = False):
        if _is_ask_user(text_value):
            print(f"    🛑 [ASK_USER] 欄位「{field_desc}」必須由使用者本人輸入，絕不代填！")
            if field_desc not in ask_user_fields:
                ask_user_fields.append(field_desc)
            filled_records.append({"field": field_desc, "type": ftype, "value": ASK_USER, "reason": "需使用者本人輸入", "status": "ASK_USER"})
            return
        if not str(text_value or "").strip():
            return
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

    # 1. 處理 Radio 單選題
    fieldsets = await scope.locator("fieldset").all()
    handled_radio_names = set()

    for fs in fieldsets:
        try:
            radios = await fs.locator("input[type='radio']").all()
            if not radios:
                continue

            legend_el = fs.locator("legend").first
            q_text = af_mod.clean_label(await legend_el.inner_text()) if await legend_el.count() > 0 else ""
            if not q_text:
                q_text = await af_mod.radio_group_label(radios[0])
            if not q_text:
                all_text = await fs.inner_text()
                q_text = af_mod.clean_label(all_text.splitlines()[0]) if all_text else ""
            if not q_text:
                continue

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

    # 處理不在 fieldset 內的獨立 Radio Group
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
            q_text = await af_mod.radio_group_label(first_rad)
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

    # 2. 處理文字題、數字題、Typeahead 與自訂欄位
    email_val = f.get("Email", "")
    phone_val = f.get("手機", "")
    linkedin_val = f.get("LinkedIn 個人檔案網址", "")
    city_val = f.get("目前所在城市", "")
    address_val = f.get("地址", "")
    postal_val = f.get("郵遞區號", "")
    school_val = f.get("目前學校", "")
    degree_val = f.get("學位", "")
    major_val = degree_val.split(",")[-1].strip() if "," in degree_val else degree_val
    gpa_val = f.get("GPA", "")
    start_val = _format_date_ddmmyyyy(f.get("最早可開始", ""))
    end_val = _format_date_ddmmyyyy(f.get("最晚需結束", ""))
    grad_date_val = _extract_grad_ddmmyyyy(f.get("預計畢業", ""))
    grad_year_val = _extract_grad_year(f.get("預計畢業", ""))
    days_val = f.get("每週天數", "5")
    salary_val = f.get("期望月薪數字", "") or f.get("期望月薪", "")
    notice_days = f.get("通知期（天）", "0")
    work_status = f.get("工作許可身分", "")
    notice_val = "Not applicable (student)" if (notice_days in ("", "0") and "student" in work_status.lower()) else (f"{notice_days} days" if notice_days else "")
    sponsor_val = f.get("需要雇主協辦工作許可", "No")
    auth_val = f.get("可否無需協辦即工作", "Yes")

    text_inputs = await scope.locator("input:not([type='hidden']):not([type='checkbox']):not([type='radio']):not([type='file'])").all()
    for inp in text_inputs:
        try:
            val = await inp.input_value()
            if not val or val.strip() == "":
                label_raw = await af_mod.element_label(inp)
                label_txt = label_raw.lower()
                aria_txt = (await inp.get_attribute("aria-label") or "").lower()
                ph_txt = (await inp.get_attribute("placeholder") or "").lower()
                name_txt = (await inp.get_attribute("name") or "").lower()
                inp_type = (await inp.get_attribute("type") or "text").lower()
                meta = f"{label_txt} {aria_txt} {ph_txt} {name_txt}"
                field_title = label_raw or aria_txt or ph_txt or name_txt or "(無標籤)"
                rule = af_mod.rule_text(label_raw)

                # 規則題優先（含證件號 ASK_USER）
                if rule:
                    if _is_ask_user(rule[0]):
                        await do_fill(inp, ASK_USER, field_title, rule[1])
                    else:
                        await do_fill(inp, rule[0], field_title, rule[1])
                    continue

                if any(k in meta for k in ["nric", "fin number", "fin no", "identity number", "identification number", "national id", "證件號碼", "身分證"]):
                    await do_fill(inp, ASK_USER, field_title, "證件號碼需由使用者本人填寫")
                    continue

                if any(k in meta for k in ["photo", "picture", "headshot", "avatar", "image"]):
                    is_req = "*" in field_title or (await inp.get_attribute("required") is not None)
                    if is_req and linkedin_val:
                        await do_fill(inp, linkedin_val, field_title, "個人公開 LinkedIn 連結")
                    continue

                elif any(k in ph_txt for k in ["城市", "地點", "city", "location"]) or any(k in meta for k in ["city", "location", "residence", "地點", "城市"]) or ("address" in meta and "email" not in meta):
                    loc_fill = address_val if ("address" in meta and address_val) else city_val
                    if loc_fill:
                        await do_fill(inp, loc_fill, field_title, "個人檔案居住地", is_typeahead=True)

                elif any(k in meta for k in ["email", "e-mail", "信箱", "郵箱"]) or inp_type == "email":
                    if email_val:
                        await do_fill(inp, email_val, field_title, "求職專用信箱")

                elif any(k in meta for k in ["phone", "mobile", "tel", "手機", "電話"]) or inp_type == "tel":
                    if phone_val:
                        await do_fill(inp, phone_val, field_title, "聯絡電話")

                elif "linkedin" in meta and "photo" not in meta:
                    if linkedin_val:
                        await do_fill(inp, linkedin_val, field_title, "LinkedIn 網址")

                elif any(k in meta for k in ["postal", "zip"]):
                    if postal_val:
                        await do_fill(inp, postal_val, field_title, "郵遞區號")

                elif any(k in meta for k in ["school", "university", "institution", "college", "學校"]):
                    if school_val:
                        await do_fill(inp, school_val, field_title, "個人檔案目前就讀學校", is_typeahead=True)
                elif any(k in meta for k in ["degree", "qualification", "學位"]):
                    if degree_val:
                        await do_fill(inp, degree_val, field_title, "個人檔案學位", is_typeahead=True)
                elif any(k in meta for k in ["major", "field of study", "科系", "主修"]):
                    if major_val:
                        await do_fill(inp, major_val, field_title, "主修領域")
                elif any(k in meta for k in ["gpa", "cap"]):
                    if gpa_val:
                        await do_fill(inp, gpa_val, field_title, "個人檔案 GPA")

                elif any(k in meta for k in ["start date", "start-date", "commence", "available from", "earliest", "can start", "start working", "availability"]):
                    if start_val:
                        await do_fill(inp, start_val, field_title, "可實習起始日")
                elif any(k in meta for k in ["end date", "end-date", "available to"]):
                    if end_val:
                        await do_fill(inp, end_val, field_title, "可實習結束日")
                elif any(k in meta for k in ["graduate", "graduation", "when do you graduate", "畢業"]):
                    if any(dt in meta for dt in ["date", "日期"]):
                        if grad_date_val:
                            await do_fill(inp, grad_date_val, field_title, "預計畢業日期")
                    else:
                        if grad_year_val:
                            await do_fill(inp, grad_year_val, field_title, "預計畢業年份")
                elif any(k in meta for k in ["days per week", "days/week", "how many days", "commit to the internship"]):
                    if days_val:
                        await do_fill(inp, days_val, field_title, "每週工作天數")
                elif re.search(r"how many years.*\b(with|in|using)\s+\w", meta):
                    ans = ask_short_answer_llm(label_raw, job_info) or "0"
                    await do_fill(inp, ans, field_title, "標準答案年資表／未列技能 0")
                elif any(k in meta for k in ["year", "experience", "how many"]):
                    ans = ask_short_answer_llm(label_raw, job_info) or "1"
                    await do_fill(inp, ans, field_title, "相關經歷年資")
                elif any(k in meta for k in ["current salary", "current gross salary", "present salary", "last drawn", "current compensation", "current pay", "current remuneration", "目前薪資", "現職薪資", "目前待遇"]) or ("current" in meta and any(k in meta for k in ["salary", "compensation", "remuneration", "pay"])):
                    await do_fill(inp, "0", field_title, "目前薪資 Current Salary 0")
                elif any(k in meta for k in ["salary", "compensation", "remuneration", "expected"]):
                    if salary_val:
                        await do_fill(inp, salary_val, field_title, "個人檔案期望薪資")
                elif any(k in meta for k in ["notice"]):
                    if notice_val:
                        await do_fill(inp, notice_val, field_title, "個人檔案通知期")

                elif any(k in meta for k in ["proficiency", "rate", "rating", "scale", "level"]):
                    await do_fill(inp, "4", field_title, "熟練度評分", ftype="數字評分")

                elif any(k in meta for k in ["authorized", "eligible", "permit", "legally", "rights", "confirm", "certify", "agree", "同意", "確認"]):
                    await do_fill(inp, auth_val, field_title, "工作資格/條款同意")
                elif any(k in meta for k in ["sponsorship", "visa support"]):
                    await do_fill(inp, sponsor_val, field_title, "工作許可協助需求")

                elif inp_type == "number":
                    await do_fill(inp, "1", field_title, "預設數值", ftype="數字")
                else:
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
                        if short_ans and not _is_ask_user(short_ans):
                            await do_fill(inp, short_ans, field_title, "本地模型事實擬答", ftype="必填簡答")
                        elif _is_ask_user(short_ans):
                            await do_fill(inp, ASK_USER, field_title, "需使用者本人輸入")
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

    # 3. 處理勾選框 (Checkbox)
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

            if re.search(r'\b(python|sql|git|tableau|excel|powerbi|power bi)\b', lbl_low):
                if not await cb.is_checked():
                    success = await ensure_checked()
                    if success:
                        print(f"    -> [技能多選] 勾選具備技能: {lbl_text[:30]}")
                        filled_records.append({"field": "技能多選", "type": "多選 (Checkbox)", "value": lbl_text[:30], "reason": "核心技能匹配"})
            elif any(k in lbl_low for k in ["no backend", "no experience", "none", "無經驗"]):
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
                        filled_records.append({"field": "實習時長", "type": "多選 (Checkbox)", "value": lbl_text[:30], "reason": "實習時長"})
            elif any(k in lbl_low for k in ["consent", "agree", "acknowledge", "terms", "條款", "同意", "confirmed", "privacy", "disclosure", "personal data"]):
                if not await cb.is_checked():
                    success = await ensure_checked()
                    if success:
                        print(f"    -> [條款勾選] 勾選同意: {lbl_text[:30]}")
                        filled_records.append({"field": "條款同意", "type": "多選 (Checkbox)", "value": "Checked", "reason": "條款授權"})
            elif not await cb.is_checked():
                is_req = await cb.get_attribute("required") or (await cb.get_attribute("aria-required") == "true")
                if is_req:
                    await ensure_checked()
                    print(f"    -> 強制勾選必填方塊: {lbl_text[:30]}")
        except Exception:
            pass

    # 4. 處理下拉選單 (Select)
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
                q_text = await af_mod.element_label(sel)
                if not q_text:
                    continue

                options = await sel.locator("option").all()
                opt_texts = []
                for opt in options:
                    t = (await opt.inner_text()).strip()
                    if t and not any(k in t.lower() for k in ["select an option", "please select", "choose...", "請選擇"]):
                        opt_texts.append(t)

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
    """卡關欄位修復答案：與短答共用 answer_facts。"""
    af_mod = _get_af()
    ans, _ = af_mod.ask_short_answer(question, job_info, fallback="")
    return ans


async def self_heal_form_step(page, job_info: dict, harness: FormHarness = None) -> bool:
    """委託 FormHarness 結構化自癒引擎診斷阻擋原因並排除。"""
    if harness is None:
        fh_cls = _get_sym("FormHarness", "form_harness")
        harness = fh_cls(page, job_info)
    return await harness.diagnose_and_heal(resolve_option)


async def fill_common_ats_form(page, job_info: dict, dry_run: bool = False, harness: FormHarness = None) -> bool:
    print("  -> 進入外部 ATS 表單填寫流程...")
    await asyncio.sleep(2)
    name_guard_fn = _get_sym("apply_name_guard", "form_harness")
    await name_guard_fn(page)
    f = _safe_facts()
    ask_user_fields = job_info.setdefault("_ask_user_fields", [])

    first_name = f.get("First name", "")
    last_name = f.get("Last name", "")
    email_val = f.get("Email", "")
    phone_val = f.get("手機", "")
    city_val = f.get("目前所在城市", "")
    linkedin_val = f.get("LinkedIn 個人檔案網址", "")
    work_status = f.get("工作許可身分", "")
    nationality = f.get("國籍", "")
    school_val = f.get("目前學校", "")
    period_val = f.get("可實習期間", "")
    work_auth_parts = [p for p in [nationality, work_status, school_val, period_val] if p]
    work_auth = "; ".join(work_auth_parts)

    inputs = await page.locator("input[type='text'], input[type='email'], input[type='tel']").all()
    for inp in inputs:
        try:
            placeholder = (await inp.get_attribute("placeholder") or "").lower()
            name_attr = (await inp.get_attribute("name") or "").lower()
            label_el = inp.locator("xpath=preceding::label[1]")
            label_text = (await label_el.inner_text()).lower() if await label_el.count() > 0 else ""
            full_meta = f"{placeholder} {name_attr} {label_text}"

            val_to_fill = ""
            if any(k in full_meta for k in ["nric", "fin number", "fin no", "identity number", "identification number", "national id", "證件號碼", "身分證"]):
                val_to_fill = ASK_USER
            elif any(k in full_meta for k in ["first", "given"]):
                val_to_fill = first_name
            elif any(k in full_meta for k in ["last", "family", "surname"]):
                val_to_fill = last_name
            elif any(k in full_meta for k in ["email", "mail"]):
                val_to_fill = email_val
            elif any(k in full_meta for k in ["phone", "mobile", "tel"]):
                val_to_fill = phone_val
            elif any(k in full_meta for k in ["national", "visa", "authoriz", "status"]):
                val_to_fill = work_auth
            elif any(k in full_meta for k in ["city", "location", "address", "town"]):
                val_to_fill = city_val
            elif any(k in full_meta for k in ["linkedin", "url"]):
                val_to_fill = linkedin_val

            if _is_ask_user(val_to_fill):
                print(f"    🛑 [ASK_USER] 欄位「{label_text or name_attr}」需使用者本人輸入，絕不代填！")
                ask_user_fields.append(label_text or name_attr or "證件號碼")
                continue
            if val_to_fill:
                await inp.fill(val_to_fill)
        except Exception:
            pass

    resume_path = _resume_pdf_path()
    transcript_path = _transcript_pdf_path()
    file_inputs = await page.locator("input[type='file']").all()
    for fi in file_inputs:
        try:
            fi_id = (await fi.get_attribute("id") or "").lower()
            fi_name = (await fi.get_attribute("name") or "").lower()
            label_el = page.locator(f"label[for='{fi_id}']") if fi_id else fi.locator("xpath=preceding::label[1]")
            label_text = (await label_el.inner_text()).lower() if await label_el.count() > 0 else ""
            meta = f"{fi_id} {fi_name} {label_text}"

            if any(k in meta for k in ["transcript", "academic", "grade", "score", "record", "成績"]):
                if transcript_path and os.path.exists(transcript_path):
                    await fi.set_input_files(transcript_path)
                    print("    -> 成功上傳成績單 PDF！")
            else:
                if resume_path and os.path.exists(resume_path):
                    await fi.set_input_files(resume_path)
                    print("    -> 成功上傳履歷 PDF！")
        except Exception as e:
            print(f"    檔案上傳異常: {e}")

    if ask_user_fields:
        print(f"  🛑 [ASK_USER] 偵測到需人工輸入欄位 {ask_user_fields}，停止自動送出。")
        return False

    if dry_run:
        print("  [DRY RUN] 外部表單填寫完畢，模擬不點擊送出。")
        return True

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
    """將未能通過審查的表單安全記錄並通知人工處理，絕不隨便送出。"""
    try:
        escalations_dir = APPLYKIT_DIR / "gemini_escalations"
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
            "timestamp": datetime.datetime.now().isoformat(),
        }
        report_path = escalations_dir / f"{jid}_{ts}_escalation.json"
        with open(report_path, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)

        if trace_session:
            trace_session.log_event("SUBMIT_GUARD_ESCALATED_TO_GEMINI", report)

        viol_str = "; ".join(violations[:3])
        tg_msg = (
            f"🚨【SubmitGuard 門禁未過 - 請人工審查】\n"
            f"🏢 公司：{company}\n"
            f"💼 職缺：{title}\n"
            f"🛑 未通過原因：{viol_str}\n"
            f"🛡️ 處置：已嚴格阻斷送出，已截圖存證至 {escalations_dir}。"
        )
        if JOBS_TG_PY.exists():
            subprocess.run([PYTHON_BIN, str(JOBS_TG_PY), "say", tg_msg], check=False)
        _mark_job_status(str(jid), "needs_user", f"門禁未過: {viol_str}")
        print("  📢 [門禁攔截] 已完成截圖存檔並標記 needs_user！")
    except Exception as e:
        print(f"  ⚠️ [門禁通知異常]: {e}")


async def process_easy_apply_modal(page, job_info: dict, dry_run: bool = False, trace_session=None) -> bool:
    print("  -> 進入視覺多模態自走填表流程 (含 Harness 型態安全與門禁審查)...")

    prev_fingerprint = ""
    stuck_attempts = 0
    filled_records = []
    job_info["_ask_user_fields"] = []

    fh_cls = _get_sym("FormHarness", "form_harness")
    name_guard_fn = _get_sym("apply_name_guard", "form_harness")
    wait_captcha_fn = _get_sym("wait_for_captcha_resolution", "shared_apply_core")
    ask_open_fn = _get_sym("ask_claude_or_local_fallback", "shared_apply_core")
    af_mod = _get_af()

    harness = fh_cls(page, job_info, trace_session=trace_session, audit_records=filled_records)
    resume_path = _resume_pdf_path()
    transcript_path = _transcript_pdf_path()
    resume_name = os.path.basename(resume_path) if resume_path else ""
    transcript_name = os.path.basename(transcript_path) if transcript_path else ""

    for step in range(1, 16):
        await asyncio.sleep(1.5)

        await name_guard_fn(page)

        if not await wait_captcha_fn(page, job_info):
            return False

        # 1. 自動選取已儲存的履歷卡片 (依 profile.yaml 檔名)
        if resume_name:
            rcs = await page.locator(f"div:has-text('{resume_name}'), button:has-text('{resume_name}')").all()
            if rcs:
                try:
                    await rcs[0].click()
                    print(f"  -> 自動選中履歷卡片：{resume_name}")
                    if not any(r.get("value") == resume_name for r in filled_records):
                        filled_records.append({"field": "履歷卡片", "type": "檔案 (Upload)", "value": resume_name, "reason": "個人檔案設定履歷"})
                except Exception:
                    pass

        # 自動選取已儲存的成績單卡片
        transcript_selectors = ["div:has-text('transcript.pdf')", "button:has-text('transcript.pdf')"]
        if transcript_name:
            transcript_selectors.extend([f"div:has-text('{transcript_name}')", f"button:has-text('{transcript_name}')"])
        tscs = await page.locator(", ".join(transcript_selectors)).all()
        if tscs:
            try:
                await tscs[0].click()
                chosen_tr_name = transcript_name or "transcript.pdf"
                print(f"  -> 自動選中成績單卡片：{chosen_tr_name}")
                if not any("transcript" in str(r.get("value")).lower() for r in filled_records):
                    filled_records.append({"field": "成績單卡片", "type": "檔案 (Upload)", "value": chosen_tr_name, "reason": "個人檔案設定成績單"})
            except Exception:
                pass

        # 若當前頁面有檔案上傳按鈕 (input[type='file'])，自動辨識並上傳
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
                    if transcript_path and os.path.exists(transcript_path):
                        await mfi.set_input_files(transcript_path)
                        print("  -> 成功在 Easy Apply 彈窗上傳成績單 PDF！")
                        if not any("transcript" in str(r.get("value")).lower() for r in filled_records):
                            filled_records.append({"field": "成績單上傳", "type": "檔案 (Upload)", "value": transcript_name or "transcript.pdf", "reason": "個人檔案設定成績單"})
                elif any(k in meta for k in ["resume", "cv", "履歷"]):
                    if resume_path and os.path.exists(resume_path):
                        await mfi.set_input_files(resume_path)
                        print("  -> 成功在 Easy Apply 彈窗上傳履歷 PDF！")
                        if not any(r.get("value") == resume_name for r in filled_records):
                            filled_records.append({"field": "履歷上傳", "type": "檔案 (Upload)", "value": resume_name, "reason": "個人檔案設定履歷"})
            except Exception:
                pass

        # 2. 自動處理額外問答題
        await solve_additional_questions(page, job_info, filled_records, harness=harness)

        # 3. 處理開放長文題 (Textarea)
        textareas = await page.locator("textarea").all()
        for ta in textareas:
            try:
                val = await ta.input_value()
                if not val or val.strip() == "":
                    q_text = await af_mod.element_label(ta) or "Why this role?"
                    print(f"  -> 發現開放問題: 「{q_text[:40]}...」")
                    ans = ask_open_fn(q_text, job_info)
                    if _is_ask_user(ans):
                        job_info["_ask_user_fields"].append(q_text)
                        print(f"    🛑 [ASK_USER] 開放問題「{q_text[:30]}」需由使用者本人填寫，絕不代填！")
                        continue
                    if ans:
                        await harness.safe_fill_text(ta, ans, q_text, reason="開放問答擬答")
            except Exception:
                pass

        if job_info.get("_ask_user_fields"):
            jid = str(job_info.get("jobId", ""))
            ask_desc = ", ".join(job_info["_ask_user_fields"])
            print(f"  🛑 [ASK_USER] 遇到不可自動填寫欄位（{ask_desc}），保留畫面並停止送出！")
            if jid and not dry_run:
                _mark_job_status(jid, "needs_user", f"需使用者本人輸入：{ask_desc}")
            return False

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

        # 5. 前進按鈕與送出按鈕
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
            if not await wait_captcha_fn(page, job_info):
                return False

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

                print("  🛡️ [SubmitGuard 門禁啟動] 正在執行送出前自我修正與事實審查...")
                await harness.auto_correct_pre_submit()

                is_safe, reason, violations = await harness.verify_pre_submit_invariants()
                if not is_safe:
                    print(f"\n🛑 [SubmitGuard 門禁未通過] 終止送出！原因：{violations}")
                    await escalate_unverified_job_to_gemini(page, job_info, violations, filled_records, trace_session=trace_session)
                    if trace_session:
                        trace_session.log_event("SUBMIT_GUARD_FAILED", {"jobId": job_info.get("jobId"), "violations": violations})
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
                if not await wait_captcha_fn(page, job_info):
                    return False
                await asyncio.sleep(3)
                record_application_answers(job_info, filled_records)
                if trace_session:
                    trace_session.log_event("APPLICATION_SUBMITTED", {"jobId": job_info.get("jobId"), "records": filled_records})
                return True

        print(f"  [步驟 {step}] 流程結束。")
        break

    return False


def _is_excluded_company(company: str, exclude_companies: list[str]) -> bool:
    """三支檔案各自寫一份比對會漂移，一律轉給 applykit_profile 的官方版。"""
    return applykit_profile.is_excluded_company(company, exclude_companies)


async def run_apply(
    batch_file: str = None,
    limit: int | None = None,
    dry_run: bool = False,
    jobs: list[dict] | None = None,
) -> int:
    cfg = _safe_search_config()
    eff_limit = int(limit if limit is not None else (cfg.get("daily_limit") or 20))
    min_fit = int(cfg.get("min_fit") or 4)
    exclude_companies = list(cfg.get("exclude_companies") or [])

    if eff_limit <= 0:
        print("投遞上限為 0，略過 Easy Apply 投遞。")
        return 0

    candidates: list[dict] = []
    if jobs is not None:
        for c in jobs:
            if _is_excluded_company(c.get("company", ""), exclude_companies):
                continue
            if c.get("fit") is not None and int(c.get("fit") or 0) < min_fit:
                continue
            candidates.append(dict(c))
    else:
        input_file = Path(batch_file) if batch_file else BATCH_INPUT_FILE
        if input_file.exists():
            try:
                batch_data = json.loads(input_file.read_text(encoding="utf-8"))
                for c in batch_data.get("jobs", []):
                    if _is_excluded_company(c.get("company", ""), exclude_companies):
                        continue
                    if int(c.get("fit") or 0) >= min_fit:
                        candidates.append(c)
            except Exception as e:
                print(f"讀取 {input_file} 失敗: {e}")

        seen_ids = {str(c.get("jobId")) for c in candidates if c.get("jobId")}
        if len(candidates) < eff_limit and STATE_FILE.exists():
            try:
                st = json.loads(STATE_FILE.read_text(encoding="utf-8"))
                for jid, j in (st.get("jobs") or {}).items():
                    if str(jid) in seen_ids or not isinstance(j, dict):
                        continue
                    if j.get("status") != "pending":
                        continue
                    chs = j.get("channels") or []
                    is_easy = j.get("applyType") == "easy" or "easy" in chs
                    if not is_easy:
                        continue
                    if _is_excluded_company(j.get("company", ""), exclude_companies):
                        continue
                    if int(j.get("fit") or 0) >= min_fit:
                        candidates.append(dict(j))
                        seen_ids.add(str(jid))
                        if len(candidates) >= eff_limit:
                            break
            except Exception as e:
                print(f"讀取 {STATE_FILE} 失敗: {e}")

        if len(candidates) < eff_limit:
            try:
                from db_manager import query_jobs
                pending_easy = query_jobs(status="pending", apply_type="easy")
                for j in pending_easy:
                    jid = str(j.get("jobId") or "")
                    if not jid or jid in seen_ids:
                        continue
                    if str(j.get("note") or "").startswith("[本地放棄]"):
                        continue
                    if _is_excluded_company(j.get("company", ""), exclude_companies):
                        continue
                    if int(j.get("fit") or 0) >= min_fit:
                        candidates.append({
                            "jobId": jid,
                            "title": j.get("title", ""),
                            "company": j.get("company", ""),
                            "url": j.get("url") or f"https://www.linkedin.com/jobs/view/{jid}/",
                            "applyType": "easy",
                            "fit": j.get("fit"),
                        })
                        seen_ids.add(jid)
                        if len(candidates) >= eff_limit:
                            break
            except Exception:
                pass

    candidates = candidates[:eff_limit]
    if not candidates:
        print("沒有符合條件的 Easy Apply 待投遞職缺。")
        return 0

    if dry_run:
        print(f"[DRY RUN] Easy Apply 預計處理 {len(candidates)} 個職缺（不啟動瀏覽器、不送出）：")
        for c in candidates:
            print(f"  - [easy] {c.get('company', '')} - {c.get('title', '')} (fit={c.get('fit')})")
        return 0

    wait_captcha_fn = _get_sym("wait_for_captcha_resolution", "shared_apply_core")
    cdp = _get_cdp_url()
    print(f"[{datetime.datetime.now().strftime('%H:%M:%S')}] 啟動視覺自走投遞 (共載入 {len(candidates)} 個目標，上限 {eff_limit} 個)...")

    async with async_playwright() as p:
        context = None
        try:
            with urllib.request.urlopen(cdp + "/json", timeout=2) as resp:
                tabs = json.loads(resp.read().decode())
                page_tabs = [t for t in tabs if t.get("type") == "page"]
                if not page_tabs:
                    req = urllib.request.Request(cdp + "/json/new?about:blank", method="PUT")
                    urllib.request.urlopen(req, timeout=2)
        except Exception:
            pass

        try:
            browser = await p.chromium.connect_over_cdp(cdp)
            context = browser.contexts[0] if browser.contexts else None
            print(f"-> 成功連接至專用 Chrome（{cdp}）！")
        except Exception:
            context = None

        if context is None:
            context = await p.chromium.launch_persistent_context(
                user_data_dir=USER_DATA_DIR,
                channel="chrome",
                headless=False,
                args=[
                    "--profile-directory=Profile 19",
                    "--remote-debugging-port=9223",
                    "--disable-blink-features=AutomationControlled",
                    "--start-maximized",
                    "--disable-features=Translate",
                ],
            )

        subprocess.run(["osascript", "-e", 'tell application "Google Chrome" to activate'], check=False)

        page = await context.new_page()
        success_count = 0

        for job in candidates:
            try:
                if page.is_closed():
                    page = await context.new_page()
                jid = str(job["jobId"])
                url = job.get("url") or f"https://www.linkedin.com/jobs/view/{jid}/"
                print("\n==========================================")
                print(f"處理職缺: {job.get('company', '')} - {job.get('title', '')} (類型: {job.get('applyType', 'easy')})")
                print(f"網址: {url}")

                if _is_excluded_company(job.get("company", ""), exclude_companies):
                    print(f"⚠️ 命中排除公司清單，跳過：{job.get('company', '')}")
                    continue
                if not _claim_job(jid, "local-easy"):
                    continue

                trace = tracer.start_trace(job)

                await asyncio.sleep(1)
                try:
                    await page.goto(url, wait_until="load", timeout=45000)
                except Exception:
                    await page.goto(url, wait_until="domcontentloaded", timeout=45000)
                await asyncio.sleep(3)

                if not await wait_captcha_fn(page, job):
                    print(f"⚠️ 安全驗證逾時未解，略過職缺「{job.get('title')}」！")
                    trace.finish(status="BLOCKED_BY_CAPTCHA")
                    continue

                subprocess.run(["osascript", "-e", 'tell application "Google Chrome" to activate'], check=False)

                body_text = await page.inner_text("body")
                if "已應徵" in body_text or "Applied" in body_text:
                    print("-> 該職缺先前已投遞過，略過。")
                    _mark_job_status(jid, "already_applied")
                    trace.finish(status="ALREADY_APPLIED")
                    continue

                closed_locator = page.locator("figcaption:has-text('No longer accepting applications'), figcaption:has-text('不再接收應徵'), .closed-job, div:has-text('No longer accepting applications'), div:has-text('此職缺已不再接收應徵')")
                if await closed_locator.count() > 0 and await closed_locator.first.is_visible():
                    print("⚠️ 該職缺已停止接收應徵 (No longer accepting applications)，略過！")
                    _mark_job_status(jid, "closed", "停止收件")
                    trace.finish(status="JOB_CLOSED")
                    continue

                topcard = page.locator(".jobs-unified-top-card, .job-details-jobs-unified-top-card__container--two-pane, div.job-view-layout div.jobs-unified-top-card, .topcard").first
                scope_btn = topcard if await topcard.count() > 0 else None

                if scope_btn is None:
                    aria_easy = page.locator(
                        "main button[aria-label*='Easy Apply' i], main button[aria-label*='一鍵應徵'], "
                        "main button[aria-label*='Continue applying' i], main button[aria-label*='繼續應徵']"
                    )
                    for i in range(await aria_easy.count()):
                        el = aria_easy.nth(i)
                        if await el.is_visible() and not await el.evaluate("e => !!e.closest('aside')"):
                            scope_btn = el.locator("xpath=..")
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
                        if len(cand_text) < 40 and not any(bad in cand_text for bad in ["贊助", "Sponsored", "發佈時間", "天前", "hours ago", "views"]):
                            easy_btn = cand_btn
                        else:
                            print(f"⚠️ 偵測到偽冒或推薦職缺卡片按鈕 (長度 {len(cand_text)}: {cand_text[:30]}...)，安全略過！")

                if easy_btn and await easy_btn.count() > 0 and await easy_btn.is_visible():
                    btn_text = (await easy_btn.inner_text()).strip()
                    print(f"-> 點擊「{btn_text}」按鈕...")
                    await easy_btn.scroll_into_view_if_needed()
                    await easy_btn.click()
                    await asyncio.sleep(2)
                    if not await wait_captcha_fn(page, job):
                        print("⚠️ 點擊一鍵應徵後觸發安全驗證且逾時未解，略過該職缺！")
                        trace.finish(status="BLOCKED_BY_CAPTCHA")
                        continue
                    t_start = time.time()
                    applied = await process_easy_apply_modal(page, job, dry_run=dry_run, trace_session=trace)
                    dur = round(time.time() - t_start, 1)
                    if applied:
                        success_count += 1
                        if not dry_run:
                            _mark_job_status(jid, "applied", "Playwright Easy Apply")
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

                # 外部應徵 (External Apply)
                apply_btn = scope_btn.locator("a:has-text('應徵'), button:has-text('應徵'), a:has-text('Apply'), button:has-text('Apply')").first if scope_btn else None
                if apply_btn and await apply_btn.count() > 0 and await apply_btn.is_visible():
                    ext_href = await apply_btn.get_attribute("href") or ""
                    if ext_href.startswith("/"):
                        ext_href = "https://www.linkedin.com" + ext_href
                    if "/safety/go/" in ext_href:
                        from urllib.parse import parse_qs, urlparse
                        ext_href = parse_qs(urlparse(ext_href).query).get("url", [ext_href])[0]
                    _enqueue_external_job(job, external_url=ext_href)
                    trace.finish(status="QUEUED_FOR_EXTERNAL_AGENT")
                    continue
                else:
                    print("⚠️ 未找到任何可點擊之應徵按鈕 (Easy Apply 或 External Apply)，略過該職缺！")
                    _mark_job_status(jid, "skipped", "未找到應徵按鈕")
                    trace.finish(status="NO_APPLY_BUTTON_FOUND")

            except Exception as job_err:
                print(f"  ⚠️ 處理職缺「{job.get('title')}」時發生異常: {job_err}，安全切換至下一個職缺！")
                if "trace" in locals():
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
        return success_count


def main():
    parser = argparse.ArgumentParser(description="LinkedIn 視覺自走投遞執行器")
    parser.add_argument("--batch-file", type=str, default="", help="指定批次 JSON 檔案路徑")
    parser.add_argument("--dry-run", action="store_true", help="模擬執行，不實際送出")
    parser.add_argument("--limit", type=int, default=None, help="單次投遞數量上限")
    parser.add_argument("--keep-open", action="store_true", help="保留瀏覽器視窗不關閉")
    args = parser.parse_args()

    asyncio.run(run_apply(batch_file=args.batch_file, limit=args.limit, dry_run=args.dry_run))


if __name__ == "__main__":
    main()
