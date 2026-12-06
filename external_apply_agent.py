#!/usr/bin/env python3
"""
外部求職網站通用多步驟自動投遞 Agent (External ATS Apply Agent)。

支援平台：
- Greenhouse, Lever, Ashby, SmartRecruiters, Workday, SuccessFactors, iCIMS, Generic Company Portals
核心防護：
1. CAPTCHA / Anti-bot 偵測：遇 reCAPTCHA / hCaptcha / Cloudflare / DataDome 立即停止並通知人工接手，絕不繞過。
2. 帳號/登入牆處置：不代填密碼，遇 OTP/2FA/SSO 或需建帳號時標記 needs_account 交給使用者本人處理。
3. 多步驟精準填表：所有個人資料延遲讀取自 applykit_profile，遇到 ASK_USER 絕不填入並標記待人工確認。
4. SubmitGuard 門禁：送出前必跑 auto_correct_pre_submit() 與 verify_pre_submit_invariants()；若有任何違規或無法確認，立即阻斷送出。
"""

from __future__ import annotations

import argparse
import asyncio
import calendar
import datetime
import json
import os
import re
import subprocess
import sys
import tempfile
import time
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
    from form_harness import FormHarness  # noqa: F401

_SHARED_CORE_NAMES = {
    "ask_claude_or_local_fallback",
    "claim_job",
    "detect_captcha_or_block",
    "escalate_unverified_job_to_gemini",
    "mark_job_status",
    "record_application_answers",
    "resolve_option",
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
    from form_harness import FormHarness, apply_name_guard
except (ProfileError, NameError, ImportError):
    pass

try:
    from db_manager import has_applied_to_company, update_job_duration
except (ProfileError, NameError, ImportError):
    pass

try:
    from shared_apply_core import (
        ask_claude_or_local_fallback,
        claim_job,
        escalate_unverified_job_to_gemini,
        mark_job_status,
        record_application_answers,
        resolve_option,
        wait_for_captcha_resolution,
    )
except (ProfileError, NameError, ImportError):
    pass

try:
    from gmail_verifier import wait_and_auto_activate
except (ProfileError, NameError, ImportError):
    wait_and_auto_activate = None

EXTERNAL_QUEUE_FILE = APPLYKIT_DIR / "external_queue.json"
STATE_FILE = APPLYKIT_DIR / "state.json"
JOBS_TG_PY = BASE_DIR / "tracker.py"
PYTHON_BIN = sys.executable
USER_DATA_DIR = str(APPLYKIT_DIR / "chrome")
STD_APPLY_PASSWORD = ""

SKILL_REGEX = re.compile(
    r"\b(python|sql|git|tableau|excel|power\s?bi|r|spark|pytorch|pandas|scikit-learn|docker|aws|gcp)\b",
    re.I,
)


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


def _is_ask_user(val: str) -> bool:
    return val == ASK_USER or ASK_USER in str(val or "")


def _extract_grad_year(grad_str: str) -> str:
    m = re.search(r"\b(20\d{2})\b", grad_str or "")
    return m.group(1) if m else ""


# 欄位標籤自己會講要什麼格式。只回年份會把「Expected Graduation (YYYY-MM)」填成
# 「2026」——真實投遞打到假 ATS 時就是這樣少了月份。
_GRAD_FORMATS = (
    (re.compile(r"yyyy\s*[-/.]\s*mm", re.I), "{y}-{m}"),
    (re.compile(r"mm\s*[-/.]\s*yyyy", re.I), "{m}-{y}"),
    (re.compile(r"\bmonth\b.{0,20}\byear\b|\byear\b.{0,20}\bmonth\b", re.I), "{y}-{m}"),
)


def _grad_for_label(label: str, grad_raw: str) -> str:
    """照標籤要求的格式回畢業時間；標籤沒指定月份就只回年份（原本的行為）。"""
    raw = str(grad_raw or "").strip()
    ym = re.search(r"\b(20\d{2}|19\d{2})\b\s*[-/.]\s*(\d{1,2})\b", raw)
    if not ym:
        return _extract_grad_year(raw)
    y, m = ym.group(1), ym.group(2).zfill(2)
    lbl = str(label or "")
    for pat, tmpl in _GRAD_FORMATS:
        if pat.search(lbl):
            sep = "/" if re.search(r"(yyyy|mm)\s*/\s*(mm|yyyy)", lbl, re.I) else "-"
            return tmpl.format(y=y, m=m).replace("-", sep)
    return y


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
        return _get_sym(name, "shared_apply_core")
    if name in {"FormHarness", "apply_name_guard"}:
        return _get_sym(name, "form_harness")
    if name == "af":
        return _get_af()
    if name == "_cdp_url":
        return _get_sym("cdp_url", "chrome_search")
    if name in {"has_applied_to_company", "update_job_duration"}:
        return _get_sym(name, "db_manager")
    if name == "RESUME_PDF_PATH":
        return _resume_pdf_path()
    if name == "TRANSCRIPT_PDF_PATH":
        return _transcript_pdf_path()
    if name == "STD_APPLY_EMAIL":
        return _safe_facts().get("Email", "")
    if name == "STD_APPLY_FIRST_NAME":
        return _safe_facts().get("First name", "")
    if name == "STD_APPLY_LAST_NAME":
        return _safe_facts().get("Last name", "")
    if name == "STD_APPLY_PHONE":
        return _safe_facts().get("手機", "")
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _atomic_write_json(path: Path, data) -> None:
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


def _safe_update_job_duration(jid: str, duration_sec: float, status: str = "applied", note: str = "") -> None:
    try:
        fn = _get_sym("update_job_duration", "db_manager")
        fn(jid, duration_sec, status=status, note=note)
    except Exception:
        pass


def _safe_has_applied_to_company(company: str) -> bool:
    if not company:
        return False
    try:
        fn = _get_sym("has_applied_to_company", "db_manager")
        return bool(fn(company))
    except Exception:
        return False


def detect_ats_platform(url: str, html_snippet: str = "") -> str:
    """依網址與頁面特徵識別外部 ATS 招募系統類型。"""
    u = url.lower()
    h = html_snippet.lower()
    if "workday" in u or "myworkdayjobs" in u:
        return "workday"
    if "greenhouse.io" in u or "grnhse" in h:
        return "greenhouse"
    if "lever.co" in u or "lever-application" in h:
        return "lever"
    if "ashbyhq.com" in u:
        return "ashby"
    if "smartrecruiters.com" in u:
        return "smartrecruiters"
    if "sapsf." in u or "successfactors" in u:
        return "successfactors"
    if "icims.com" in u:
        return "icims"
    if "workable.com" in u:
        return "workable"
    if "bamboohr.com" in u:
        return "bamboohr"
    return "generic"


async def detect_captcha_or_block(page) -> str:
    """偵測是否觸發 CAPTCHA、Cloudflare 或人機驗證，若觸發回傳類型名稱，否則回傳空字串。"""
    try:
        body_low = (await page.locator("body").inner_text()).lower()
        if any(
            k in body_low
            for k in [
                "verify you are human",
                "checking your browser",
                "access denied",
                "datadome",
                "i am not a robot",
                "security challenge",
            ]
        ):
            return "Anti-Bot / Human Verification"

        captcha_frames = page.locator(
            "iframe[src*='recaptcha']:not([src*='size=invisible']), iframe[src*='hcaptcha'], iframe[src*='turnstile'], iframe[src*='captcha']:not([src*='size=invisible']), .g-recaptcha:not([data-size='invisible']), .h-captcha"
        )
        if await captcha_frames.count() > 0:
            for i in range(await captcha_frames.count()):
                if await captcha_frames.nth(i).is_visible():
                    return "CAPTCHA (reCAPTCHA / hCaptcha / Turnstile)"
    except Exception:
        pass
    return ""


async def check_submission_success(page) -> bool:
    """判斷外部表單是否已經成功送出。"""
    try:
        body_low = (await page.locator("body").inner_text()).lower()
        success_phrases = [
            "thank you for applying",
            "application submitted",
            "application has been submitted",
            "we have received your application",
            "thanks for applying",
            "your application was sent",
            "you have already applied",
            "感謝您的應徵",
            "已收到您的申請",
            "has been received",
            "successfully submitted",
            "application complete",
            "application is complete",
        ]
        if any(p in body_low for p in success_phrases):
            errs = page.locator(".artdeco-inline-feedback--error, [aria-invalid='true']:visible")
            if await errs.count() == 0:
                return True
        if "careers" in page.url and any(w in page.url.lower() for w in ["applied", "status", "success", "confirmed"]):
            return True
    except Exception:
        pass
    return False


# 這些同意書絕對不自動勾。README 的「不做的四件事」寫得很清楚：背景調查、
# 體檢、信用與犯罪紀錄查核，以及「本人未使用 AI 工具」聲明，都是使用者本人
# 要簽的，不是工具替他簽的。真實投遞打到假 ATS 時，背景調查那格被勾起來了。
NEVER_CHECK = re.compile(
    r"background\s*(check|screening|verification)|background\s*investigation|"
    r"credit\s*(check|report)|criminal\s*(record|history|check)|"
    r"police\s*(check|clearance)|conviction|vetting|"
    r"drug\s*(test|screen)|medical\s*(exam|check|screening)|health\s*(screening|declaration)|"
    r"reference\s*check|right\s*to\s*work\s*check|"
    r"did\s*not\s*use\s*(any\s*)?ai|without\s*(the\s*)?(use\s*of\s*)?ai|no\s*ai\s*(tools?|assistance)|"
    r"背景調查|背景调查|背景審查|體檢|健康檢查|犯罪紀錄|良民證|信用查核|徵信|未使用.{0,4}AI",
    re.I,
)


def _needs_user_consent(label: str) -> bool:
    return bool(NEVER_CHECK.search(str(label or "")))


_PREVIOUS_EDU = re.compile(
    r"\bprevious\b|\bprior\b|\bformer\b|\bearlier\b|undergraduate|bachelor|"
    r"highest (qualification|degree|education)|most recent (qualification|degree)|"
    r"前一|先前|最高學歷|大學部",
    re.I,
)


def match_fact_for_text_field(meta: str) -> tuple[str, str]:
    """依欄位標籤/屬性比對 applykit_profile 個人事實，回傳 (value, reason)。證件號永遠回傳 ASK_USER。"""
    m = meta.lower()
    f = _safe_facts()

    # 證件號碼永遠回傳 ASK_USER，絕不自動填值
    if not any(ex in m for ex in ["passport", "護照", "student id", "matric", "employee id", "job id", "tax", "bank", "name as per"]):
        if any(k in m for k in [
            "nric", "fin number", "fin no", "unique identification number",
            "identification number", "identity number", "national id", "government id",
            "證件號碼", "证件号码", "唯一識別號碼", "唯一识别号码", "居留證號碼", "身分證字號",
        ]) or re.search(r"\bfin\b", m):
            return ASK_USER, "需使用者本人輸入（證件號碼）"

    first_name = f.get("First name", "")
    last_name = f.get("Last name", "")
    full_name = f"{first_name} {last_name}".strip()
    email_val = f.get("Email", "")
    phone_val = f.get("手機", "")
    linkedin_val = f.get("LinkedIn 個人檔案網址", "")
    postal_val = f.get("郵遞區號", "")
    address_val = f.get("地址", "")
    city_val = f.get("目前所在城市", "")
    country_val = f.get("國家", "")
    school_val = f.get("目前學校", "")
    degree_val = f.get("學位", "")
    prev_school_val = f.get("前一學校", "")
    prev_degree_val = f.get("前一學位", "")
    grad_year = _extract_grad_year(f.get("預計畢業", ""))
    gpa_val = f.get("GPA", "")
    salary_val = f.get("期望月薪數字", "") or f.get("期望月薪", "")
    notice_days = f.get("通知期（天）", "0")
    work_status = f.get("工作許可身分", "")
    nationality_val = f.get("國籍", "")
    days_val = f.get("每週天數", "5")
    start_val = f.get("最早可開始", "")
    end_val = f.get("最晚需結束", "")
    ft_val = f.get("全職或兼職", "Full-time")
    needs_sp = f.get("需要雇主協辦工作許可", "No")
    can_work = f.get("可否無需協辦即工作", "Yes")
    credit_bearing = f.get("學分實習", "")

    if any(k in m for k in ["preferred name", "preferred first name", "nickname", "慣用名"]):
        pref = f.get("Preferred name", "") or first_name
        return (pref, "個人檔案(Preferred Name)") if pref else ("", "")
    if any(k in m for k in ["first name", "given name", "fname", "first_name"]):
        return (first_name, "個人檔案(First Name)") if first_name else ("", "")
    if any(k in m for k in ["last name", "family name", "surname", "lname", "last_name"]):
        return (last_name, "個人檔案(Last Name)") if last_name else ("", "")
    if any(k in m for k in ["full name", "your name", "legal name"]) or m.strip() == "name":
        return (full_name, "個人檔案(Full Name)") if full_name else ("", "")
    if any(k in m for k in ["email", "e-mail", "mail"]):
        return (email_val, "個人檔案(Email)") if email_val else ("", "")
    if any(k in m for k in ["phone", "mobile", "tel", "contact number"]):
        return (phone_val, "個人檔案(Phone)") if phone_val else ("", "")
    if "linkedin" in m:
        return (linkedin_val, "個人檔案(LinkedIn)") if linkedin_val else ("", "")
    if any(k in m for k in ["postal code", "zip code", "postcode", "postal", "zip", "郵遞區號"]):
        return (postal_val, "個人檔案(Postal Code)") if postal_val else ("", "")
    if any(k in m for k in ["address line 1", "street address", "street", "address 1", "residential address", "home address", "current address"]) or m.strip() in ["address", "地址", "居住地址"]:
        return (address_val, "個人檔案(Address)") if address_val else ("", "")
    if any(k in m for k in ["city", "location", "town", "residence", "城市"]):
        return (city_val, "個人檔案(City)") if city_val else ("", "")
    if "country" in m and "code" not in m:
        return (country_val, "個人檔案(Country)") if country_val else ("", "")
    if any(k in m for k in ["facebook", "twitter", "x (fka", "website", "blog", "portfolio", "github", "social media", "personal site"]):
        return "N/A", "標準事實庫(Optional Social URL)"
    # 「Previous Institution」「Highest qualification obtained」這類欄位問的是前一段學歷，
    # 填成目前就讀的學校等於在申請表上寫錯事實。
    if _PREVIOUS_EDU.search(m):
        if any(k in m for k in ["degree", "qualification", "programme", "program", "major", "field of study"]):
            return (prev_degree_val, "個人檔案(Previous Degree)") if prev_degree_val else ("", "")
        if any(k in m for k in ["university", "school", "college", "institution"]):
            return (prev_school_val, "個人檔案(Previous School)") if prev_school_val else ("", "")
    if "degree" in m:
        return (degree_val, "個人檔案(Degree Level)") if degree_val else ("", "")
    if any(k in m for k in ["university", "school", "college", "institution"]):
        return (school_val, "個人檔案(University)") if school_val else ("", "")
    if any(k in m for k in ["major", "discipline", "field of study", "programme", "program"]):
        major = degree_val.split(",")[-1].strip() if "," in degree_val else degree_val
        return (major, "個人檔案(Major)") if major else ("", "")
    if any(k in m for k in ["graduat", "completion year", "expected end"]):
        grad_val = _grad_for_label(meta, f.get("預計畢業", "")) or grad_year
        return (grad_val, "個人檔案(Graduation)") if grad_val else ("", "")
    if any(k in m for k in ["gpa", "cgpa", "grade"]):
        return (gpa_val, "個人檔案(GPA)") if gpa_val else ("", "")
    if any(k in m for k in ["current salary", "current gross salary", "present salary", "last drawn", "current compensation", "current pay", "current remuneration", "目前薪資", "現職薪資", "目前待遇"]) or ("current" in m and any(k in m for k in ["salary", "allowance", "stipend", "compensation", "pay", "remuneration"])):
        return "0", "標準事實庫(Current Salary: 0)"
    if any(k in m for k in ["salary", "allowance", "stipend", "compensation", "pay"]):
        return (salary_val, "個人檔案(Expected Allowance)") if salary_val else ("", "")
    if "notice" in m:
        if notice_days in ("", "0") and "student" in work_status.lower():
            return "Not applicable (student)", "標準答案(Notice Period)"
        if notice_days:
            return f"{notice_days} days", "個人檔案(Notice Period)"
        return "", ""
    if any(k in m for k in ["available start", "earliest start", "availability"]):
        # 「Earliest Start Date」是日期格，塞不進整段可實習期間的說明。
        # 真實投遞打到假 ATS 時，那格收到了「2026-01-05 (Available ... 5 days/week)」。
        if start_val and (re.search(r"\bdate\b|日期", m) or re.search(r"yyyy|dd/mm|mm/dd", m, re.I)):
            return start_val, "個人檔案(Availability)"
        if start_val and end_val:
            return f"{start_val} (Available {start_val} to {end_val}, {ft_val}, {days_val} days/week)", "個人檔案(Availability)"
        if start_val:
            return start_val, "個人檔案(Availability)"
        return "", ""
    if any(k in m for k in ["nationality", "citizenship"]):
        return (nationality_val, "個人檔案(Nationality)") if nationality_val else ("", "")
    if any(k in m for k in ["visa", "work pass", "authorization", "work status"]):
        parts = [p for p in [work_status, school_val] if p]
        if credit_bearing == "Yes":
            parts.append("credit-bearing internship")
        if needs_sp == "No":
            parts.append("no sponsorship required")
        auth_summary = "; ".join(parts)
        return (auth_summary, "個人檔案(Work Authorization)") if auth_summary else ("", "")
    if any(k in m for k in ["days per week", "how many days"]):
        return (days_val, "個人檔案(Days/Week)") if days_val else ("", "")
    if any(k in m for k in ["18 years", "age or older", "legal age", "over 18"]):
        return "Yes", "標準事實庫(Legal Age 18+)"
    if any(k in m for k in ["how did you hear", "source of application", "hear about this", "hear about us"]):
        return "LinkedIn", "標準事實庫(Application Source)"
    # "preferred name" 裡面含有 "referred"，用子字串比對會把慣用名當成推薦人欄位。
    if re.search(r"referral|referrer|\breferred\b|recruitment agency", m):
        return "N/A", "標準事實庫(Referral)"
    if any(k in m for k in ["previously worked", "former employee", "prior employment", "worked for"]):
        return "No", "標準事實庫(Previously Worked)"
    if any(k in m for k in ["personal relationship", "relatives", "conflict of interest", "family member"]):
        return "No", "標準事實庫(No Conflict/Relationship)"
    if any(k in m for k in ["require immigration", "require sponsorship", "sponsorship now or in the future", "require a visa", "require work permit", "processing to work"]):
        return needs_sp, "個人檔案(Sponsorship)"
    if any(k in m for k in ["legally authorized", "authorized to work", "eligible to work"]):
        return can_work, "個人檔案(Authorized to Work)"
    return "", ""


async def handle_login_wall(page, harness: FormHarness, job_info: dict = None) -> str:
    """
    偵測外部系統的登入／建帳號牆。
    本工具不代存或自動註冊密碼；遇到登入或註冊牆時僅優先嘗試訪客投遞，
    否則回傳 'needs_account' 保留分頁交給使用者本人處理。
    """
    try:
        email_gate_btn = page.locator(
            "[data-automation-id='SignInWithEmailButton']:visible, "
            "button:has-text('使用郵箱登入'):visible, button:has-text('Sign In with Email'):visible, "
            "button:has-text('Sign in with email'):visible, a:has-text('Sign In with Email'):visible"
        ).first
        if await email_gate_btn.count() > 0:
            print("  🔑 [Workday SSO 閘門] 偵測到「使用郵箱登入」，點擊進入帳號密碼畫面...")
            try:
                await email_gate_btn.click(force=True)
                await asyncio.sleep(2)
            except Exception:
                pass

        if await page.locator("input[type='password']:visible").count() == 0:
            return "none"

        company = (job_info or {}).get("company", "").strip()
        applied_before = _safe_has_applied_to_company(company) if company else False
        print(f"  🔑 [ExternalApplyAgent] 偵測到登入/帳號驗證牆！公司: 「{company}」| 過去曾投遞: {applied_before}")

        # 1. 優先走「訪客投遞」免登入選項 (若有)
        guest = page.locator(
            "a:has-text('Apply as guest'):visible, button:has-text('Apply as guest'):visible, "
            "a:has-text('Continue as guest'):visible, button:has-text('Continue as guest'):visible, "
            "a:has-text('Apply without'):visible, button:has-text('Apply without'):visible, "
            "a:has-text('Self-complete'):visible, button:has-text('Self-complete'):visible, "
            "a:has-text('Upload file'):visible, button:has-text('Upload file'):visible, "
            "a:has-text('訪客應徵'):visible, button:has-text('訪客應徵'):visible"
        ).first
        if await guest.count() > 0:
            print("  👉 點擊「訪客投遞」跳過登入...")
            await guest.click()
            await asyncio.sleep(3)
            if await page.locator("input[type='password']:visible").count() == 0:
                return "none"

        email_val = _safe_facts().get("Email", "")
        if not applied_before:
            create_acc_btn = page.locator(
                "[data-automation-id='createAccountLink']:visible, "
                "a:has-text('Create Account'):visible, button:has-text('Create Account'):visible, "
                "a:has-text('建立帳號'):visible, button:has-text('建立帳號'):visible, "
                "a:has-text('建立帳戶'):visible, button:has-text('建立帳戶'):visible, "
                "a:has-text('Sign Up'):visible, button:has-text('Sign Up'):visible, "
                "a:has-text('註冊'):visible, button:has-text('註冊'):visible"
            ).first
            if await create_acc_btn.count() > 0:
                try:
                    await create_acc_btn.click(force=True, timeout=8000)
                    await asyncio.sleep(2)
                except Exception:
                    pass

        if email_val and STD_APPLY_PASSWORD:
            email_input = page.locator(
                "input[data-automation-id='email']:visible, "
                "input[type='email']:visible, "
                "input[name*='email' i]:visible, "
                "input[id*='email' i]:visible"
            ).first
            pwd_input = page.locator("input[data-automation-id='password']:visible, input[type='password']:visible").first
            if await email_input.count() > 0 and await pwd_input.count() > 0:
                await email_input.fill(email_val)
                await pwd_input.fill(STD_APPLY_PASSWORD)

        if await page.locator("input[type='password']:visible").count() == 0:
            return "none"

        return "needs_account"
    except Exception as e:
        print(f"  ⚠️ handle_login_wall 處理異常: {e}")
        return "needs_account"


async def fill_external_step(page, job_info: dict, harness: FormHarness, resolve_option_func, ask_open_func) -> list[str]:
    """
    填寫當前步驟的所有可見表單欄位：
    遇證件號碼 / ASK_USER 絕不自動填入，一律加入 uncertain_questions 停下待人工確認。
    """
    uncertain_questions = []
    ask_user_fields = job_info.setdefault("_ask_user_fields", [])
    af_mod = _get_af()
    name_guard_fn = _get_sym("apply_name_guard", "form_harness")
    f = _safe_facts()

    # 0. 全站表單題目預先解析
    try:
        page_summary = await page.evaluate('''() => {
            const list = [];
            const seen = new Set();
            document.querySelectorAll('fieldset, div[data-automation-id*="formField"], div[class*="field"], div[class*="form-item"], div:has(> label)').forEach(c => {
                const lbl = c.querySelector('label, legend, [class*="label"], [class*="title"]');
                const t = lbl ? lbl.innerText.trim() : '';
                if (!t || seen.has(t) || t.length < 2) return;
                seen.add(t);
                const req = t.includes('*') || !!c.querySelector('[aria-required="true"], [required]');
                const hasSelect = !!c.querySelector('[role="combobox"], [aria-haspopup="listbox"], select');
                const hasRadio = !!c.querySelector('input[type="radio"]');
                const hasText = !!c.querySelector('input[type="text"], input[type="email"], input[type="tel"], textarea');
                list.push({ question: t.slice(0, 80), required: req, hasSelect, hasRadio, hasText });
            });
            return list;
        }''')
        if page_summary:
            print(f"  📋 [全站文字解析] 預先掌握當前步驟共 {len(page_summary)} 個填答項目：")
            for item in page_summary[:8]:
                req_str = "【必填*】" if item.get("required") else "【選填】"
                ctrl_str = "下拉" if item.get("hasSelect") else ("單選" if item.get("hasRadio") else "文字")
                print(f"     -> {req_str} ({ctrl_str}) {item.get('question')}")
    except Exception as e:
        print(f"  ℹ️ [全站文字解析跳過]: {e}")

    # 1. 上傳履歷與成績單 PDF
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

            if any(k in meta for k in ["transcript", "academic", "grade", "score", "成績"]):
                if transcript_path and os.path.exists(transcript_path):
                    await fi.set_input_files(transcript_path)
                    harness.audit_log.append({"field": "Transcript Upload", "type": "檔案", "value": Path(transcript_path).name, "reason": "個人檔案成績單"})
            elif resume_path and os.path.exists(resume_path):
                await fi.set_input_files(resume_path)
                harness.audit_log.append({"field": "Resume Upload", "type": "檔案", "value": os.path.basename(resume_path), "reason": "個人檔案履歷"})
        except Exception:
            pass

    # 1.5 姓名守衛
    await name_guard_fn(page)

    # 1.8 Workday Multiselect / Prompt 搜尋選單
    try:
        wd_multis = await page.locator("div[data-automation-id='multiselectInputContainer'] input:visible, input[data-uxi-widget-type='selectinput']:visible").all()
        for wmi in wd_multis:
            try:
                w_id = await wmi.get_attribute("id") or ""
                has_tag = ""
                try:
                    tag_loc = wmi.locator("xpath=../..//div[@data-automation-id='promptSelectionLabel']")
                    if await tag_loc.count() > 0:
                        has_tag = (await tag_loc.inner_text()).strip()
                except Exception:
                    pass
                if has_tag:
                    continue
                lbl_el = page.locator(f"label[for='{w_id}']").first if w_id else wmi.locator("xpath=preceding::label[1]").first
                q_text = (await lbl_el.inner_text()).strip() if await lbl_el.count() > 0 else ""
                if not q_text:
                    q_text = await wmi.evaluate("el => el.closest('fieldset, .form-group, div')?.querySelector('legend, label')?.innerText || ''")
                q_text = af_mod.clean_label(q_text)

                rule = af_mod.rule_text(q_text)
                if rule and _is_ask_user(rule[0]):
                    ask_user_fields.append(q_text)
                    uncertain_questions.append(f"需人工輸入（ASK_USER）: {q_text}")
                    continue
                target_val = rule[0] if rule else ("LinkedIn" if any(k in q_text.lower() for k in ["hear", "source", "得知"]) else "")
                if target_val:
                    await wmi.click()
                    await wmi.fill(target_val)
                    await wmi.press("Enter")
                    await asyncio.sleep(0.6)
                    opt = page.locator(f"[role='option']:has-text('{target_val}'), [data-automation-id='promptOption']:has-text('{target_val}')").first
                    if await opt.count() > 0:
                        await opt.click()
                        harness.audit_log.append({"field": q_text[:40], "type": "WorkdayMultiselect", "value": target_val, "reason": "標準事實庫"})
            except Exception:
                pass
    except Exception:
        pass

    # 1.9 Workday 日期欄位 (依 profile.yaml 預計畢業年月動態解析)
    grad_raw = f.get("預計畢業", "").strip()
    m_grad = re.fullmatch(r"(\d{4})-(\d{2})(?:-(\d{2}))?", grad_raw)
    if m_grad:
        grad_y = m_grad.group(1)
        grad_m = m_grad.group(2)
        grad_d = m_grad.group(3) or f"{calendar.monthrange(int(grad_y), int(grad_m))[1]:02d}"
        try:
            m_inps = await page.locator("input[data-automation-id*='dateSectionMonth']:visible").all()
            for minp in m_inps:
                try:
                    container = minp.locator("xpath=ancestor::fieldset[1] | xpath=ancestor::div[contains(@data-automation-id, 'formField')][1]").first
                    dinp = container.locator("input[data-automation-id*='dateSectionDay']:visible").first
                    yinp = container.locator("input[data-automation-id*='dateSectionYear']:visible").first
                    lbl_text = (await container.inner_text()).lower()
                    if any(k in lbl_text for k in ["graduat", "graduation", "畢業"]):
                        if await minp.count() > 0 and not (await minp.input_value()):
                            await minp.fill(grad_m)
                        if await dinp.count() > 0 and not (await dinp.input_value()):
                            await dinp.fill(grad_d)
                        if await yinp.count() > 0 and not (await yinp.input_value()):
                            await yinp.fill(grad_y)
                        harness.audit_log.append({"field": "Graduation Date", "type": "Date", "value": f"{grad_m}/{grad_d}/{grad_y}", "reason": "個人檔案預計畢業時間"})
                except Exception:
                    pass
        except Exception:
            pass

    # 2. 客製化 Combobox 下拉選單
    phone_code = f.get("電話國碼", "")
    combos = await page.locator("input[role='combobox']:visible, [aria-haspopup='listbox']:visible, div.ef-select:visible, div.select-wrapper:visible").all()
    for cb in combos:
        try:
            cid = await cb.get_attribute("id") or ""
            ctrlId = await cb.get_attribute("aria-controls") or ""
            cur_val = (await cb.input_value() or "").strip()

            lbl_id = await cb.get_attribute("aria-labelledby") or ""
            q_text = ""
            if lbl_id:
                lbl_el = page.locator(f"#{lbl_id}").first
                if await lbl_el.count() > 0:
                    q_text = (await lbl_el.inner_text()).strip()
            if not q_text and cid:
                lbl_el = page.locator(f"label[for='{cid}']").first
                if await lbl_el.count() > 0:
                    q_text = (await lbl_el.inner_text()).strip()
            if not q_text:
                q_text = (await cb.get_attribute("aria-label") or await cb.get_attribute("placeholder") or "").strip()
            if not q_text:
                q_text = await cb.evaluate("el => el.closest('.form-group, fieldset, div')?.querySelector('label, [class*=\\'label\\'], legend')?.innerText || ''")
                q_text = af_mod.clean_label(q_text)

            if not q_text or any(ign in q_text for ign in ["代碼", "code"]):
                if cur_val and ((phone_code and phone_code in cur_val) or re.search(r"\+\d{1,3}", cur_val)):
                    continue

            wrapper = cb.locator("xpath=ancestor::div[contains(@class, 'select-wrapper') or contains(@class, 'input-wrapper') or contains(@class, 'ef-select') or contains(@class, 'form-group')][1]").first
            target_wrapper = wrapper if await wrapper.count() > 0 else cb

            remove_tag = target_wrapper.locator("button.remove-tag, span.tag-remove, button[aria-label*='remove' i], *[text()='×']").first
            if await remove_tag.count() > 0 and await remove_tag.is_visible():
                try:
                    await remove_tag.click(force=True)
                    await asyncio.sleep(0.3)
                except Exception:
                    pass

            target_click = target_wrapper if await target_wrapper.count() > 0 else cb
            await target_click.scroll_into_view_if_needed()
            await target_click.click(force=True)
            await asyncio.sleep(0.4)

            list_loc = page.locator(f"#{ctrlId}, ul[role='listbox']:visible, div[role='listbox']:visible, ul.select2-results__options:visible, div.ef-select-dropdown:visible, div[class*='options-container']:visible").first
            if await list_loc.count() == 0 or not await list_loc.is_visible():
                await page.keyboard.press("Escape")
                continue

            opt_nodes = await list_loc.locator("button, [role='option'], li, a, div[class*='option']").all()
            opt_texts = []
            opt_map = {}
            for ob in opt_nodes:
                title = (await ob.get_attribute("title") or "").strip()
                t = (await ob.inner_text()).strip()
                val = title or t
                if val and val not in opt_map:
                    opt_texts.append(val)
                    opt_map[val] = ob

            if not opt_texts:
                await page.keyboard.press("Escape")
                continue

            chosen = af_mod.rule_option(q_text, opt_texts)
            if not chosen:
                rule = af_mod.rule_text(q_text)
                if rule and rule[0] and not _is_ask_user(rule[0]):
                    exp = rule[0].lower()
                    if exp in ("no", "否"):
                        for o in opt_texts:
                            if o in ("不", "否", "No", "False"):
                                chosen = o
                                break
                    elif exp in ("yes", "是"):
                        for o in opt_texts:
                            if o in ("是", "是的", "Yes", "True"):
                                chosen = o
                                break

            if not chosen:
                if any(k in q_text for k in ["條款", "條件", "terms", "condition", "consent", "隱私"]):
                    for o in opt_texts:
                        if any(k in o.lower() for k in ["同意", "agree", "accept"]):
                            chosen = o
                            break
                elif any(k in q_text for k in ["親友", "推薦", "解僱", "出口管制", "董事", "政府", "曾應徵", "conflict", "relative", "criminal", "dismissed"]):
                    for o in opt_texts:
                        if o in ("不", "否", "No", "False"):
                            chosen = o
                            break
                elif any(k in q_text for k in ["上次使用此技能", "上次使用", "last used", "when did you last use"]):
                    for o in opt_texts:
                        if any(k in o for k in ["過去 1 年", "1 年", "past 1 year", "within 1 year", "目前", "current"]):
                            chosen = o
                            break
                else:
                    chosen = resolve_option_func(q_text, opt_texts)

            if chosen and chosen in opt_map:
                print(f"    -> [Combobox 下拉選取] 「{q_text[:30]}」點擊選取: 【{chosen}】")
                await opt_map[chosen].click(force=True)
                await asyncio.sleep(0.3)
                harness.audit_log.append({
                    "field": q_text,
                    "type": "下拉選單 (Combobox)",
                    "value": chosen,
                    "reason": "客製化下拉清單匹配",
                    "status": "PASS",
                })

            await page.keyboard.press("Escape")
            await asyncio.sleep(0.2)
        except Exception:
            pass

    # 2.5 原生 <select> 下拉選單
    selects = await page.locator("select:visible:not([disabled])").all()
    for sel in selects:
        try:
            val = (await sel.input_value() or "").strip()
            if val and val != "0" and val != "-1":
                continue
            raw_q = await sel.evaluate(af_mod.LABEL_JS) or ""
            q_text = af_mod.clean_label(raw_q)
            opts = await sel.locator("option").all()
            opt_texts = [(await o.inner_text()).strip() for o in opts if (await o.inner_text()).strip() and "select" not in (await o.inner_text()).lower()]
            if q_text and opt_texts:
                chosen = af_mod.rule_option(q_text, opt_texts) or resolve_option_func(q_text, opt_texts)
                if chosen:
                    await harness.safe_select_dropdown(sel, chosen, q_text)
                else:
                    is_req = (await sel.get_attribute("required") is not None) or ("*" in raw_q)
                    if is_req:
                        uncertain_questions.append(f"未知必填下拉題: {q_text} (選項: {opt_texts[:5]})")
        except Exception:
            pass

    # 3. 一般文字輸入框
    text_inputs = await page.locator(
        "input[type='text']:visible:not([disabled]):not([role='combobox']):not([aria-haspopup='listbox']):not([aria-autocomplete='list']), "
        "input[type='email']:visible:not([disabled]), input[type='tel']:visible:not([disabled]), "
        "input[type='number']:visible:not([disabled]), input[type='url']:visible:not([disabled]), "
        "input:not([type]):visible:not([disabled]):not([role='combobox']):not([aria-haspopup='listbox'])"
    ).all()
    for inp in text_inputs:
        try:
            if await inp.is_disabled():
                continue
            is_ro = await inp.get_attribute("readonly")
            if is_ro is not None and is_ro.lower() not in ("false", "0"):
                continue
            is_in_select = await inp.evaluate('''el => {
                return !!el.closest('.select-wrapper, .input-wrapper, .ef-select, .select2-container, [role="combobox"], [aria-haspopup="listbox"], [class*="select"]');
            }''')
            role = (await inp.get_attribute("role") or "").lower()
            aria_ctrl = await inp.get_attribute("aria-controls") or ""
            has_popup = (await inp.get_attribute("aria-haspopup") or "").lower()
            cls = (await inp.get_attribute("class") or "").lower()
            if is_in_select or role == "combobox" or has_popup in ("listbox", "true") or aria_ctrl or "select" in cls:
                continue

            placeholder = await inp.get_attribute("placeholder") or ""
            name_attr = await inp.get_attribute("name") or ""
            aria_lbl = await inp.get_attribute("aria-label") or ""
            raw_lbl = ""
            try:
                raw_lbl = await inp.evaluate(af_mod.LABEL_JS) or ""
            except Exception:
                pass
            lbl_text = af_mod.clean_label(raw_lbl)
            meta = f"{lbl_text} {placeholder} {name_attr} {aria_lbl}".strip()

            if any(k in meta.lower() for k in ["given name", "family name", "full name", "first name", "last name", "western script"]):
                await name_guard_fn(page)
                continue

            cur_val = (await inp.input_value() or "").strip()
            if cur_val:
                continue

            rule = af_mod.rule_text(lbl_text)
            val, reason = rule if rule else match_fact_for_text_field(meta)
            if _is_ask_user(val):
                field_desc = lbl_text or meta[:40]
                print(f"    🛑 [ASK_USER] 欄位「{field_desc}」必須由使用者本人填寫，絕不自動填入！")
                ask_user_fields.append(field_desc)
                uncertain_questions.append(f"需人工輸入（ASK_USER）: {field_desc}")
                continue
            if val:
                if val == "N/A" and "social" in reason.lower() and not ((await inp.get_attribute("required") is not None) or ("*" in lbl_text)):
                    continue
                await harness.safe_fill_text(inp, val, lbl_text or meta[:40], reason)
            else:
                is_req = (
                    (await inp.get_attribute("required") is not None)
                    or (await inp.get_attribute("aria-required") == "true")
                    or ("*" in raw_lbl)
                    or ("mandatory" in (await inp.get_attribute("class") or "").lower())
                )
                if is_req and lbl_text:
                    ans, why = af_mod.ask_short_answer(lbl_text, job_info, fallback="")
                    if _is_ask_user(ans):
                        ask_user_fields.append(lbl_text)
                        uncertain_questions.append(f"需人工輸入（ASK_USER）: {lbl_text}")
                    elif ans:
                        await harness.safe_fill_text(inp, ans, lbl_text[:60], why)
                    else:
                        new_ans = ask_open_func(lbl_text, job_info)
                        if _is_ask_user(new_ans):
                            ask_user_fields.append(lbl_text)
                            uncertain_questions.append(f"需人工輸入（ASK_USER）: {lbl_text}")
                        elif new_ans:
                            await harness.safe_fill_text(inp, new_ans, lbl_text[:60], "動態擬定高契合度新回答")
                        else:
                            uncertain_questions.append(f"未知必填文字題: {lbl_text}")
        except Exception:
            pass

    # 4. 多行文本 (Textarea)
    textareas = await page.locator("textarea:visible:not([disabled])").all()
    for ta in textareas:
        try:
            cur_val = (await ta.input_value() or "").strip()
            if cur_val:
                continue
            placeholder = await ta.get_attribute("placeholder") or ""
            name_attr = await ta.get_attribute("name") or ""
            raw_lbl = ""
            try:
                raw_lbl = await ta.evaluate(af_mod.LABEL_JS) or ""
            except Exception:
                pass
            lbl_text = af_mod.clean_label(raw_lbl)
            meta = f"{lbl_text} {placeholder} {name_attr}".strip()

            rule = af_mod.rule_text(lbl_text)
            val, reason = rule if rule else match_fact_for_text_field(meta)
            if _is_ask_user(val):
                field_desc = lbl_text or meta[:40]
                ask_user_fields.append(field_desc)
                uncertain_questions.append(f"需人工輸入（ASK_USER）: {field_desc}")
                continue
            if val:
                await harness.safe_fill_text(ta, val, lbl_text or meta[:40], reason)
            else:
                is_req = (
                    (await ta.get_attribute("required") is not None)
                    or (await ta.get_attribute("aria-required") == "true")
                    or ("*" in raw_lbl)
                    or ("mandatory" in (await ta.get_attribute("class") or "").lower())
                )
                if is_req and lbl_text:
                    ans = ask_open_func(lbl_text, job_info)
                    if _is_ask_user(ans):
                        ask_user_fields.append(lbl_text)
                        uncertain_questions.append(f"需人工輸入（ASK_USER）: {lbl_text}")
                    elif ans:
                        await harness.safe_fill_text(ta, ans, lbl_text[:60], "動態擬定開放性回答")
                    else:
                        uncertain_questions.append(f"未知必填申論題: {lbl_text}")
        except Exception:
            pass

    # 5. 處理單選題群組 (Radio Groups) - 依 name 屬性分組，相容所有 ATS (含 SuccessFactors、Workday)
    radio_inputs = await page.locator("input[type='radio']:visible").all()
    grouped_radios = {}
    for rad in radio_inputs:
        r_name = await rad.get_attribute("name") or await rad.get_attribute("id")
        if r_name:
            grouped_radios.setdefault(r_name, []).append(rad)

    for r_name, radios in grouped_radios.items():
        try:
            is_any_checked = False
            for r in radios:
                if await r.is_checked():
                    is_any_checked = True
                    break
            if is_any_checked:
                continue

            first_rad = radios[0]
            q_text = await af_mod.radio_group_label(first_rad)
            if not q_text:
              q_text = await page.evaluate(r'''el => {
                let tr = el.closest('tr');
                if (tr) {
                    let th = tr.querySelector('th, td:first-child, .rcmLabel');
                    if (th && th !== el.closest('td')) return th.innerText.trim();
                    let full = tr.innerText.replace(/\s+/g, ' ').trim();
                    return full;
                }
                let container = el.closest('fieldset, .form-group, .rcmFormElement, div[role="radiogroup"], div');
                if (container) {
                    let label = container.querySelector('label:first-child, legend, .control-label, [id*="label"]');
                    if (label) return label.innerText.trim();
                }
                return "";
              }''', first_rad)
            q_text = af_mod.clean_label(q_text)

            opts = []
            opt_map = {}
            for rad in radios:
                r_id = await rad.get_attribute("id") or ""
                l_txt = ""
                if r_id:
                    lbl = page.locator(f"label[for='{r_id}']").first
                    if await lbl.count() > 0:
                        l_txt = (await lbl.inner_text()).strip()
                if not l_txt:
                    lbl = rad.locator("xpath=following-sibling::label | xpath=ancestor::label").first
                    if await lbl.count() > 0:
                        l_txt = (await lbl.inner_text()).strip()
                if not l_txt:
                    l_txt = (await rad.get_attribute("value") or "").strip()
                if l_txt:
                    opts.append(l_txt)
                    opt_map[l_txt] = rad

            if q_text and opts:
                chosen = af_mod.rule_option(q_text, opts) or resolve_option_func(q_text, opts)
                if not chosen:
                    q_low = q_text.lower()
                    if any("credit-bearing" in o.lower() for o in opts) and f.get("學分實習") == "Yes":
                        for o in opts:
                            if "credit-bearing" in o.lower() and "non" not in o.lower():
                                chosen = o
                                break
                    elif any(k in q_low for k in ["18 years", "legal age", "authorized to work", "legally", "full time"]):
                        want = "yes" if f.get("可否無需協辦即工作", "Yes").lower() == "yes" else "no"
                        for o in opts:
                            if o.lower() in [want, "true" if want == "yes" else "false", "agree"]:
                                chosen = o
                                break
                    elif any(k in q_low for k in ["sponsorship", "require visa", "previously worked", "relatives", "conflict", "convicted"]):
                        want = "yes" if ("sponsor" in q_low or "visa" in q_low) and f.get("需要雇主協辦工作許可", "No").lower() == "yes" else "no"
                        for o in opts:
                            if o.lower() in [want, "true" if want == "yes" else "false", "disagree"]:
                                chosen = o
                                break

                if chosen and chosen in opt_map:
                    await harness.safe_check_radio(opt_map[chosen], chosen, q_text[:50], "標準事實庫/RadioGroup")
                else:
                    uncertain_questions.append(f"未知單選題: {q_text[:60]} (選項: {opts})")
        except Exception as e:
            print(f"  ⚠️ 處理 RadioGroup ({r_name}) 異常: {e}")

    # 5.1 處理自訂單選群組 (div[role='radiogroup'])
    custom_rgs = await page.locator("div[role='radiogroup']:visible").all()
    for rg in custom_rgs:
        try:
            if await rg.locator("[aria-checked='true'], input:checked").count() > 0:
                continue
            txt = (await rg.inner_text()).strip()
            label_id = await rg.get_attribute("aria-labelledby") or ""
            label_text = await page.evaluate("(id) => id ? document.getElementById(id)?.innerText : ''", label_id) if label_id else ""
            full_q = (label_text + " " + txt).lower()

            target_opt = "Yes"
            rule = af_mod.rule_text(label_text or txt.splitlines()[0] if txt else label_text)
            if rule and rule[0] in ("Yes", "No"):
                target_opt = rule[0]
            elif "credit-bearing" in txt.lower() and f.get("學分實習") == "Yes":
                target_opt = "Credit-bearing"
            elif any(k in full_q for k in ["sponsorship", "require visa"]):
                target_opt = f.get("需要雇主協辦工作許可", "No")
            elif any(k in full_q for k in ["relatives", "conflict", "convicted", "previously worked", "friend", "family", "directorship", "side business"]):
                target_opt = "No"
            elif any(k in full_q for k in ["authorized", "18 years", "legal age"]):
                target_opt = f.get("可否無需協辦即工作", "Yes")

            await page.evaluate('''([rgEl, target]) => {
                let items = rgEl.querySelectorAll(".globalRadio, .radioCheck, [role='radio'], label");
                for (let it of items) {
                    if (it.innerText && it.innerText.trim().toLowerCase() === target.toLowerCase()) {
                        it.click();
                        let span = it.querySelector("span[id*='_radio']");
                        if (span) span.click();
                        break;
                    }
                }
            }''', [await rg.element_handle(), target_opt])
        except Exception:
            pass

    # 步驟結束前，再次呼叫 NameGuard 確保姓名零瑕疵
    await name_guard_fn(page)

    # 6. 處理核取方塊 (Checkboxes: 僅限同意聲明與已驗證技能)
    # 不限定 :visible，因為許多系統 (如 Darwinbox, Workday) 將原生 checkbox 設為 opacity:0 或由自訂容器包覆
    checkboxes = await page.locator("input[type='checkbox']").all()
    for cb in checkboxes:
        try:
            if await cb.is_checked():
                continue
            c_id = await cb.get_attribute("id") or ""
            lbl = page.locator(f"label[for='{c_id}']").first if c_id else cb.locator("xpath=following-sibling::label | xpath=ancestor::label").first
            lbl_text = (await lbl.inner_text()).strip() if await lbl.count() > 0 else ""
            if not lbl_text:
                lbl_text = (await cb.locator("xpath=..").inner_text()).strip()
            lbl_low = lbl_text.lower()
            if _needs_user_consent(lbl_text):
                job_info.setdefault("_ask_user_fields", []).append(
                    f"同意書需本人確認（背景調查／體檢／AI 聲明）: {lbl_text[:60]}")
                harness.audit_log.append({"field": lbl_text[:50], "type": "Checkbox",
                                          "value": "SKIPPED", "reason": "同意書一律由使用者本人勾選"})
                continue
            if any(k in lbl_low for k in ["agree", "consent", "privacy", "acknowledge", "terms", "certify", "confirm", "data protection"]):
                await cb.check(force=True)
                harness.audit_log.append({"field": lbl_text[:50], "type": "Checkbox", "value": "Checked", "reason": "條款/隱私聲明同意"})
            elif SKILL_REGEX.search(lbl_low):
                await cb.check(force=True)
                harness.audit_log.append({"field": lbl_text[:50], "type": "Checkbox", "value": "Checked", "reason": "候選人核心技能庫"})
        except Exception:
            pass

    # 針對包含 consent / mandatory / privacy 的自訂元件直接執行 JavaScript 點擊
    try:
        await page.evaluate("""() => {
            // 跟 Python 端的 NEVER_CHECK 同一份名單：背景調查／體檢／AI 聲明一律不碰。
            const NEVER = /background\\s*(check|screening|verification)|background\\s*investigation|credit\\s*(check|report)|criminal\\s*(record|history|check)|police\\s*(check|clearance)|conviction|vetting|drug\\s*(test|screen)|medical\\s*(exam|check|screening)|health\\s*(screening|declaration)|reference\\s*check|right\\s*to\\s*work\\s*check|did\\s*not\\s*use\\s*(any\\s*)?ai|without\\s*(the\\s*)?(use\\s*of\\s*)?ai|no\\s*ai\\s*(tools?|assistance)|背景調查|背景调查|背景審查|體檢|健康檢查|犯罪紀錄|良民證|信用查核|徵信|未使用.{0,4}AI/i;
            document.querySelectorAll("input[type='checkbox']").forEach(cb => {
                if (!cb.checked) {
                    const parentText = cb.parentElement ? cb.parentElement.innerText : '';
                    const labelText = cb.id ? (document.querySelector(`label[for='${cb.id}']`)?.innerText || '') : '';
                    const allText = (parentText + ' ' + labelText).toLowerCase();
                    if (NEVER.test(allText)) { return; }
                    if (/consent|terms|privacy|agree|acknowledge|policy|data protection/i.test(allText)) {
                        cb.checked = true;
                        cb.dispatchEvent(new Event('change', { bubbles: true }));
                        cb.dispatchEvent(new Event('input', { bubbles: true }));
                        if (cb.parentElement) cb.parentElement.click();
                    }
                }
            });
            document.querySelectorAll("label, span, div, p").forEach(el => {
                const txt = el.innerText || '';
                if (NEVER.test(txt)) { return; }
                if (/I have read the Terms|consent to the collection|Consent check is mandatory/i.test(txt)) {
                    const cb = el.querySelector("input[type='checkbox']") || el.closest("label")?.querySelector("input[type='checkbox']");
                    if (cb && !cb.checked) {
                        cb.click();
                    } else if (!cb && (el.tagName === 'LABEL' || el.getAttribute('role') === 'checkbox')) {
                        el.click();
                    }
                }
            });
        }""")
    except Exception:
        pass

    return uncertain_questions


async def dismiss_consent(page) -> bool:
    """2026-11-13：cookie／隱私權彈窗會擋住後面的表單（dsm-firmenich 就卡在這）。
    隱私優先：有「拒絕／只接受必要」就選它；只有確認鍵（OK、Got it、I understand）的通知才按；絕不按「全部接受」。"""
    reject = page.locator(
        "button:has-text('Reject all'):visible, button:has-text('Reject All'):visible, button:has-text('Decline'):visible, "
        "button:has-text('Only necessary'):visible, button:has-text('Necessary only'):visible, button:has-text('Use necessary cookies only'):visible, "
        "button:has-text('Reject'):visible, button:has-text('拒絕'):visible, button:has-text('僅必要'):visible, button:has-text('只接受必要'):visible"
    ).first
    try:
        if await reject.count() > 0:
            await reject.click(timeout=3000)
            await asyncio.sleep(1)
            return True
        ack = page.locator("[role='dialog'][aria-modal='true']:visible").locator(
            "button:text-is('OK'), button:text-is('Ok'), button:has-text('Got it'), button:has-text('I understand'), "
            "button:has-text('Close'), button:text-is('確定'), button:has-text('我知道了')").first
        if await ack.count() > 0:
            await ack.click(timeout=3000)
            await asyncio.sleep(1)
            return True
    except Exception:
        pass
    return False


async def run_external_apply(page, job_info: dict, dry_run: bool = False, trace_session=None) -> bool:
    """
    外部求職網站通用多步驟自動投遞入口。
    """
    url = page.url
    try:
        html_snippet = (await page.content())[:5000]
    except Exception:
        html_snippet = ""
    platform = detect_ats_platform(url, html_snippet)
    print(f"  🤖 [ExternalApplyAgent] 啟動外部投遞代理 | 平台: {platform.upper()} | 網址: {url}")

    filled_records = []
    job_info["_ask_user_fields"] = []
    fh_cls = _get_sym("FormHarness", "form_harness")
    resolve_opt_fn = _get_sym("resolve_option", "shared_apply_core")
    ask_open_fn = _get_sym("ask_claude_or_local_fallback", "shared_apply_core")
    escalate_fn = _get_sym("escalate_unverified_job_to_gemini", "shared_apply_core")
    record_ans_fn = _get_sym("record_application_answers", "shared_apply_core")

    harness = fh_cls(page, job_info, trace_session=trace_session, audit_records=filled_records)
    jid = str(job_info.get("jobId", "external"))
    apply_clicks = 0

    for step in range(1, 13):
        await asyncio.sleep(2)
        await dismiss_consent(page)

        # 0. 檢查職缺是否已下架 / 關閉
        try:
            cur_url = page.url.lower()
            if any(k in cur_url for k in ["errorpage", "errortype=exception", "error-page", "not-allowed", "/error"]):
                print(f"  🚫 [ExternalApplyAgent] 網址導向錯誤頁面 ({cur_url[:60]})，職缺已失效！")
                _mark_job_status(jid, "closed", "ATS 網址導向錯誤頁面，職缺已下架")
                return "closed"

            body_text = (await page.locator("body").inner_text()).lower()
            if any(k in body_text for k in [
                "page not found",
                "an error has occurred",
                "doesn't exist",
                "does not exist",
                "頁面不存在",
                "页面不存在",
                "尋找的頁面不存在",
                "搜索的页面不存在",
                "no longer available",
                "no longer accepting",
                "position has been filled",
                "posting has expired",
                "has expired",
                "job posting is closed",
                "not currently accepting",
                "an error occurred while processing your request",
                "errortype=exception",
            ]):
                print("  🚫 [ExternalApplyAgent] 偵測到職缺已關閉或下架！")
                _mark_job_status(jid, "closed", "ATS 顯示職缺已下架或關閉")
                return "closed"
        except Exception:
            pass

        # 1. 檢查是否已送出成功
        if await check_submission_success(page):
            print("  🎉 [ExternalApplyAgent] 偵測到申請完成確認畫面！")
            if filled_records:
                record_ans_fn(job_info, filled_records)
            return True

        # 2. 檢查是否卡在登入 / 建帳號牆
        login_res = await handle_login_wall(page, harness, job_info=job_info)
        if login_res == "needs_account":
            print("  🔐 [ExternalApplyAgent] 需登入/OTP/人工建帳號，標記 needs_account！")
            _mark_job_status(jid, "needs_account", f"外部系統 ({platform}) 需帳號登入或 OTP: {url}")
            return False

        # 3. 檢查是否遇到 CAPTCHA / 反爬蟲阻擋
        captcha_reason = await detect_captcha_or_block(page)
        if captcha_reason:
            print(f"  🛑 [觸發人機驗證] 偵測到 {captcha_reason}，立即停止該職缺自動化並保留分頁供人工處理！")
            _mark_job_status(jid, "needs_user", f"遇到人機驗證 ({captcha_reason})，分頁已保留供人工完成: {page.url}")
            return False

        # 4. 展開所有摺疊區塊
        expand_all = page.locator("a:has-text('Expand all sections'):visible, button:has-text('Expand all sections'):visible, [role='button']:has-text('Expand all sections'):visible").first
        if await expand_all.count() > 0:
            try:
                await expand_all.click()
                await asyncio.sleep(1)
            except Exception:
                pass

        # 填寫當前步驟所有表單欄位
        uncertain = await fill_external_step(page, job_info, harness, resolve_opt_fn, ask_open_fn)
        if job_info.get("_ask_user_fields"):
            ask_desc = ", ".join(job_info["_ask_user_fields"])
            print(f"  🛑 [ASK_USER] 遇到不可自動填寫欄位（{ask_desc}），停止送出並標記 needs_user！")
            if not dry_run:
                _mark_job_status(jid, "needs_user", f"需人工輸入（證件號碼 / ASK_USER）：{ask_desc}")
            return False
        if uncertain:
            print(f"  ⚠️ [ExternalApplyAgent] 發現無法 100% 確定的必填題目: {uncertain}")
            await escalate_fn(page, job_info, uncertain, filled_records, trace_session=trace_session)
            return False

        # 若有子卡片先點擊 Save 關閉子卡片
        sub_save = page.locator("button[data-test='save-entry']:visible, [data-test='modal-save']:visible, button:text-is('Save'):visible").first
        if await sub_save.count() > 0:
            try:
                await sub_save.click()
                await asyncio.sleep(1)
            except Exception:
                pass

        # 4.5. 視覺阻擋排除
        consent_btn = page.locator(
            "button:has-text('我同意'):visible, button:has-text('同意'):visible, "
            "button:has-text('I agree'):visible, button:has-text('I Agree'):visible, "
            "button:has-text('Accept'):visible, button:has-text('Accept All'):visible, "
            "button:has-text('Accept all'):visible, button:has-text('Allow all'):visible, "
            "button:has-text('Got it'):visible, button:has-text('了解'):visible, "
            "button:has-text('確認'):visible, button:has-text('確定'):visible, "
            "button:has-text('Confirm'):visible, a:has-text('我同意'):visible, a:has-text('I agree'):visible"
        ).first
        if await consent_btn.count() > 0 and await consent_btn.is_visible():
            c_txt = (await consent_btn.inner_text()).strip()
            print(f"  🛡️ [視覺破障] 偵測到畫面阻擋/協議彈窗，點擊「{c_txt}」解鎖主表單...")
            try:
                await consent_btn.click(force=True, timeout=5000)
                await asyncio.sleep(3)
            except Exception:
                pass

        # 5. 尋找最終送出按鈕或下一步按鈕
        submit_btn = page.locator(
            "[data-test='footer-submit'] button:visible, "
            "[data-test='footer-submit']:visible, "
            "spl-button:has-text('Submit'):visible, "
            "oc-button:has-text('Submit'):visible, "
            ".actions input[type='submit']:visible, "
            "button[type='submit']:has-text('Submit'):visible, "
            "button:has-text('Submit Application'):visible, "
            "button:has-text('Submit application'):visible, "
            "button[data-test='submit-application']:visible, "
            "button[data-testid='mnkt-button'][data-type='primary']:has-text('Apply now'):visible, "
            "button:has-text('Send application'):visible, "
            "button:has-text('Submit'):visible, "
            "input[type='submit'][value*='Submit' i]:visible, "
            "button:has-text('送出'):visible, "
            "button:has-text('提交'):visible, "
            "button:has-text('提交申請'):visible, "
            "button#submit-btn:visible, "
            "[id*='_submitBtn']:visible, "
            "[data-automation-id='submitButton']:visible, "
            "[data-automation-id*='submit' i]:visible, "
            "[role='button']:text-is('Submit'):visible"
        ).last

        next_btn = page.locator(
            "button:has-text('Next'):visible, "
            "button:has-text('Continue'):visible, "
            "button:has-text('Save and Continue'):visible, "
            "button:has-text('Save & Continue'):visible, "
            "button:has-text('Review'):visible, "
            "button:has-text('下一步'):visible, "
            "button:has-text('繼續'):visible, "
            "[role='button']:text-is('Next'):visible, "
            "[role='button']:has-text('Next'):visible, "
            "button[data-automation-id*='next' i]:visible, "
            "button[data-automation-id*='bottom-navigation-next-button']:visible, "
            "button[data-automation-id='saveAndContinueButton']:visible"
        ).first

        if await submit_btn.count() == 0 and await next_btn.count() == 0:
            for frame in page.frames:
                try:
                    f_sub = frame.locator("button[type='submit']:visible, button:has-text('Submit'):visible, button:has-text('送出'):visible, button:has-text('提交'):visible").last
                    if await f_sub.count() > 0:
                        submit_btn = f_sub
                        break
                    f_nxt = frame.locator("button:has-text('Next'):visible, button:has-text('Continue'):visible, button:has-text('下一步'):visible").first
                    if await f_nxt.count() > 0:
                        next_btn = f_nxt
                        break
                except Exception:
                    pass

        has_nav = (await submit_btn.count() > 0) or (await next_btn.count() > 0)
        form_fields = await page.locator("input[type='email']:visible, input[type='tel']:visible, input[type='file'], textarea:visible").count()
        if not has_nav and form_fields == 0 and apply_clicks < 5:
            modal_choice = page.locator(
                "[data-automation-id='useMyLastApplication']:visible, [data-automation-id='applyManually']:visible, "
                "[data-automation-id='autofillWithResume']:visible, "
                "a:has-text('Use My Last Application'):visible, button:has-text('Use My Last Application'):visible, "
                "a:has-text('Apply Manually'):visible, button:has-text('Apply Manually'):visible, "
                "a:has-text('手動應徵'):visible, button:has-text('手動應徵'):visible, "
                "a:has-text('Autofill with Resume'):visible, button:has-text('Autofill with Resume'):visible, "
                "a:has-text('以履歷自動填寫'):visible, button:has-text('以履歷自動填寫'):visible"
            ).first

            if await modal_choice.count() > 0:
                apply_btn = modal_choice
            else:
                apply_btn = page.locator(
                    "button:has-text(\"I'm interested\"):visible, a:has-text(\"I'm interested\"):visible, "
                    "[data-automation-id='adventureButton']:visible, "
                    "a:has-text('Apply now'):visible, button:has-text('Apply now'):visible, "
                    "a:has-text('Apply Now'):visible, button:has-text('Apply Now'):visible, "
                    "a:text-is('Apply'):visible, button:text-is('Apply'):visible, "
                    "[role='button']:text-is('Apply'):visible, [role='button']:has-text('Apply Now'):visible, "
                    "a:has-text('Apply to Position'):visible, button:has-text('Apply to Position'):visible, "
                    "a:has-text('Apply for this job'):visible, button:has-text('Apply for this job'):visible, "
                    "a:has-text('立即申請'):visible, button:has-text('立即申請'):visible, "
                    "a:has-text('立即投递'):visible, button:has-text('立即投递'):visible, "
                    "a:has-text('申請'):visible, button:has-text('申請'):visible, "
                    "a:has-text('應徵'):visible, button:has-text('應徵'):visible, "
                    "a:text-matches('^\\s*(apply|申請|应聘|投递|應徵)', 'i'):visible, button:text-matches('^\\s*(apply|申請|应聘|投递|應徵)', 'i'):visible, "
                    "[role='button']:text-matches('^\\s*(apply|申請|應徵)', 'i'):visible"
                ).first

            if await apply_btn.count() > 0:
                apply_clicks += 1
                btn_txt = (await apply_btn.inner_text()).strip()
                print(f"  👉 [ExternalApplyAgent] 職缺介紹頁，先按「{btn_txt[:20]}」進入表單 (第 {apply_clicks}/5 次)")
                try:
                    target_attr = await apply_btn.get_attribute("target") or ""
                    if "_blank" in target_attr:
                        async with page.context.expect_page(timeout=6000) as np_info:
                            await apply_btn.click()
                        new_page = await np_info.value
                        await new_page.wait_for_load_state("domcontentloaded")
                        page = new_page
                        harness.page = page
                    else:
                        await apply_btn.click()
                        await asyncio.sleep(3)
                        await page.wait_for_load_state("domcontentloaded")
                except Exception:
                    try:
                        await apply_btn.click()
                    except Exception:
                        pass
                await asyncio.sleep(3)
                continue

        if await submit_btn.count() > 0 and await submit_btn.is_visible():
            await harness.auto_correct_pre_submit()
            is_safe, _, violations = await harness.verify_pre_submit_invariants()
            if not is_safe:
                print(f"  🛑 [ExternalApplyAgent SubmitGuard 攔截] {violations}")
                await escalate_fn(page, job_info, violations, filled_records, trace_session=trace_session)
                return False

            if dry_run:
                print("  🧪 [DRY RUN] 外部表單門禁審查通過，模擬模式下不點擊最終送出。")
                return True

            btn_txt = (await submit_btn.inner_text()).strip()
            print(f"  🚀 [ExternalApplyAgent] SubmitGuard 通過，點擊「{btn_txt}」送出申請！")
            await submit_btn.scroll_into_view_if_needed()
            await submit_btn.click()
            await asyncio.sleep(6)

            try:
                _shot = APPLYKIT_DIR / "debug"
                _shot.mkdir(parents=True, exist_ok=True)
                await page.screenshot(path=str(_shot / f"post_submit_step{step}.png"))
            except Exception:
                pass

            if await check_submission_success(page):
                print("  🎉 [ExternalApplyAgent] 確認送出成功！")
                record_ans_fn(job_info, filled_records)
                return True

            err_loc = page.locator(".errorMessage:visible, .rcmError:visible, [aria-invalid='true']:visible, .alert-danger:visible, .error:visible")
            if await err_loc.count() > 0:
                err_texts = [t.strip() for t in await err_loc.all_inner_texts() if t.strip()]
                if err_texts:
                    print(f"  ⚠️ 表單驗證紅字錯誤: {err_texts}")
            continue

        elif await next_btn.count() > 0 and await next_btn.is_visible():
            btn_txt = (await next_btn.inner_text()).strip()
            print(f"  -> [步驟 {step}] 點擊「{btn_txt}」前往下一頁...")
            await next_btn.scroll_into_view_if_needed()
            await next_btn.click()
            await asyncio.sleep(3)
            continue

        else:
            if step <= 3 and apply_clicks < 4:
                await asyncio.sleep(4)
                continue
            print(f"  ⚠️ [ExternalApplyAgent] 第 {step} 步未找到 Next 或 Submit 按鈕，轉交人工審查。")
            await escalate_fn(
                page, job_info, [f"外部系統 ({platform}) 第 {step} 步找不到下一步或送出按鈕: {url}"], filled_records, trace_session=trace_session
            )
            return False

    return False


async def apply_single_external_job(context, job: dict, dry_run: bool = False) -> bool:
    """針對單一外部職缺執行分頁建立、導航、表單求解與送出，完畢後依狀態關閉或保留分頁。"""
    jid = str(job.get("jobId", "external"))
    url = job.get("externalUrl") or job.get("url") or job.get("linkedin_url")
    t_start = time.time()
    ok = False
    trace = tracer.start_trace(job)
    page = await context.new_page()
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=45000)
        await asyncio.sleep(2)
        if "linkedin.com/jobs" in page.url.lower():
            target = await page.evaluate("""() => {
                const a = [...document.querySelectorAll('main a[href*="/safety/go/"], main a[aria-label*="company website" i], main a[aria-label*="公司網站"]')]
                    .find(e => !e.closest('aside'));
                if (!a) return '';
                try { const u = new URL(a.href); return u.searchParams.get('url') || a.href; } catch (e) { return a.href; }
            }""")
            if target and "linkedin.com" not in target:
                print(f"  ↪️ 公司申請頁：{target[:100]}")
                await page.goto(target, wait_until="domcontentloaded", timeout=45000)
                await asyncio.sleep(3)
        if "linkedin.com/jobs" in page.url.lower():
            topcard = page.locator(".jobs-unified-top-card, .job-details-jobs-unified-top-card__container--two-pane, .topcard").first
            apply_btn = topcard.locator("a:has-text('應徵'), button:has-text('應徵'), a:has-text('Apply'), button:has-text('Apply')").first
            if await apply_btn.count() > 0 and await apply_btn.is_visible():
                try:
                    async with context.expect_page(timeout=8000) as np_info:
                        await apply_btn.click()
                    ext_p = await np_info.value
                    await page.close()
                    page = ext_p
                    await page.wait_for_load_state("domcontentloaded")
                    await asyncio.sleep(2)
                except Exception:
                    cont_btn = page.locator("a:has-text('Continue'), button:has-text('Continue'), a:has-text('繼續')").first
                    if await cont_btn.count() > 0 and await cont_btn.is_visible():
                        try:
                            async with context.expect_page(timeout=8000) as np_info2:
                                await cont_btn.click()
                            ext_p = await np_info2.value
                            await page.close()
                            page = ext_p
                            await page.wait_for_load_state("domcontentloaded")
                            await asyncio.sleep(2)
                        except Exception:
                            pass

        if "linkedin.com" in page.url.lower():
            duration_sec = round(time.time() - t_start, 1)
            closed = await page.locator("text=/No longer accepting applications|Not currently accepting applications|不再接受應徵/i").count()
            if closed:
                _mark_job_status(jid, "closed", "LinkedIn 顯示已停止收件")
                _safe_update_job_duration(jid, duration_sec, status="closed", note="LinkedIn 顯示已停止收件")
            else:
                _mark_job_status(jid, "failed", "無法取得公司申請頁網址")
            trace.finish(status="NO_EXTERNAL_URL")
            return False

        ok = await run_external_apply(page, job, dry_run=dry_run, trace_session=trace)
        duration_sec = round(time.time() - t_start, 1)
        if ok == "closed":
            _safe_update_job_duration(jid, duration_sec, status="closed", note="ATS 職缺已下架或關閉")
            trace.finish(status="CLOSED")
            ok = True
        elif ok:
            if not dry_run:
                _mark_job_status(jid, "applied", "ExternalApplyAgent")
                _safe_update_job_duration(jid, duration_sec, status="applied")
                print(f"  ⏱️ [投遞計時] 職缺 {jid} 投遞成功，耗時 {duration_sec} 秒。")
            trace.finish(status="APPLIED")
        else:
            _safe_update_job_duration(jid, duration_sec, status="needs_account", note="未送出或需帳號/驗證碼")
            trace.finish(status="FAILED_OR_ESCALATED")
    except Exception as e:
        duration_sec = round(time.time() - t_start, 1)
        _safe_update_job_duration(jid, duration_sec, status="pending", note=f"異常: {str(e)[:100]}")
        print(f"  ⚠️ 外部職缺處理異常: {str(e)[:300]}")
        trace.finish(status="ERROR", summary={"error": str(e)[:2000]})
        _mark_job_status(jid, "failed", f"[本地放棄] 外部 agent 執行出錯：{str(e).splitlines()[0][:120]}")
    finally:
        if ok:
            try:
                await page.close()
            except Exception:
                pass
        else:
            print("  📌 [分頁保留] 職缺尚未送出或需人工/帳號確認，分頁保留於瀏覽器中。")
    return ok


def _is_excluded_company(company: str, exclude_companies: list[str]) -> bool:
    """三支檔案各自寫一份比對會漂移，一律轉給 applykit_profile 的官方版。"""
    return applykit_profile.is_excluded_company(company, exclude_companies)


async def process_queue(
    context,
    limit: int | None = None,
    dry_run: bool = False,
    concurrency: int = 3,
    jobs: list[dict] | None = None,
) -> int:
    """讀取待投遞外部職缺（或接受傳入 jobs 清單）並以安全並發處理。"""
    import collections
    from urllib.parse import urlparse

    cfg = _safe_search_config()
    eff_limit = int(limit if limit is not None else (cfg.get("daily_limit") or 20))
    exclude_companies = list(cfg.get("exclude_companies") or [])
    min_fit = int(cfg.get("min_fit") or 4)

    if eff_limit <= 0:
        print("投遞上限為 0，略過外部 ATS 投遞。")
        return 0

    queue: list[dict] = []
    if jobs is not None:
        for j in jobs:
            if _is_excluded_company(j.get("company", ""), exclude_companies):
                continue
            if j.get("fit") is not None and int(j.get("fit") or 0) < min_fit:
                continue
            queue.append(dict(j))
    else:
        if EXTERNAL_QUEUE_FILE.exists():
            try:
                queue = json.loads(EXTERNAL_QUEUE_FILE.read_text(encoding="utf-8")) or []
            except Exception:
                queue = []
        queue = [j for j in queue if not _is_excluded_company(j.get("company", ""), exclude_companies)]
        seen = {str(j.get("jobId")) for j in queue}

        if STATE_FILE.exists():
            try:
                st = json.loads(STATE_FILE.read_text(encoding="utf-8"))
                for jid, j in (st.get("jobs") or {}).items():
                    if str(jid) in seen or not isinstance(j, dict):
                        continue
                    if j.get("status") != "pending":
                        continue
                    chs = j.get("channels") or []
                    is_ext = j.get("applyType") == "external" or "external" in chs or bool(j.get("externalUrl"))
                    if not is_ext:
                        continue
                    if _is_excluded_company(j.get("company", ""), exclude_companies):
                        continue
                    if int(j.get("fit") or 0) < min_fit:
                        continue
                    queue.append({
                        "jobId": str(jid),
                        "company": j.get("company", ""),
                        "title": j.get("title", ""),
                        "url": j.get("externalUrl") or j.get("url") or f"https://www.linkedin.com/jobs/view/{jid}/",
                        "linkedin_url": j.get("url") or f"https://www.linkedin.com/jobs/view/{jid}/",
                        "fit": int(j.get("fit") or 0),
                    })
                    seen.add(str(jid))
            except Exception as e:
                print(f"從 state.json 補外部職缺失敗: {e}")

        try:
            from db_manager import query_jobs
            pending_ext = query_jobs(status="pending", apply_type="external") or []
            extra = [
                j for j in pending_ext
                if str(j.get("jobId")) not in seen
                and not _is_excluded_company(j.get("company", ""), exclude_companies)
            ]
            extra.sort(key=lambda j: -int(j.get("fit") or 0))
            url_regex = re.compile(r"https?://[^\s)\]）一-鿿]+")
            for j in extra:
                jid = str(j["jobId"])
                note = str(j.get("note") or "")
                note_urls = [u.split("%EF%BC%88")[0] for u in url_regex.findall(note) if "linkedin.com" not in u]
                portal_url = note_urls[0] if note_urls else (j.get("url") or f"https://www.linkedin.com/jobs/view/{jid}/")
                queue.append({
                    "jobId": jid,
                    "company": j.get("company"),
                    "title": j.get("title"),
                    "url": portal_url,
                    "linkedin_url": f"https://www.linkedin.com/jobs/view/{jid}/",
                    "fit": int(j.get("fit") or 0),
                })
        except Exception:
            pass

    if not queue:
        print("外部投遞佇列目前為空。")
        return 0

    queue.sort(key=lambda j: (0 if "linkedin.com" not in str(j.get("externalUrl") or j.get("url") or "").lower() else 1, -int(j.get("fit") or 0)))

    target_jobs = queue[:eff_limit]
    remaining = queue[eff_limit:]
    print(f"🤖 [ExternalApplyAgent] 佇列共 {len(queue)} 筆外部職缺，本輪處理 {len(target_jobs)} 筆 (並發上限: {concurrency})...")

    global_sem = asyncio.Semaphore(max(1, concurrency))
    domain_sems = collections.defaultdict(lambda: asyncio.Semaphore(1))

    async def _worker(idx: int, job: dict) -> bool:
        jid = str(job.get("jobId", "external"))
        url = job.get("externalUrl") or job.get("url") or job.get("linkedin_url")
        try:
            domain = urlparse(url).netloc.lower()
            if "linkedin.com" in domain or not domain:
                domain = f"linkedin_{jid}"
        except Exception:
            domain = f"unknown_{jid}"

        async with global_sem:
            async with domain_sems[domain]:
                if not _claim_job(jid, "external-agent"):
                    return False
                print("\n==========================================")
                print(f"處理外部職缺 ({idx+1}/{len(target_jobs)}): {job.get('company')} - {job.get('title')} [網域: {domain}]")
                print(f"網址: {url}")
                return await apply_single_external_job(context, job, dry_run=dry_run)

    tasks = [_worker(i, j) for i, j in enumerate(target_jobs)]
    results = await asyncio.gather(*tasks)
    success_count = sum(1 for r in results if r)

    tracer.flush()
    if not dry_run and jobs is None:
        _atomic_write_json(EXTERNAL_QUEUE_FILE, remaining)
    return success_count


async def run_external_batch(
    jobs: list[dict] | None = None,
    limit: int | None = None,
    dry_run: bool = False,
    concurrency: int = 3,
) -> int:
    """提供 scan.py 呼叫的批次外部投遞入口；dry_run 或無職缺時不啟動瀏覽器。"""
    cfg = _safe_search_config()
    eff_limit = int(limit if limit is not None else (cfg.get("daily_limit") or 20))
    if eff_limit <= 0:
        return 0
    if jobs is not None:
        exclude_companies = list(cfg.get("exclude_companies") or [])
        min_fit = int(cfg.get("min_fit") or 4)
        filtered = [
            j for j in jobs
            if not _is_excluded_company(j.get("company", ""), exclude_companies)
            and (j.get("fit") is None or int(j.get("fit") or 0) >= min_fit)
        ][:eff_limit]
        if not filtered:
            print("沒有符合條件的外部 ATS 待投遞職缺。")
            return 0
        if dry_run:
            print(f"[DRY RUN] External ATS 預計處理 {len(filtered)} 個職缺（不啟動瀏覽器、不送出）：")
            for j in filtered:
                print(f"  - [external] {j.get('company', '')} - {j.get('title', '')} (fit={j.get('fit')})")
            return 0
        jobs = filtered
    elif dry_run:
        print("[DRY RUN] External ATS 模擬模式：不啟動瀏覽器、不送出。")
        return 0

    cdp = _get_cdp_url()
    async with async_playwright() as p:
        _ensure_chrome_running(cdp)
        browser = await p.chromium.connect_over_cdp(cdp)
        context = browser.contexts[0] if browser.contexts else await browser.new_context()
        return await process_queue(context, limit=eff_limit, dry_run=dry_run, concurrency=concurrency, jobs=jobs)


def _ensure_chrome_running(cdp: str) -> bool:
    import urllib.request

    try:
        with urllib.request.urlopen(cdp + "/json/version", timeout=1) as resp:
            if resp.status == 200:
                return True
    except Exception:
        pass
    chrome_bin = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    if os.path.exists(chrome_bin):
        subprocess.Popen(
            [
                chrome_bin,
                f"--user-data-dir={USER_DATA_DIR}",
                "--profile-directory=Profile 19",
                "--remote-debugging-port=9223",
                "--remote-allow-origins=*",
                "--no-first-run",
                "--disable-blink-features=AutomationControlled",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        for _ in range(25):
            time.sleep(0.3)
            try:
                with urllib.request.urlopen(cdp + "/json/version", timeout=1) as resp:
                    if resp.status == 200:
                        break
            except Exception:
                pass
    try:
        with urllib.request.urlopen(cdp + "/json", timeout=2) as resp:
            tabs = json.loads(resp.read().decode())
            page_tabs = [t for t in tabs if t.get("type") == "page"]
            if not page_tabs:
                req = urllib.request.Request(cdp + "/json/new?about:blank", method="PUT")
                urllib.request.urlopen(req, timeout=2)
    except Exception:
        pass
    return True


async def cli_main():
    parser = argparse.ArgumentParser(description="外部求職系統通用自動投遞 Agent（與一鍵應徵完全獨立）")
    parser.add_argument("--url", default="", help="指定單一外部申請頁面網址")
    parser.add_argument("--from-queue", action="store_true", help="從 external_queue.json 批次處理外部職缺")
    parser.add_argument("--limit", type=int, default=None, help="佇列單次處理上限")
    parser.add_argument("--concurrency", type=int, default=3, help="並發處理數量上限 (預設 3，兼顧極速與防封)")
    parser.add_argument("--company", default="External Company", help="公司名稱")
    parser.add_argument("--title", default="Target Role", help="職缺名稱")
    parser.add_argument("--job-id", default="manual_ext", help="LinkedIn Job ID")
    parser.add_argument("--dry-run", action="store_true", help="模擬執行，不點擊最終送出")
    args = parser.parse_args()

    if not args.url and not args.from_queue:
        parser.error("請指定 --url <網址> 或 --from-queue")

    if args.from_queue:
        await run_external_batch(limit=args.limit, dry_run=args.dry_run, concurrency=args.concurrency)
        return

    cdp = _get_cdp_url()
    async with async_playwright() as p:
        _ensure_chrome_running(cdp)
        browser = await p.chromium.connect_over_cdp(cdp)
        context = browser.contexts[0] if browser.contexts else await browser.new_context()

        job_info = {
            "jobId": args.job_id,
            "company": args.company,
            "title": args.title,
            "url": args.url,
            "applyType": "external",
            "description": "",
        }
        t_start = time.time()
        page = await context.new_page()
        await page.goto(args.url, wait_until="domcontentloaded", timeout=45000)
        ok = await run_external_apply(page, job_info, dry_run=args.dry_run)
        duration_sec = round(time.time() - t_start, 1)
        if ok == "closed":
            _safe_update_job_duration(args.job_id, duration_sec, status="closed", note="ATS 職缺已下架或關閉")
            ok = True
        elif ok and not args.dry_run and args.job_id != "manual_ext":
            _mark_job_status(args.job_id, "applied", "ExternalApplyAgent")
            _safe_update_job_duration(args.job_id, duration_sec, status="applied")
            print(f"  ⏱️ [投遞計時] 職缺 {args.job_id} 投遞成功，耗時 {duration_sec} 秒。")
        elif not ok and not args.dry_run and args.job_id != "manual_ext":
            _safe_update_job_duration(args.job_id, duration_sec, status="needs_account", note="未送出或需審查")
        print(f"\n執行結果: {'成功 / 就緒' if ok else '未送出（已轉交人工審查）'}")
        if ok:
            await page.close()
        else:
            print("  📌 [分頁保留] 職缺尚未送出或需審查，分頁保留於瀏覽器中。")


if __name__ == "__main__":
    asyncio.run(cli_main())
