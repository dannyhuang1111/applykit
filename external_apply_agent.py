#!/opt/anaconda3/bin/python3
"""
外部求職網站通用多步驟自動投遞 Agent (External ATS Apply Agent)。

支援平台：
- Greenhouse, Lever, Ashby, SmartRecruiters, Workday, SuccessFactors, iCIMS, Generic Company Portals
核心防護：
1. CAPTCHA / Anti-bot 偵測：遇 reCAPTCHA / hCaptcha / Cloudflare / DataDome 立即停止並通知人工接手，絕不繞過。
2. 帳號/登入牆處置：支援標準 Email + Password 自動登入/註冊（使用 secret_config.py）；若遇 OTP/2FA/SSO 立即標記 needs_account。
3. 多步驟精準填表：支援 Text, Textarea, Select, Radio, Checkbox, File Upload (CV/Transcript), Custom Combobox。
4. SubmitGuard 門禁與 Gemini 升級：送出前必跑 auto_correct_pre_submit() 與 verify_pre_submit_invariants()；若有任何違規或無法確認，立即阻斷送出並轉交 Gemini 審查。
"""

# 專用 Chrome 的 port 自動偵測（9222 是使用者平常用的 Chrome，不能連過去；2026-12-01）
from chrome_search import cdp_url as _cdp_url
import argparse
import asyncio
import datetime
import json
import os
import re
import subprocess
import time
from pathlib import Path
from playwright.async_api import async_playwright

from form_harness import FormHarness, apply_name_guard
import answer_facts as af
from langfuse_tracer import tracer
from db_manager import has_applied_to_company, update_job_duration
from shared_apply_core import (


    BASE_DIR,
    EXTERNAL_QUEUE_FILE,
    RESUME_PDF_PATH,
    STD_APPLY_EMAIL,
    STD_APPLY_FIRST_NAME,
    STD_APPLY_LAST_NAME,
    STD_APPLY_PASSWORD,
    STD_APPLY_PHONE,
    TRANSCRIPT_PDF_PATH,
    USER_DATA_DIR,
    ask_claude_or_local_fallback,
    escalate_unverified_job_to_gemini,
    claim_job,
    mark_job_status,
    record_application_answers,
    resolve_option,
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
try:
    from gmail_verifier import wait_and_auto_activate
except ImportError:
    wait_and_auto_activate = None

LINKEDIN_URL = "https://www.linkedin.com/in/jen-chien-huang-342aaa219/"
CANDIDATE_FULL_NAME = _FULL_NAME
CANDIDATE_CITY = "Singapore"
CANDIDATE_ADDRESS = _F["地址"]
CANDIDATE_POSTAL_CODE = _F["郵遞區號"]
CANDIDATE_SCHOOL = "National University of Singapore"
CANDIDATE_DEGREE = "Master of Science in Data Science for Sustainability"
CANDIDATE_GRAD_YEAR = "2027"
CANDIDATE_SALARY = "1500"

SKILL_REGEX = re.compile(
    r"\b(python|sql|git|tableau|excel|power\s?bi|r|spark|pytorch|pandas|scikit-learn|docker|aws|gcp)\b",
    re.I,
)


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
            # 確保沒有錯誤紅字同時存在
            errs = page.locator(".artdeco-inline-feedback--error, [aria-invalid='true']:visible")
            if await errs.count() == 0:
                return True
        if "careers" in page.url and any(w in page.url.lower() for w in ["applied", "status", "success", "confirmed"]):
            return True
    except Exception:
        pass
    return False


def match_fact_for_text_field(meta: str) -> tuple[str, str]:
    """依欄位標籤/屬性比對候選人標準事實庫，回傳 (value, reason)。無匹配回傳 ('', '')。"""
    m = meta.lower()
    if any(k in m for k in ["first name", "given name", "fname", "first_name"]):
        return STD_APPLY_FIRST_NAME, "標準事實庫(First Name)"
    if any(k in m for k in ["last name", "family name", "surname", "lname", "last_name"]):
        return STD_APPLY_LAST_NAME, "標準事實庫(Last Name)"
    if any(k in m for k in ["full name", "your name", "legal name"]) or m.strip() == "name":
        return CANDIDATE_FULL_NAME, "標準事實庫(Full Name)"
    if any(k in m for k in ["email", "e-mail", "mail"]):
        return STD_APPLY_EMAIL, "標準事實庫(Email)"
    if any(k in m for k in ["phone", "mobile", "tel", "contact number"]):
        return STD_APPLY_PHONE, "標準事實庫(Phone)"
    if "linkedin" in m:
        return LINKEDIN_URL, "標準事實庫(LinkedIn)"
    if any(k in m for k in ["postal code", "zip code", "postcode", "postal", "zip", "郵遞區號"]):
        return CANDIDATE_POSTAL_CODE, "標準事實庫(Postal Code)"
    if any(k in m for k in ["address line 1", "street address", "street", "address 1", "residential address", "home address", "current address"]) or m.strip() in ["address", "地址", "居住地址"]:
        return CANDIDATE_ADDRESS, "標準事實庫(Address)"
    if any(k in m for k in ["city", "location", "town", "residence", "城市"]):
        return CANDIDATE_CITY, "標準事實庫(City)"
    if "country" in m and "code" not in m:
        return "Singapore", "標準事實庫(Country)"
    if any(k in m for k in ["facebook", "twitter", "x (fka", "website", "blog", "portfolio", "github", "social media", "personal site"]):
        return "N/A", "標準事實庫(Optional Social URL)"
    if "degree" in m:
        return "Master's Degree", "標準事實庫(Degree Level)"
    if any(k in m for k in ["university", "school", "college", "institution"]):
        return CANDIDATE_SCHOOL, "標準事實庫(University)"
    if any(k in m for k in ["major", "discipline", "field of study", "programme", "program"]):
        return CANDIDATE_DEGREE, "標準事實庫(Major)"
    if any(k in m for k in ["graduat", "completion year", "expected end"]):
        return CANDIDATE_GRAD_YEAR, "標準事實庫(Graduation)"
    if any(k in m for k in ["gpa", "cgpa", "grade"]):
        return "3.54 / 4.3 (NCKU BBA)", "標準事實庫(GPA)"
    if any(k in m for k in ["current salary", "current gross salary", "present salary", "last drawn", "current compensation", "current pay", "current remuneration", "目前薪資", "現職薪資", "目前待遇"]) or ("current" in m and any(k in m for k in ["salary", "allowance", "stipend", "compensation", "pay", "remuneration"])):
        return "0", "標準事實庫(Current Salary: 0)"
    if any(k in m for k in ["salary", "allowance", "stipend", "compensation", "pay"]):
        return CANDIDATE_SALARY, "標準事實庫(Expected Allowance)"
    if "notice" in m:
        return "Not applicable (student)", "標準答案(Notice Period)"
    if any(k in m for k in ["available start", "earliest start", "availability"]):
        return "11 Jan 2027 (Available 11 Jan - 30 Jun 2027, full-time 5 days/week)", "標準事實庫(Availability)"
    if any(k in m for k in ["nationality", "citizenship"]):
        return "Taiwan", "標準事實庫(Nationality)"
    if any(k in m for k in ["visa", "work pass", "authorization", "work status"]):
        return "Student Pass holder (NUS MSc); eligible for credit-bearing full-time internship without sponsorship.", "標準事實庫(Work Authorization)"
    if any(k in m for k in ["days per week", "how many days"]):
        return "5", "標準事實庫(5 Days/Week)"
    if any(k in m for k in ["years of experience", "how many years"]):
        return "2", "標準事實庫(2 Years)"
    if any(k in m for k in ["18 years", "age or older", "legal age", "over 18"]):
        return "Yes", "標準事實庫(Legal Age 18+)"
    if any(k in m for k in ["how did you hear", "source of application", "hear about this", "hear about us"]):
        return "LinkedIn", "標準事實庫(Application Source)"
    if any(k in m for k in ["referral name", "referred by", "referral", "referrer", "referred", "recruitment agency"]):
        return "N/A", "標準事實庫(Referral)"
    if any(k in m for k in ["previously worked", "former employee", "prior employment", "worked for"]):
        return "No", "標準事實庫(Previously Worked)"
    if any(k in m for k in ["personal relationship", "relatives", "conflict of interest", "family member"]):
        return "No", "標準事實庫(No Conflict/Relationship)"
    if any(k in m for k in ["require immigration", "require sponsorship", "sponsorship now or in the future", "require a visa", "require work permit", "processing to work"]):
        return "No", "標準事實庫(No Sponsorship Required)"
    if any(k in m for k in ["legally authorized", "authorized to work", "eligible to work"]):
        return "Yes", "標準事實庫(Authorized to Work)"
    return "", ""


async def handle_login_wall(page, harness: FormHarness, job_info: dict = None) -> str:
    """
    偵測外部系統的登入／建帳號牆，並具備智慧身分驗證與帳號建立能力：
    遵守使用者規則：過去沒有投遞過的公司，第一步先建立帳戶 (Create Account)！
    1. 透過 has_applied_to_company(company) 檢查過去是否曾投遞該公司；
    2. 若未曾投遞過：
       - 優先尋找並點擊「Create Account / 建立帳號 / 建立帳戶 / 第一次來這裡？建立帳戶」；
       - 自動填入 STD_APPLY_EMAIL、STD_APPLY_PASSWORD、verifyPassword，勾選同意條款並送出；
       - 若觸發 Gmail OTP 驗證碼，自動透過 wait_and_auto_activate 讀取並填寫啟用；
    3. 若曾投遞過：
       - 嘗試直接 Sign In / 登入；若提示帳號不存在，自動切換至建立帳號；
    4. 成功跳轉後回傳 'none'。
    """
    try:
        # 0. 支援現代 Workday SSO / 社交登入選擇牆 (Social / SSO Login Gate)
        email_gate_btn = page.locator(
            "[data-automation-id='SignInWithEmailButton']:visible, "
            "button:has-text('使用郵箱登入'):visible, button:has-text('Sign In with Email'):visible, "
            "button:has-text('Sign in with email'):visible, a:has-text('Sign In with Email'):visible"
        ).first
        if await email_gate_btn.count() > 0:
            print("  🔑 [Workday SSO 閘門] 偵測到「使用郵箱登入 (SignInWithEmailButton)」，點擊進入帳號密碼畫面...")
            try:
                await email_gate_btn.click(force=True)
                await asyncio.sleep(2)
            except Exception:
                pass

        if await page.locator("input[type='password']:visible").count() == 0:
            return "none"

        company = (job_info or {}).get("company", "").strip()
        applied_before = has_applied_to_company(company) if company else False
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

        # 2. 用戶指導原則：過去沒有投遞過的公司，第一步先建立帳戶 (Create Account)
        if not applied_before:
            print("  ⭐ [用戶規則] 過去未曾投遞過該公司，第一步優先建立帳戶 (Create Account)...")
            create_acc_btn = page.locator(
                "[data-automation-id='createAccountLink']:visible, "
                "a:has-text('Create Account'):visible, button:has-text('Create Account'):visible, "
                "a:has-text('建立帳號'):visible, button:has-text('建立帳號'):visible, "
                "a:has-text('建立帳戶'):visible, button:has-text('建立帳戶'):visible, "
                "a:has-text('Sign Up'):visible, button:has-text('Sign Up'):visible, "
                "a:has-text('註冊'):visible, button:has-text('註冊'):visible"
            ).first
            if await create_acc_btn.count() > 0:
                print("  👉 點擊「建立帳戶 (Create Account)」進入註冊畫面...")
                try:
                    await create_acc_btn.click(force=True, timeout=8000)
                except Exception:
                    handle = await create_acc_btn.element_handle()
                    if handle:
                        await page.evaluate("(el) => el.click()", handle)
                await asyncio.sleep(3)

        # 3. 填寫帳號與密碼 (自動辨識是登入畫面還是註冊畫面)
        if STD_APPLY_EMAIL and STD_APPLY_PASSWORD:
            email_input = page.locator(
                "input[data-automation-id='email']:visible, "
                "input[type='email']:visible, "
                "input[name*='email' i]:visible, "
                "input[id*='email' i]:visible, "
                "input[name*='user' i]:visible, "
                "input[id*='user' i]:visible, "
                "input[placeholder*='email' i]:visible, "
                "input[type='text']:visible"
            ).first
            pwd_input = page.locator("input[data-automation-id='password']:visible, input[type='password']:visible").first

            if await email_input.count() > 0 and await pwd_input.count() > 0:
                print(f"  📝 自動填寫標準帳號 ({STD_APPLY_EMAIL[:8]}...) 與安全密碼...")
                await email_input.fill(STD_APPLY_EMAIL)
                await pwd_input.fill(STD_APPLY_PASSWORD)

                # 若是註冊畫面，填寫確認密碼與同意條款
                verify_pwd = page.locator("input[data-automation-id='verifyPassword']:visible, input[placeholder*='verify' i]:visible, input[placeholder*='confirm' i]:visible").first
                if await verify_pwd.count() > 0:
                    print("  📝 填寫確認密碼 (Verify Password)...")
                    await verify_pwd.fill(STD_APPLY_PASSWORD)
                terms_cb = page.locator("input[data-automation-id='createAccountCheckbox'], input[id*='agree' i], input[id*='consent' i]").first
                if await terms_cb.count() > 0:
                    try:
                        await terms_cb.check(force=True)
                    except Exception:
                        pass

                # 尋找提交按鈕 (優先依照註冊/登入情境選取)
                submit_btn = None
                if await verify_pwd.count() > 0:
                    submit_btn = page.locator(
                        "[data-automation-id='createAccountSubmitButton']:visible, "
                        "button:has-text('Create Account'):visible, button:has-text('建立帳號'):visible, "
                        "button:has-text('建立帳戶'):visible, button[type='submit']:visible"
                    ).first
                else:
                    submit_btn = page.locator(
                        "[data-automation-id='signInSubmitButton']:visible, "
                        "button:has-text('Sign In'):visible, button:has-text('Log In'):visible, "
                        "button:has-text('Login'):visible, button:has-text('Sign in'):visible, "
                        "button:has-text('登入'):visible, button[type='submit']:visible"
                    ).first

                if not submit_btn or await submit_btn.count() == 0:
                    submit_btn = page.locator("button[type='submit']:visible, input[type='submit']:visible").first

                if await submit_btn.count() > 0:
                    btn_text = (await submit_btn.inner_text()).strip()
                    print(f"  👉 點擊「{btn_text}」嘗試認證/提交...")
                    try:
                        await submit_btn.click(force=True, timeout=8000)
                    except Exception:
                        handle = await submit_btn.element_handle()
                        if handle:
                            await page.evaluate("(el) => el.click()", handle)
                    await asyncio.sleep(4)

                    # 檢查是否登入成功 (密碼框消失)
                    if await page.locator("input[type='password']:visible").count() == 0:
                        print("  🎉 帳號驗證通過，成功進入職缺表單！")
                        return "none"

                    # 若曾投遞過但直接登入失敗提示無帳號，嘗試點擊「Create Account」註冊
                    create_acc_btn = page.locator("[data-automation-id='createAccountLink']:visible, a:has-text('Create Account'):visible, button:has-text('Create Account'):visible, button:has-text('建立帳戶'):visible").first
                    if await create_acc_btn.count() > 0:
                        print("  📝 嘗試切換至「Create Account / 建立帳戶」自動註冊新帳號...")
                        try:
                            await create_acc_btn.click(force=True, timeout=8000)
                        except Exception:
                            handle = await create_acc_btn.element_handle()
                            if handle:
                                await page.evaluate("(el) => el.click()", handle)
                        await asyncio.sleep(2)
                        email_in2 = page.locator("input[data-automation-id='email']:visible, input[type='email']:visible").first
                        pwd_in2 = page.locator("input[data-automation-id='password']:visible, input[type='password']:visible").first
                        vp_in2 = page.locator("input[data-automation-id='verifyPassword']:visible, input[placeholder*='verify' i]:visible, input[placeholder*='confirm' i]:visible").first
                        if await email_in2.count() > 0:
                            await email_in2.fill(STD_APPLY_EMAIL)
                        if await pwd_in2.count() > 0:
                            await pwd_in2.fill(STD_APPLY_PASSWORD)
                        if await vp_in2.count() > 0:
                            await vp_in2.fill(STD_APPLY_PASSWORD)
                        cb2 = page.locator("input[data-automation-id='createAccountCheckbox']").first
                        if await cb2.count() > 0:
                            try:
                                await cb2.check(force=True)
                            except Exception:
                                pass
                        ca_sub = page.locator("[data-automation-id='createAccountSubmitButton']:visible, button:has-text('Create Account'):visible, button:has-text('建立帳戶'):visible").first
                        if await ca_sub.count() > 0:
                            print("  👉 點擊「建立帳戶」按鈕...")
                            try:
                                await ca_sub.click(force=True, timeout=8000)
                            except Exception:
                                handle = await ca_sub.element_handle()
                                if handle:
                                    await page.evaluate("(el) => el.click()", handle)
                            await asyncio.sleep(4)
                            if await page.locator("input[type='password']:visible").count() == 0:
                                print("  🎉 自動註冊並登入成功！")
                                return "none"

                    # 檢查是否跳出 OTP 或需要 Email 啟用帳號 (例如 Workday / Eightfold / SuccessFactors 首次發送信件驗證碼或啟用信)
                    otp_input = page.locator("input[data-automation-id*='code' i]:visible, input[name*='code' i]:visible, input[id*='code' i]:visible, input[placeholder*='code' i]:visible, input[name*='otp' i]:visible")
                    
                    page_text = ""
                    try:
                        page_text = (await page.inner_text("body")).lower()
                    except Exception:
                        pass
                    
                    needs_email_verify = (
                        await otp_input.count() > 0 or 
                        any(k in page_text for k in ["sent an email", "verify your email", "check your inbox", "activation link", "驗證信", "確認您的電子郵件", "啟用帳戶", "activate your account", "confirmation link", "verification email"])
                    )

                    if needs_email_verify:
                        print("  📧 偵測到 Email 驗證/帳號啟用要求，啟動全自動 Gmail 監聽啟用...")
                        if wait_and_auto_activate:
                            activated = await wait_and_auto_activate(page, job_info, max_wait_sec=90)
                            if activated:
                                await asyncio.sleep(5)
                                if await page.locator("input[type='password']:visible").count() == 0:
                                    print("  🎉 帳號驗證與啟用成功，已進入申請表單！")
                                    return "none"
                                # 若仍在登入畫面，以相同帳密重新點擊登入
                                if await email_input.count() > 0 and await pwd_input.count() > 0:
                                    print("  🔑 帳號啟用完成，重新執行自動登入...")
                                    await email_input.fill(STD_APPLY_EMAIL)
                                    await pwd_input.fill(STD_APPLY_PASSWORD)
                                    if submit_btn and await submit_btn.count() > 0:
                                        await submit_btn.click(force=True)
                                        await asyncio.sleep(5)
                                    if await page.locator("input[type='password']:visible").count() == 0:
                                        print("  🎉 帳號登入成功！")
                                        return "none"

                        if await otp_input.count() > 0 and job_info:
                            print("  🛡️ 需人工輸入 OTP 驗證碼，保留分頁並標記 needs_account...")
                            return "needs_account"

        # 若仍有密碼框未解
        if await page.locator("input[type='password']:visible").count() == 0:
            return "none"

        return "needs_account"
    except Exception as e:
        print(f"  ⚠️ handle_login_wall 處理異常: {e}")
        return "needs_account"

        # 若仍有密碼框未解
        if await page.locator("input[type='password']:visible").count() == 0:
            return "none"

        return "needs_account"
    except Exception as e:
        print(f"  ⚠️ handle_login_wall 處理異常: {e}")
        return "needs_account"


async def fill_external_step(page, job_info: dict, harness: FormHarness, resolve_option_func, ask_open_func) -> list[str]:
    """
    填寫當前步驟的所有可見表單欄位：
    1. 先透過全站文字/DOM 解析，完整掌握當前頁面所有需要填寫的題目與控制項型態；
    2. 導入所有標準事實庫中的正確答案（姓名、電話、地址、郵遞區號、學歷、無利益衝突等）；
    3. 若無現成正確答案之必填或問答題，即時擬定高品質答案並導入；
    4. 遭遇未知或特殊控制項時，立即進行視覺截圖分析解決。
    """
    uncertain_questions = []

    # 0. 全站表單題目預先解析 (Pre-Scan Phase)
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
    file_inputs = await page.locator("input[type='file']").all()
    for fi in file_inputs:
        try:
            fi_id = (await fi.get_attribute("id") or "").lower()
            fi_name = (await fi.get_attribute("name") or "").lower()
            label_el = page.locator(f"label[for='{fi_id}']") if fi_id else fi.locator("xpath=preceding::label[1]")
            label_text = (await label_el.inner_text()).lower() if await label_el.count() > 0 else ""
            meta = f"{fi_id} {fi_name} {label_text}"

            if any(k in meta for k in ["transcript", "academic", "grade", "score", "成績"]):
                if os.path.exists(TRANSCRIPT_PDF_PATH):
                    await fi.set_input_files(TRANSCRIPT_PDF_PATH)
                    harness.audit_log.append({"field": "Transcript Upload", "type": "檔案", "value": _Path_ak(_F["成績單檔案"]).name if _F["成績單檔案"] else "(無成績單)", "reason": "英文成績單"})
            elif os.path.exists(RESUME_PDF_PATH):
                await fi.set_input_files(RESUME_PDF_PATH)
                harness.audit_log.append({"field": "Resume Upload", "type": "檔案", "value": os.path.basename(RESUME_PDF_PATH), "reason": "英文資料科學履歷"})
        except Exception:
            pass

    # 1.5 極致姓名守衛 (NameGuard)：主動校正姓名，徹底杜絕履歷解析造成 Given Name / Family Name 顛倒及全大寫警告
    await apply_name_guard(page)

    # 1.8 專門處理 Workday Multiselect / Prompt 搜尋選單 (例如 "How Did You Hear About Us?", "Country", "Citizenship")
    try:
        wd_multis = await page.locator("div[data-automation-id='multiselectInputContainer'] input:visible, input[data-uxi-widget-type='selectinput']:visible").all()
        for wmi in wd_multis:
            try:
                w_id = await wmi.get_attribute("id") or ""
                # 檢查是否有已選取標籤
                has_tag = ""
                try:
                    tag_loc = wmi.locator("xpath=../..//div[@data-automation-id='promptSelectionLabel']")
                    if await tag_loc.count() > 0:
                        has_tag = (await tag_loc.inner_text()).strip()
                except Exception:
                    pass
                if has_tag:
                    continue
                # 抓取題目標籤
                lbl_el = page.locator(f"label[for='{w_id}']").first if w_id else wmi.locator("xpath=preceding::label[1]").first
                q_text = (await lbl_el.inner_text()).strip() if await lbl_el.count() > 0 else ""
                if not q_text:
                    q_text = await wmi.evaluate("el => el.closest('fieldset, .form-group, div')?.querySelector('legend, label')?.innerText || ''")
                q_text = af.clean_label(q_text)

                rule = af.rule_text(q_text)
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

    # 1.9 專門處理 Workday 日期欄位 (MM/DD/YYYY)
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
                        await minp.fill("06")
                    if await dinp.count() > 0 and not (await dinp.input_value()):
                        await dinp.fill("30")
                    if await yinp.count() > 0 and not (await yinp.input_value()):
                        await yinp.fill("2027")
                    harness.audit_log.append({"field": "Graduation Date", "type": "Date", "value": "06/30/2027", "reason": "預計畢業時間"})
            except Exception:
                pass
    except Exception:
        pass

    # 2. 優先處理客製化 Combobox 下拉選單與原生下拉選單 (Eightfold AI / SuccessFactors / Workday picklists / React-Select)
    # 用戶重要指示：必須先處理下拉選單，嚴防將下拉選單當作文字欄位輸入導致「錯誤：選取值」！
    combos = await page.locator("input[role='combobox']:visible, [aria-haspopup='listbox']:visible, div.ef-select:visible, div.select-wrapper:visible").all()
    for cb in combos:
        try:
            cid = await cb.get_attribute("id") or ""
            ctrlId = await cb.get_attribute("aria-controls") or ""
            cur_val = (await cb.input_value() or "").strip()

            # 抓取題目標籤 (aria-labelledby -> label[for] -> aria-label -> placeholder)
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
                q_text = af.clean_label(q_text)

            if not q_text or any(ign in q_text for ign in ["代碼", "code"]):
                if cur_val and "+65" in cur_val:
                    continue

            # 檢查並清理既有的無效標籤 (例如 Eightfold 顯示「錯誤：選取值」或「× 否」)
            wrapper = cb.locator("xpath=ancestor::div[contains(@class, 'select-wrapper') or contains(@class, 'input-wrapper') or contains(@class, 'ef-select') or contains(@class, 'form-group')][1]").first
            target_wrapper = wrapper if await wrapper.count() > 0 else cb
            
            # 若已有紅字錯誤「錯誤：選取值」或殘留的 tag，點擊 x 按鈕清理
            remove_tag = target_wrapper.locator("button.remove-tag, span.tag-remove, button[aria-label*='remove' i], *[text()='×']").first
            if await remove_tag.count() > 0 and await remove_tag.is_visible():
                try:
                    await remove_tag.click(force=True)
                    await asyncio.sleep(0.3)
                except Exception:
                    pass

            # 點擊展開下拉選單
            target_click = target_wrapper if await target_wrapper.count() > 0 else cb
            await target_click.scroll_into_view_if_needed()
            await target_click.click(force=True)
            await asyncio.sleep(0.4)

            # 尋找展開的選項列表 (Listbox / Options)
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

            # 依據標準答案與規則庫解析最佳選項
            chosen = af.rule_option(q_text, opt_texts)
            if not chosen:
                rule = af.rule_text(q_text)
                if rule and rule[0]:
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
                # 處理條款授權
                if any(k in q_text for k in ["條款", "條件", "terms", "condition", "consent", "隱私"]):
                    for o in opt_texts:
                        if any(k in o.lower() for k in ["同意", "agree", "accept"]):
                            chosen = o
                            break
                # 利益衝突/兼職/出口管制/政府僱員/美光員工/親友/解僱/曾應徵等全部必須為 No / 否
                elif any(k in q_text for k in ["親友", "推薦", "解僱", "出口管制", "董事", "政府", "曾應徵", "conflict", "relative", "criminal", "dismissed"]):
                    for o in opt_texts:
                        if o in ("不", "否", "No", "False"):
                            chosen = o
                            break
                # 技能使用時間 (優先選 過去 1 年內)
                elif any(k in q_text for k in ["上次使用此技能", "上次使用", "last used", "when did you last use"]):
                    for o in opt_texts:
                        if any(k in o for k in ["過去 1 年", "1 年", "past 1 year", "within 1 year", "目前", "current"]):
                            chosen = o
                            break
                else:
                    # 使用 resolve_option_func (含 Vanda 模型或事實庫)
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
                    "status": "PASS"
                })

            await page.keyboard.press("Escape")
            await asyncio.sleep(0.2)
        except Exception:
            pass

    # 2.5 處理原生 <select> 下拉選單
    selects = await page.locator("select:visible:not([disabled])").all()
    for sel in selects:
        try:
            val = (await sel.input_value() or "").strip()
            if val and val != "0" and val != "-1":
                continue
            raw_q = await sel.evaluate(af.LABEL_JS) or ""
            q_text = af.clean_label(raw_q)
            opts = await sel.locator("option").all()
            opt_texts = [(await o.inner_text()).strip() for o in opts if (await o.inner_text()).strip() and "select" not in (await o.inner_text()).lower()]
            if q_text and opt_texts:
                chosen = af.rule_option(q_text, opt_texts) or resolve_option_func(q_text, opt_texts)
                if chosen:
                    await harness.safe_select_dropdown(sel, chosen, q_text)
                else:
                    is_req = (await sel.get_attribute("required") is not None) or ("*" in raw_q)
                    if is_req:
                        uncertain_questions.append(f"未知必填下拉題: {q_text} (選項: {opt_texts[:5]})")
        except Exception:
            pass

    # 3. 填寫一般文字輸入框 (嚴格排除下拉選單 Combobox、disabled 與 readonly，避免將下拉選單當文字輸入)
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
            # 二次防護：若父層或自身具有下拉選單特徵，一律跳過避免破壞下拉選單元件狀態
            is_in_select = await inp.evaluate('''el => {
                return !!el.closest('.select-wrapper, .input-wrapper, .ef-select, .select2-container, [role="combobox"], [aria-haspopup="listbox"], [class*="select"]');
            }''')
            role = (await inp.get_attribute("role") or "").lower()
            aria_ctrl = await inp.get_attribute("aria-controls") or ""
            has_popup = (await inp.get_attribute("aria-haspopup") or "").lower()
            cls = (await inp.get_attribute("class") or "").lower()
            if is_in_select or role == "combobox" or has_popup in ("listbox", "true") or aria_ctrl or "select" in cls:
                continue

            inp_id = await inp.get_attribute("id") or ""
            placeholder = await inp.get_attribute("placeholder") or ""
            name_attr = await inp.get_attribute("name") or ""
            aria_lbl = await inp.get_attribute("aria-label") or ""
            raw_lbl = ""
            try:
                raw_lbl = await inp.evaluate(af.LABEL_JS) or ""
            except Exception:
                pass
            lbl_text = af.clean_label(raw_lbl)
            meta = f"{lbl_text} {placeholder} {name_attr} {aria_lbl}".strip()

            # 若為姓名相關欄位，交給 NameGuard 統一管制，避免跳過導致空值或錯誤反轉
            if any(k in meta.lower() for k in ["given name", "family name", "full name", "first name", "last name", "western script"]):
                await apply_name_guard(page)
                continue

            cur_val = (await inp.input_value() or "").strip()
            if cur_val:
                continue

            rule = af.rule_text(lbl_text)
            val, reason = rule if rule else match_fact_for_text_field(meta)
            if val:
                # 若為選填社群欄位且值為 N/A，留空跳過
                if val == "N/A" and "social" in reason.lower() and not ((await inp.get_attribute("required") is not None) or ("*" in lbl_text)):
                    continue
                await harness.safe_fill_text(inp, val, lbl_text or meta[:40], reason)
            else:
                is_req = (await inp.get_attribute("required") is not None) or (await inp.get_attribute("aria-required") == "true")                     or ("*" in raw_lbl) or ("mandatory" in (await inp.get_attribute("class") or "").lower())
                # 只有必填欄位才擬答；單行欄位用短答（規則 + 事實表），不用作文 prompt
                if is_req and lbl_text:
                    ans, why = af.ask_short_answer(lbl_text, job_info, fallback="")
                    if ans:
                        await harness.safe_fill_text(inp, ans, lbl_text[:60], why)
                    else:
                        # 使用者指令：沒有現成正確答案，動態擬定一份新的精準回答
                        new_ans = ask_open_func(lbl_text, job_info)
                        if new_ans:
                            await harness.safe_fill_text(inp, new_ans, lbl_text[:60], "動態擬定高契合度新回答")
                        else:
                            uncertain_questions.append(f"未知必填文字題: {lbl_text}")
        except Exception:
            pass

    # 4. 填寫多行文本 (Textarea - 涵蓋技能應用說明與開放性問答)
    textareas = await page.locator("textarea:visible:not([disabled])").all()
    for ta in textareas:
        try:
            cur_val = (await ta.input_value() or "").strip()
            if cur_val:
                continue
            ta_id = await ta.get_attribute("id") or ""
            placeholder = await ta.get_attribute("placeholder") or ""
            name_attr = await ta.get_attribute("name") or ""
            raw_lbl = ""
            try:
                raw_lbl = await ta.evaluate(af.LABEL_JS) or ""
            except Exception:
                pass
            lbl_text = af.clean_label(raw_lbl)
            meta = f"{lbl_text} {placeholder} {name_attr}".strip()

            rule = af.rule_text(lbl_text)
            val, reason = rule if rule else match_fact_for_text_field(meta)
            if val:
                await harness.safe_fill_text(ta, val, lbl_text or meta[:40], reason)
            else:
                is_req = (await ta.get_attribute("required") is not None) or (await ta.get_attribute("aria-required") == "true")                     or ("*" in raw_lbl) or ("mandatory" in (await ta.get_attribute("class") or "").lower())
                if is_req and lbl_text:
                    ans = ask_open_func(lbl_text, job_info)
                    if ans:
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
            q_text = await af.radio_group_label(first_rad)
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
            q_text = af.clean_label(q_text)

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
                chosen = af.rule_option(q_text, opts) or resolve_option_func(q_text, opts)
                if not chosen:
                    q_low = q_text.lower()
                    if any("credit-bearing" in o.lower() for o in opts):
                        for o in opts:
                            if "credit-bearing" in o.lower() and "non" not in o.lower():
                                chosen = o
                                break
                    elif any(k in q_low for k in ["18 years", "legal age", "authorized to work", "legally", "full time", "5 days"]):
                        for o in opts:
                            if o.lower() in ["yes", "true", "agree"]:
                                chosen = o
                                break
                    elif any(k in q_low for k in ["sponsorship", "require visa", "previously worked", "relatives", "conflict", "convicted"]):
                        for o in opts:
                            if o.lower() in ["no", "false", "disagree"]:
                                chosen = o
                                break

                if chosen and chosen in opt_map:
                    await harness.safe_check_radio(opt_map[chosen], chosen, q_text[:50], "標準事實庫/RadioGroup")
                else:
                    uncertain_questions.append(f"未知單選題: {q_text[:60]} (選項: {opts})")
        except Exception as e:
            print(f"  ⚠️ 處理 RadioGroup ({r_name}) 異常: {e}")

    # 5.1 處理自訂單選群組 (div[role='radiogroup'] - SAP SuccessFactors / Workday)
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
            rule = af.rule_text(label_text or txt.splitlines()[0] if txt else label_text)
            if rule and rule[0] in ("Yes", "No"):
                target_opt = rule[0]
            elif "credit-bearing" in txt.lower():
                target_opt = "Credit-bearing"
            elif any(k in full_q for k in ["sponsorship", "require visa", "relatives", "conflict", "convicted", "previously worked",
                                           "friend", "family", "directorship", "side business"]):
                target_opt = "No"
            elif any(k in full_q for k in ["commit to a full-time", "active student", "endorsement", "authorized", "18 years", "legal age"]):
                target_opt = "Yes"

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
    await apply_name_guard(page)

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
            document.querySelectorAll("input[type='checkbox']").forEach(cb => {
                if (!cb.checked) {
                    const parentText = cb.parentElement ? cb.parentElement.innerText : '';
                    const labelText = cb.id ? (document.querySelector(`label[for='${cb.id}']`)?.innerText || '') : '';
                    const allText = (parentText + ' ' + labelText).toLowerCase();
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
    harness = FormHarness(page, job_info, trace_session=trace_session, audit_records=filled_records)
    jid = str(job_info.get("jobId", "external"))
    apply_clicks = 0

    for step in range(1, 13):
        await asyncio.sleep(2)
        await dismiss_consent(page)

        # 0. 檢查職缺是否已下架 / 關閉 (404 / doesn't exist / 页面不存在 / errorpage)
        try:
            cur_url = page.url.lower()
            if any(k in cur_url for k in ["errorpage", "errortype=exception", "error-page", "not-allowed", "/error"]):
                print(f"  🚫 [ExternalApplyAgent] 網址導向錯誤頁面 ({cur_url[:60]})，職缺已失效！")
                mark_job_status(jid, "closed", "ATS 網址導向錯誤頁面，職缺已下架")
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
                "errortype=exception"
            ]):
                print(f"  🚫 [ExternalApplyAgent] 偵測到職缺已關閉或下架！")
                mark_job_status(jid, "closed", "ATS 顯示職缺已下架或關閉")
                return "closed"
        except Exception:
            pass

        # 1. 檢查是否已送出成功
        if await check_submission_success(page):
            print(f"  🎉 [ExternalApplyAgent] 偵測到申請完成確認畫面！")
            if filled_records:
                record_application_answers(job_info, filled_records)
            return True

        # 2. 檢查是否卡在登入 / 建帳號牆（自動填寫帳號密碼登入或註冊）
        login_res = await handle_login_wall(page, harness, job_info=job_info)
        if login_res == "needs_account":
            print("  🔐 [ExternalApplyAgent] 需登入/OTP/人工建帳號，標記 needs_account！")
            mark_job_status(jid, "needs_account", f"外部系統 ({platform}) 需帳號登入或 OTP: {url}")
            return False

        # 3. 檢查是否遇到 CAPTCHA / 反爬蟲阻擋：若遇到立即停止該分頁自動化並保留分頁供使用者手動處理
        captcha_reason = await detect_captcha_or_block(page)
        if captcha_reason:
            print(f"  🛑 [觸發人機驗證] 偵測到 {captcha_reason}，立即停止該職缺自動化並保留分頁供人工處理！")
            mark_job_status(jid, "needs_user", f"遇到人機驗證 ({captcha_reason})，分頁已保留供人工完成: {page.url}")
            return False

        # 4. 展開所有摺疊區塊（如 SAP SuccessFactors、Workday 摺疊段落）
        expand_all = page.locator("a:has-text('Expand all sections'):visible, button:has-text('Expand all sections'):visible, [role='button']:has-text('Expand all sections'):visible").first
        if await expand_all.count() > 0:
            try:
                await expand_all.click()
                await asyncio.sleep(1)
            except Exception:
                pass

        # 填寫當前步驟所有表單欄位
        uncertain = await fill_external_step(page, job_info, harness, resolve_option, ask_claude_or_local_fallback)
        if uncertain:
            print(f"  ⚠️ [ExternalApplyAgent] 發現無法 100% 確定的必填題目: {uncertain}")
            await escalate_unverified_job_to_gemini(page, job_info, uncertain, filled_records, trace_session=trace_session)
            return False

        # 若有子卡片（如 SmartRecruiters 的經歷/學歷儲存按鈕），先點擊 Save 關閉子卡片
        sub_save = page.locator("button[data-test='save-entry']:visible, [data-test='modal-save']:visible, button:text-is('Save'):visible").first
        if await sub_save.count() > 0:
            try:
                await sub_save.click()
                await asyncio.sleep(1)
            except Exception:
                pass

        # 4.5. 視覺阻擋排除：主動檢查並點擊隱私協定/Cookie/條款同意彈窗（如美光 Micron 八重八維的「我同意」）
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

        # 若主頁面沒找到，檢查 iframe 內部是否有送出或下一步按鈕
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

        # 連到公司網站時常常先落在「職缺介紹頁」，要先按 Apply 才有表單。
        has_nav = (await submit_btn.count() > 0) or (await next_btn.count() > 0)
        form_fields = await page.locator("input[type='email']:visible, input[type='tel']:visible, input[type='file'], textarea:visible").count()
        if not has_nav and form_fields == 0 and apply_clicks < 5:
            # 優先檢查是否已彈出 Workday / 系統選擇彈窗 (如 Apply Manually / Autofill / Use Last Application)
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
            # 送出前執行自我修正與 SubmitGuard 門禁審查
            await harness.auto_correct_pre_submit()
            is_safe, _, violations = await harness.verify_pre_submit_invariants()
            if not is_safe:
                print(f"  🛑 [ExternalApplyAgent SubmitGuard 攔截] {violations}")
                await escalate_unverified_job_to_gemini(page, job_info, violations, filled_records, trace_session=trace_session)
                return False

            if dry_run:
                print("  🧪 [DRY RUN] 外部表單門禁審查通過，模擬模式下不點擊最終送出。")
                return True

            btn_txt = (await submit_btn.inner_text()).strip()
            print(f"  🚀 [ExternalApplyAgent] SubmitGuard 通過，點擊「{btn_txt}」送出申請！")
            await submit_btn.scroll_into_view_if_needed()
            await submit_btn.click()
            await asyncio.sleep(6)

            # 截圖記錄送出後的畫面（存到工具自己的除錯目錄）
            try:
                _shot = APPLYKIT_DIR / "debug"
                _shot.mkdir(parents=True, exist_ok=True)
                await page.screenshot(path=str(_shot / f"post_submit_step{step}.png"))
            except Exception:
                pass

            if await check_submission_success(page):
                print("  🎉 [ExternalApplyAgent] 確認送出成功！")
                record_application_answers(job_info, filled_records)
                return True

            # 檢查是否有紅字錯誤阻擋送出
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
                # 頁面可能還在載入中（SPA 單頁式應用），等待渲染後重試
                await asyncio.sleep(4)
                continue
            print(f"  ⚠️ [ExternalApplyAgent] 第 {step} 步未找到 Next 或 Submit 按鈕，轉交 Gemini/人工審查。")
            await escalate_unverified_job_to_gemini(
                page, job_info, [f"外部系統 ({platform}) 第 {step} 步找不到下一步或送出按鈕: {url}"], filled_records, trace_session=trace_session
            )
            return False

    return False


async def apply_single_external_job(context, job: dict, dry_run: bool = False) -> bool:
    """針對單一外部職缺執行分頁建立、導航、表單求解與送出，完畢後依狀態關閉或保留分頁。"""
    jid = str(job.get("jobId", "external"))
    url = job.get("url") or job.get("linkedin_url")
    t_start = time.time()
    ok = False
    trace = tracer.start_trace(job)
    page = await context.new_page()
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=45000)
        await asyncio.sleep(2)
        # 2026-11-13：LinkedIn 改版後外部應徵是 <a aria-label="Apply on company website" href="/safety/go/?url=公司申請頁">，
        # class 名稱都是亂碼，舊的 topcard 選擇器抓不到。直接從 href 解出公司網址、同一分頁連過去。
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
        # 舊版頁面：點 topcard 內的外部應徵按鈕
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
                mark_job_status(jid, "closed", "LinkedIn 顯示已停止收件")
                update_job_duration(jid, duration_sec, status="closed", note="LinkedIn 顯示已停止收件")
            else:
                mark_job_status(jid, "failed", "本地外部 agent 拿不到公司申請頁網址，留給 Claude 佇列")
            trace.finish(status="NO_EXTERNAL_URL")
            return False

        ok = await run_external_apply(page, job, dry_run=dry_run, trace_session=trace)
        duration_sec = round(time.time() - t_start, 1)
        if ok == "closed":
            update_job_duration(jid, duration_sec, status="closed", note="ATS 職缺已下架或關閉")
            trace.finish(status="CLOSED")
            ok = True
        elif ok:
            if not dry_run:
                mark_job_status(jid, "applied", "ExternalApplyAgent")
                update_job_duration(jid, duration_sec, status="applied")
                print(f"  ⏱️ [投遞計時] 職缺 {jid} 投遞成功，耗時 {duration_sec} 秒，已記錄至 jobs.db！")
            trace.finish(status="APPLIED")
        else:
            update_job_duration(jid, duration_sec, status="needs_account", note="未送出或需帳號/驗證碼")
            trace.finish(status="FAILED_OR_ESCALATED")
    except Exception as e:
        duration_sec = round(time.time() - t_start, 1)
        update_job_duration(jid, duration_sec, status="pending", note=f"異常: {str(e)[:100]}")
        print(f"  ⚠️ 外部職缺處理異常: {str(e)[:300]}")
        trace.finish(status="ERROR", summary={"error": str(e)[:2000]})
        mark_job_status(jid, "failed", f"[本地放棄] 外部 agent 執行出錯：{str(e).splitlines()[0][:120]}（交給 Claude 佇列）")
    finally:
        if ok:
            try:
                await page.close()
            except Exception:
                pass
        else:
            print(f"  📌 [分頁保留] 職缺尚未送出或需帳號審查，該分頁完整保留於瀏覽器中供後續延續！")
    return ok


async def process_queue(context, limit: int = 10, dry_run: bool = False, concurrency: int = 3):
    """從 external_queue.json 讀取外部待投遞職缺並以安全並行加速處理（與一鍵應徵完全解耦）。"""
    import collections
    from urllib.parse import urlparse

    queue = []
    if EXTERNAL_QUEUE_FILE.exists():
        with open(EXTERNAL_QUEUE_FILE, "r", encoding="utf-8") as f:
            queue = json.load(f) or []
    seen = {str(j.get("jobId")) for j in queue}
    try:
        from db_manager import query_jobs
        pending_ext = query_jobs(status="pending", apply_type="external") or []
        extra = [
            j for j in pending_ext
            if str(j.get("jobId")) not in seen
            # TikTok／ByteDance 2027 Start 校招專案每人 2 個名額，他已用完（2026-10-20）
            and not (any(c in str(j.get("company", "")).lower() for c in ("tiktok", "bytedance")) and "2027 start" in str(j.get("title", "")).lower())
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
                "fit": int(j.get("fit") or 0)
            })
    except Exception as e:
        print(f"從 SQLite 補外部職缺失敗: {e}")
    if not queue:
        print("外部投遞佇列目前為空。")
        return

    # 優先排序：具備直接外部 ATS 網址 (Workday, SmartRecruiters, SuccessFactors 等) 的職缺排最前，其次依契合度 fit
    queue.sort(key=lambda j: (0 if "linkedin.com" not in str(j.get("url", "")).lower() else 1, -int(j.get("fit") or 0)))

    target_jobs = queue[:limit]
    remaining = queue[limit:]
    print(f"🤖 [ExternalApplyAgent] 佇列共 {len(queue)} 筆外部職缺，本輪處理 {len(target_jobs)} 筆 (並發上限: {concurrency})...")

    # 全局並發訊號量 + 網域隔離訊號量 (防止同一 ATS 網域之 Session / Cookie 互斥衝突)
    global_sem = asyncio.Semaphore(max(1, concurrency))
    domain_sems = collections.defaultdict(lambda: asyncio.Semaphore(1))

    async def _worker(idx: int, job: dict) -> bool:
        jid = str(job.get("jobId", "external"))
        url = job.get("url") or job.get("linkedin_url")
        try:
            domain = urlparse(url).netloc.lower()
            # LinkedIn 本身的職缺詳情頁互不衝突，使用唯一鍵避免並發被串行化
            if "linkedin.com" in domain or not domain:
                domain = f"linkedin_{jid}"
        except Exception:
            domain = f"unknown_{jid}"

        async with global_sem:
            async with domain_sems[domain]:
                if not claim_job(jid, "external-agent"):
                    return False
                print(f"\n==========================================")
                print(f"處理外部職缺 ({idx+1}/{len(target_jobs)}): {job.get('company')} - {job.get('title')} [網域: {domain}]")
                print(f"網址: {url}")
                return await apply_single_external_job(context, job, dry_run=dry_run)

    tasks = [_worker(i, j) for i, j in enumerate(target_jobs)]
    await asyncio.gather(*tasks)

    tracer.flush()
    if not dry_run:
        with open(EXTERNAL_QUEUE_FILE, "w", encoding="utf-8") as f:
            json.dump(remaining, f, ensure_ascii=False, indent=2)


async def cli_main():
    parser = argparse.ArgumentParser(description="外部求職系統通用自動投遞 Agent（與一鍵應徵完全獨立）")
    parser.add_argument("--url", default="", help="指定單一外部申請頁面網址")
    parser.add_argument("--from-queue", action="store_true", help="從 external_queue.json 批次處理外部職缺")
    parser.add_argument("--limit", type=int, default=10, help="佇列單次處理上限")
    parser.add_argument("--concurrency", type=int, default=3, help="並發處理數量上限 (預設 3，兼顧極速與防封)")
    parser.add_argument("--company", default="External Company", help="公司名稱")
    parser.add_argument("--title", default="Data / AI Intern", help="職缺名稱")
    parser.add_argument("--job-id", default="manual_ext", help="LinkedIn Job ID")
    parser.add_argument("--dry-run", action="store_true", help="模擬執行，不點擊最終送出")
    args = parser.parse_args()

    if not args.url and not args.from_queue:
        parser.error("請指定 --url <網址> 或 --from-queue")

    async with async_playwright() as p:
        # 1. 確保 Chrome 以獨立後台行程常駐 (專用 Chrome，port 自動偵測)，永不關閉，保持登入狀態、Cookie 與分頁
        import urllib.request, time
        def _ensure_chrome_running():
            try:
                with urllib.request.urlopen(_cdp_url() + "/json/version", timeout=1) as resp:
                    if resp.status == 200:
                        return True
            except Exception:
                pass
            cmd = (
                f'nohup "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" '
                f'--user-data-dir="{USER_DATA_DIR}" '
                f'--profile-directory="Profile 19" '
                f'--remote-debugging-port=9223 '
                f'--remote-allow-origins="*" '
                f'--no-first-run '
                f'--disable-blink-features=AutomationControlled '
                f'>/dev/null 2>&1 &'
            )
            subprocess.Popen(cmd, shell=True)
            for _ in range(25):
                time.sleep(0.3)
                try:
                    with urllib.request.urlopen(_cdp_url() + "/json/version", timeout=1) as resp:
                        if resp.status == 200:
                            break
                except Exception:
                    pass
            # 確保瀏覽器內至少有一個分頁，避免 CDP connect_over_cdp 觸發 setDownloadBehavior 上下文缺失錯誤
            try:
                with urllib.request.urlopen(_cdp_url() + "/json", timeout=1) as resp:
                    tabs = json.loads(resp.read().decode())
                    if not tabs:
                        req = urllib.request.Request(_cdp_url() + "/json/new?about:blank", method="PUT")
                        urllib.request.urlopen(req, timeout=1)
            except Exception:
                pass
            return True

        _ensure_chrome_running()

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

        # 2. 透過 CDP 協議無縫接手瀏覽器
        browser = await p.chromium.connect_over_cdp(_cdp_url())
        context = browser.contexts[0] if browser.contexts else await browser.new_context()

        if args.from_queue:
            await process_queue(context, limit=args.limit, dry_run=args.dry_run, concurrency=args.concurrency)
        else:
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
                update_job_duration(args.job_id, duration_sec, status="closed", note="ATS 職缺已下架或關閉")
                ok = True
            elif ok and not args.dry_run and args.job_id != "manual_ext":
                mark_job_status(args.job_id, "applied", "ExternalApplyAgent")
                update_job_duration(args.job_id, duration_sec, status="applied")
                print(f"  ⏱️ [投遞計時] 職缺 {args.job_id} 投遞成功，耗時 {duration_sec} 秒，已記錄至 jobs.db！")
            elif not ok and not args.dry_run and args.job_id != "manual_ext":
                update_job_duration(args.job_id, duration_sec, status="needs_account", note="未送出或需審查")
            print(f"\n執行結果: {'成功 / 就緒' if ok else '未送出（已轉交人工或 Gemini 審查）'}")
            if ok:
                await page.close()
            else:
                print(f"  📌 [分頁保留] 職缺尚未送出或需審查，該分頁完整保留於瀏覽器中供後續延續！")

        # ⚠️ 注意：此處刻意不關閉 context 與 Chrome，讓瀏覽器視窗與未結案分頁永久留存，下次秒級延續！


if __name__ == "__main__":
    asyncio.run(cli_main())
