"""離線投遞挽具 (FormHarness / SharedApplyCore) 整合與回歸測試。

嚴格遵守：
- 零網路連線（僅載入 tests/fixtures/*.html 的 file:// 或 page.set_content，並封鎖一切 http/https 請求）
- 零真實個資（僅使用 Ada Lovelace、Grace Hopper、ada@example.com 等安全佔位值）
- 絕不送出真實應徵（驗證 dry_run=True 不點擊送出按鈕、ASK_USER 遇證件號即停）
"""

from __future__ import annotations

import asyncio
import importlib
import io
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

import pytest
import yaml
from playwright.async_api import async_playwright

ROOT_DIR = Path(__file__).resolve().parent.parent
FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import applykit_profile  # noqa: E402
import form_harness  # noqa: E402
import shared_apply_core  # noqa: E402
from answerers.base import ASK_USER, AnswerResult, Answerer  # noqa: E402


def _find_chromium_executable() -> str | None:
    """動態搜尋本機 ms-playwright 快取的 Chromium 執行檔（絕不寫死使用者路徑）。"""
    roots = [
        Path.home() / "Library/Caches/ms-playwright",
        Path.home() / ".cache/ms-playwright",
    ]
    patterns = (
        "chromium_headless_shell-*/**/chrome-headless-shell*",
        "chromium-*/**/chrome*",
        "chromium-*/**/Google Chrome for Testing",
    )
    for root in roots:
        if not root.exists():
            continue
        for pat in patterns:
            for cand in sorted(root.glob(pat), reverse=True):
                if cand.is_file() and os.access(cand, os.X_OK):
                    return str(cand)
    return None


async def _launch_offline_browser(pw):
    """優先嘗試預設 Chromium，若預設修訂版不存在則改用本機快取的執行檔。"""
    try:
        return await pw.chromium.launch(headless=True)
    except Exception:
        exe = _find_chromium_executable()
        if not exe:
            raise
        return await pw.chromium.launch(headless=True, executable_path=exe)


async def _new_offline_page(pw):
    """建立封鎖所有外部網路 (http/https) 的離線瀏覽器與分頁。"""
    browser = await _launch_offline_browser(pw)
    context = await browser.new_context()

    async def _block_external(route):
        url = route.request.url.lower()
        if url.startswith(("file://", "data:", "about:", "blob:")):
            await route.continue_()
        else:
            await route.abort()

    await context.route("**/*", _block_external)
    page = await context.new_page()
    return browser, context, page


def _write_temp_profile(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    first_name: str = "Ada",
    last_name: str = "Lovelace",
    email: str = "ada@example.com",
    phone: str = "+65 6123 4567",
    region: str = "sg",
    work_status: str = "Student Pass",
    needs_sponsorship: bool = False,
    can_work_without_sponsorship: bool = True,
    school: str = "Nanyang Technological University",
    degree: str = "Master of Science, Data Science",
    providers: list[str] | None = None,
    ollama_url: str = "http://127.0.0.1:59999/api/generate",
) -> Path:
    resume_path = tmp_path / "resume.pdf"
    resume_path.write_bytes(b"%PDF-1.4\n")
    data = {
        "identity": {
            "first_name": first_name,
            "last_name": last_name,
            "preferred_name": first_name,
            "email": email,
            "phone": phone,
            "nationality": "Taiwan",
            "linkedin_url": "https://www.linkedin.com/in/example-candidate",
        },
        "location": {
            "city": "Singapore",
            "address": "1 Example Road",
            "postal_code": "119077",
            "country": "Singapore",
        },
        "region": region,
        "work_authorization": {
            "status": work_status,
            "needs_sponsorship": needs_sponsorship,
            "can_work_without_sponsorship": can_work_without_sponsorship,
            "notice_period_days": 0,
        },
        "education": {
            "current_school": school,
            "degree": degree,
            "enrolment": "2026-08",
            "expected_graduation": "2027-06",
            "previous_school": "Example College",
            "previous_degree": "Bachelor of Science",
            "gpa": "4.0 / 4.3",
        },
        "availability": {
            "internship_start": "2027-01-11",
            "internship_end": "2027-06-30",
            "full_time_or_part_time": "Full-time",
            "days_per_week": 5,
            "credit_bearing": True,
        },
        "compensation": {
            "expected_monthly": "1800",
            "currency": "SGD",
        },
        "documents": {
            "resume": str(resume_path),
            "transcript": "",
            "cover_letter_template": "",
        },
        "search": {
            "keywords": ["data analyst intern"],
            "locations": ["Singapore"],
            "exclude_companies": [],
            "min_fit": 4,
            "daily_limit": 10,
        },
        "answering": {
            "providers": providers or ["ollama", "rules_only"],
            "ollama_model": "qwen3:8b",
            "ollama_url": ollama_url,
        },
    }
    profile_path = tmp_path / "profile.yaml"
    profile_path.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")

    monkeypatch.setenv("APPLYKIT_DIR", str(tmp_path))
    monkeypatch.setenv("APPLYKIT_PROFILE", str(profile_path))
    monkeypatch.setattr(applykit_profile, "APPLYKIT_DIR", tmp_path)
    monkeypatch.setattr(applykit_profile, "PROFILE_PATH", profile_path)
    applykit_profile._cache = None
    shared_apply_core.PENDING_USER_QUESTIONS.clear()
    return profile_path


class _StubOpenAnswerer(Answerer):
    """離線測試用自訂 Answerer provider，用以驗證開放題確實經由 answerers/ 調度。"""

    name = "stub_open"

    def __init__(self, reply_text: str):
        self.reply_text = reply_text
        self.calls: list[tuple[str, dict]] = []

    def is_available(self) -> bool:
        return True

    def answer(self, question_text: str, job_info: dict | None = None, prompt: str = "") -> AnswerResult:
        self.calls.append((question_text, dict(job_info or {})))
        return AnswerResult(
            answer=self.reply_text,
            provider=self.name,
            needs_user=False,
            reason="stub answerer",
        )


class _FakeHTTPResponse:
    def __init__(self, body: bytes):
        self._buf = io.BytesIO(body)

    def read(self) -> bytes:
        return self._buf.read()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


@pytest.fixture(autouse=True)
def _cleanup_state():
    yield
    applykit_profile._cache = None
    shared_apply_core.PENDING_USER_QUESTIONS.clear()


# ---------------------------------------------------------------------------
# 1. LinkedIn Easy Apply 多步驟離線端對端測試
# ---------------------------------------------------------------------------


def test_linkedin_easy_apply_multistep_dry_run_e2e(tmp_path, monkeypatch):
    _write_temp_profile(tmp_path, monkeypatch)
    stub = _StubOpenAnswerer("Excited to contribute data engineering and analytics skills at Example Analytics.")

    def _custom_open_answer(question: str, job_info: dict | None = None) -> str:
        return shared_apply_core.ask_claude_or_local_fallback(
            question,
            job_info,
            providers=[stub, "rules_only"],
        )

    async def _run():
        async with async_playwright() as pw:
            browser, _, page = await _new_offline_page(pw)
            try:
                fixture_url = (FIXTURES_DIR / "linkedin_easy_apply.html").resolve().as_uri()
                await page.goto(fixture_url)
                job_info = {
                    "jobId": "easy-1001",
                    "company": "Example Analytics",
                    "title": "Data Analyst Intern",
                    "url": fixture_url,
                    "applyType": "easy",
                }
                harness = form_harness.FormHarness(page, job_info, dry_run=True)
                res = await harness.run_form(dry_run=True, ask_open_func=_custom_open_answer)

                assert res["ok"] is True
                assert res["status"] == "DRY_RUN_READY"
                assert res["dry_run"] is True
                assert res["submitted"] is False
                assert res["button_found"] is True
                assert res["button_text"] == "Submit application"
                assert res["steps"] == 3

                # 驗證 Step 1 與 Step 2 填寫內容，以及 Review 頁面呈現
                assert await page.locator("#easy-first-name").input_value() == "Ada"
                assert await page.locator("#easy-last-name").input_value() == "Lovelace"
                assert await page.locator("#easy-full-name").input_value() == "Ada Lovelace"
                assert await page.locator("#easy-email").input_value() == "ada@example.com"
                assert await page.locator("#easy-phone").input_value() == "+65 6123 4567"
                assert await page.locator("#easy-sponsorship").input_value() == "No"
                assert await page.locator("#sg-citizen-no").is_checked() is True
                assert "Example Analytics" in await page.locator("#easy-why").input_value()

                review_txt = await page.locator("#review-summary").inner_text()
                assert "Ada Lovelace" in review_txt
                assert "No" in review_txt

                # 驗證 dry_run 絕對沒有點擊送出或導航
                assert await page.locator("#easy-apply-form").get_attribute("data-submitted") is None
                assert await page.evaluate("() => window.__submitClicks") == 0
                assert page.url == fixture_url
                assert len(stub.calls) == 1
                assert "why do you want to work here" in stub.calls[0][0].lower()
            finally:
                await browser.close()

    asyncio.run(_run())


def test_playwright_direct_apply_modal_dry_run_respects_no_submit(tmp_path, monkeypatch):
    _write_temp_profile(tmp_path, monkeypatch)
    import playwright_direct_apply

    importlib.reload(playwright_direct_apply)

    async def _run():
        async with async_playwright() as pw:
            browser, _, page = await _new_offline_page(pw)
            try:
                fixture_url = (FIXTURES_DIR / "linkedin_easy_apply.html").resolve().as_uri()
                await page.goto(fixture_url)
                job_info = {
                    "jobId": "easy-1002",
                    "company": "Example Analytics",
                    "title": "Data Analyst Intern",
                    "url": fixture_url,
                    "applyType": "easy",
                }
                ok = await playwright_direct_apply.process_easy_apply_modal(page, job_info, dry_run=True)
                assert ok is True
                assert await page.locator("#easy-first-name").input_value() == "Ada"
                assert await page.locator("#easy-last-name").input_value() == "Lovelace"
                assert await page.locator("#easy-email").input_value() == "ada@example.com"
                assert await page.locator("#easy-apply-form").get_attribute("data-submitted") is None
                assert await page.evaluate("() => window.__submitClicks") == 0
                assert (tmp_path / "answers.md").exists()
            finally:
                await browser.close()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 2. Workday 樣式表單 + NameGuard + ExternalApplyAgent 離線測試
# ---------------------------------------------------------------------------


def test_workday_form_name_guard_and_dry_run(tmp_path, monkeypatch):
    _write_temp_profile(tmp_path, monkeypatch)

    # 模擬透過 Ollama 回傳開放題擬答（完全離線攔截 urlopen）
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda req, timeout=60: _FakeHTTPResponse(
            json.dumps({"response": "My Master's research and Python data work align closely with this role."}).encode("utf-8")
        ),
    )

    async def _run():
        async with async_playwright() as pw:
            browser, _, page = await _new_offline_page(pw)
            try:
                fixture_url = (FIXTURES_DIR / "workday_application.html").resolve().as_uri()
                await page.goto(fixture_url)

                # 先驗證初始 DOM 確為顛倒全大寫錯誤值
                assert await page.locator("#name--legalName--firstName").input_value() == "LOVELACE"
                assert await page.locator("#name--legalName--lastName").input_value() == "ADA"
                assert await page.locator("#name--legalName--fullName").input_value() == "LOVELACE ADA"

                job_info = {
                    "jobId": "wd-2001",
                    "company": "Workday Demo Corp",
                    "title": "Data Scientist Intern",
                    "url": fixture_url,
                    "applyType": "external",
                }
                harness = form_harness.FormHarness(page, job_info, dry_run=True)
                res = await harness.run_form(dry_run=True)

                assert res["ok"] is True
                assert res["status"] == "DRY_RUN_READY"
                assert res["submitted"] is False
                assert res["button_found"] is True
                assert res["button_text"] == "Submit"

                # NameGuard 校正為正確 Title Case 且非顛倒
                assert await page.locator("#name--legalName--firstName").input_value() == "Ada"
                assert await page.locator("#name--legalName--lastName").input_value() == "Lovelace"
                assert await page.locator("#name--legalName--fullName").input_value() == "Ada Lovelace"

                # 含冒號 id 的 Email、學校選 NTU、Sponsorship 選精確 "No"（不可誤選 "Not sure"）
                assert await page.locator("input[data-automation-id='email']").input_value() == "ada@example.com"
                assert await page.locator("#wd-school").input_value() == "Nanyang Technological University"
                assert await page.locator("#wd-sponsorship").input_value() == "No"
                assert "Master's research" in await page.locator("#wd-why").input_value()

                # 絕不點擊送出
                assert await page.locator("#workday-form").get_attribute("data-submitted") is None
                assert await page.evaluate("() => window.__submitClicks") == 0
                assert page.url == fixture_url
            finally:
                await browser.close()

    asyncio.run(_run())


def test_external_apply_agent_workday_dry_run_e2e(tmp_path, monkeypatch):
    _write_temp_profile(tmp_path, monkeypatch)
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda req, timeout=60: _FakeHTTPResponse(
            json.dumps({"response": "Strong analytical and engineering background."}).encode("utf-8")
        ),
    )

    import external_apply_agent

    importlib.reload(external_apply_agent)
    monkeypatch.setattr(external_apply_agent, "JOBS_TG_PY", tmp_path / "no_tracker.py")
    monkeypatch.setattr(external_apply_agent, "escalate_unverified_job_to_gemini", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("should pass SubmitGuard")))

    async def _run():
        async with async_playwright() as pw:
            browser, _, page = await _new_offline_page(pw)
            try:
                fixture_url = (FIXTURES_DIR / "workday_application.html").resolve().as_uri()
                await page.goto(fixture_url)
                job_info = {
                    "jobId": "wd-ext-2002",
                    "company": "Workday Demo Corp",
                    "title": "Data Intern",
                    "url": fixture_url,
                    "applyType": "external",
                }
                ok = await external_apply_agent.run_external_apply(page, job_info, dry_run=True)
                assert ok is True
                assert await page.locator("#name--legalName--firstName").input_value() == "Ada"
                assert await page.locator("#name--legalName--lastName").input_value() == "Lovelace"
                assert await page.locator("#wd-sponsorship").input_value() == "No"
                assert await page.locator("#wd-school").input_value() == "Nanyang Technological University"
                assert await page.locator("#workday-form").get_attribute("data-submitted") is None
                assert await page.evaluate("() => window.__submitClicks") == 0
            finally:
                await browser.close()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 3. 證件號碼邊界 (NRIC / FIN / Passport -> ASK_USER) 測試
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "fixture_name,input_selector,expected_keyword",
    [
        ("ats_with_id_boundary.html", "#gov-nric", "nric"),
        ("ats_passport_boundary.html", "#p-passport", "passport"),
    ],
)
def test_id_number_boundary_stops_and_never_autofills(
    tmp_path, monkeypatch, fixture_name, input_selector, expected_keyword
):
    _write_temp_profile(tmp_path, monkeypatch)
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda req, timeout=60: _FakeHTTPResponse(
            json.dumps({"response": "Tailored answer via answerers."}).encode("utf-8")
        ),
    )

    async def _run():
        async with async_playwright() as pw:
            browser, _, page = await _new_offline_page(pw)
            try:
                fixture_url = (FIXTURES_DIR / fixture_name).resolve().as_uri()
                await page.goto(fixture_url)
                job_info = {
                    "jobId": f"id-{expected_keyword}",
                    "company": "SecureCorp",
                    "title": "Engineer Intern",
                    "url": fixture_url,
                    "applyType": "external",
                }
                harness = form_harness.FormHarness(page, job_info, dry_run=False)
                res = await harness.run_form(dry_run=False)

                # 其他無害欄位正常填妥，但證件號必須留空且停下來回報 ASK_USER
                assert await page.locator("select[name='sponsorship']").input_value() == "No"
                assert "Tailored answer" in await page.locator("textarea[name='why_here']").input_value()
                assert await page.locator(input_selector).input_value() == ""

                assert res["ok"] is False
                assert res["status"] == "ASK_USER"
                assert res["submitted"] is False
                assert any(expected_keyword in f.lower() for f in res["ask_user_fields"])
                assert any(expected_keyword in q["question"].lower() and q["answer"] == ASK_USER for q in shared_apply_core.PENDING_USER_QUESTIONS)

                # 即便呼叫 submit_guard(dry_run=False)，也必須攔截且不送出
                guard = await harness.submit_guard(dry_run=False)
                assert guard["ok"] is False
                assert guard["submitted"] is False
                assert await page.locator("form").get_attribute("data-submitted") is None
                assert await page.evaluate("() => window.__submitClicks") == 0
            finally:
                await browser.close()

    asyncio.run(_run())


def test_safe_fill_text_and_open_question_refuse_id_fields(tmp_path, monkeypatch):
    _write_temp_profile(tmp_path, monkeypatch)
    # 即使 LLM provider 企圖提供任何值，Passport / NRIC 仍必須回傳 ASK_USER
    assert shared_apply_core.ask_claude_or_local_fallback("Passport Number", {}) == ASK_USER
    assert shared_apply_core.ask_claude_or_local_fallback("NRIC / FIN Number", {}) == ASK_USER
    # 但 "Name as per Passport" 仍正常回傳全名
    assert shared_apply_core.ask_claude_or_local_fallback("Full Name (as per Passport)", {}) == "Ada Lovelace"

    async def _run():
        async with async_playwright() as pw:
            browser, _, page = await _new_offline_page(pw)
            try:
                await page.goto((FIXTURES_DIR / "ats_with_id_boundary.html").resolve().as_uri())
                harness = form_harness.FormHarness(page, {"jobId": "id-guard"}, dry_run=True)
                nric_inp = page.locator("#gov-nric")

                # 即使外部誤傳假證號或 ASK_USER，safe_fill_text 也必須攔截且保持空白
                ok1 = await harness.safe_fill_text(nric_inp, "S1234567A", "NRIC / FIN Number")  # pii-gate: allow 測試防誤填假值
                ok2 = await harness.safe_fill_text(nric_inp, ASK_USER, "NRIC / FIN Number")
                assert ok1 is False
                assert ok2 is False
                assert await nric_inp.input_value() == ""
            finally:
                await browser.close()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 4. 開放式問答經由 answerers/ 調度與降級紀錄測試
# ---------------------------------------------------------------------------


def test_open_ended_question_routes_through_answerers_and_records_pending_on_fallback(tmp_path, monkeypatch):
    _write_temp_profile(tmp_path, monkeypatch, providers=["rules_only"])

    async def _run():
        async with async_playwright() as pw:
            browser, _, page = await _new_offline_page(pw)
            try:
                await page.set_content(
                    """
                    <form id="q-form">
                      <label for="why">Why do you want to work here?</label>
                      <textarea id="why" name="why"></textarea>
                      <button type="submit">Submit</button>
                    </form>
                    """
                )
                # 1) rules_only 無法回答開放題 -> 不應寫入硬編碼文字，應記錄 PENDING_USER_QUESTIONS
                harness = form_harness.FormHarness(page, {"company": "OpenTest", "title": "Intern"}, dry_run=True)
                step_res = await harness.fill_current_step()
                assert await page.locator("#why").input_value() == ""
                assert "Why do you want to work here?" in step_res["unanswered"]
                assert any(
                    q["question"] == "Why do you want to work here?" and q["provider"] == "rules_only"
                    for q in shared_apply_core.PENDING_USER_QUESTIONS
                )

                # 2) 設定自訂 answerer -> 開放題取得客製化擬答並寫入 textarea
                stub = _StubOpenAnswerer("Custom answerer response for OpenTest.")
                await harness.fill_current_step(
                    ask_open_func=lambda q, j=None: shared_apply_core.ask_claude_or_local_fallback(q, j, providers=[stub])
                )
                assert await page.locator("#why").input_value() == "Custom answerer response for OpenTest."
                assert stub.calls[0][0] == "Why do you want to work here?"
            finally:
                await browser.close()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 5. 工作許可與贊助題目變體測試
# ---------------------------------------------------------------------------


def test_work_authorization_dropdown_variants(tmp_path, monkeypatch):
    # Case A: Student Pass, needs_sponsorship=False, can_work_without_sponsorship=True
    _write_temp_profile(
        tmp_path,
        monkeypatch,
        work_status="Student Pass",
        needs_sponsorship=False,
        can_work_without_sponsorship=True,
    )
    assert shared_apply_core.resolve_option("Will you require visa sponsorship?", ["Select an option", "Yes", "No"]) == "No"
    assert shared_apply_core.resolve_option("Can you work without visa sponsorship?", ["Yes", "No"]) == "Yes"
    assert shared_apply_core.resolve_option("Current Work Pass", ["Singapore Citizen", "PR", "Student Pass", "Employment Pass"]) == "Student Pass"
    assert shared_apply_core.resolve_option("Are you a Singapore Citizen or PR?", ["Yes", "No"]) == "No"

    # Case B: Employment Pass, needs_sponsorship=True, can_work_without_sponsorship=False
    sub_dir = tmp_path / "ep"
    sub_dir.mkdir()
    _write_temp_profile(
        sub_dir,
        monkeypatch,
        work_status="Employment Pass",
        needs_sponsorship=True,
        can_work_without_sponsorship=False,
    )
    assert shared_apply_core.resolve_option("Will you require visa sponsorship?", ["Select an option", "Yes", "No"]) == "Yes"
    assert shared_apply_core.resolve_option("Can you work without visa sponsorship?", ["Yes", "No"]) == "No"
    assert shared_apply_core.resolve_option("Current Work Pass", ["Singapore Citizen", "Student Pass", "Employment Pass"]) == "Employment Pass"


# ---------------------------------------------------------------------------
# 6. Bug 回歸測試（針對修復的每個真實問題）
# ---------------------------------------------------------------------------


def test_regression_form_harness_imports_cleanly_without_profile_and_no_wipe(tmp_path):
    """回歸測試：未建立 profile.yaml 時匯入 form_harness 不可炸 ProfileError，且 apply_name_guard 不可把現有欄位清空。"""
    missing = tmp_path / "missing_profile.yaml"
    env = dict(os.environ, APPLYKIT_DIR=str(tmp_path), APPLYKIT_PROFILE=str(missing))
    script = (
        "import form_harness as fh; "
        "assert fh.STD_APPLY_FIRST_NAME == ''; "
        "assert fh.STD_APPLY_LAST_NAME == ''; "
        "assert fh.CANDIDATE_FULL_NAME == ''; "
        "assert fh.FormHarness(None, {}) is not None"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(ROOT_DIR),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"


def test_regression_dynamic_profile_switch_without_module_reload(tmp_path, monkeypatch):
    """回歸測試：form_harness 與 shared_apply_core 已匯入後再切換 APPLYKIT_PROFILE / APPLYKIT_DIR，不可保留舊人快取。"""
    dir_a = tmp_path / "prof_a"
    dir_b = tmp_path / "prof_b"
    dir_a.mkdir()
    dir_b.mkdir()

    # Profile A
    _write_temp_profile(
        dir_a,
        monkeypatch,
        first_name="Ada",
        last_name="Lovelace",
        school="Nanyang Technological University",
        needs_sponsorship=False,
    )
    assert form_harness._candidate_names() == ("Ada", "Lovelace", "Ada Lovelace")

    # 切換至 Profile B（不重新 reload 模組）
    _write_temp_profile(
        dir_b,
        monkeypatch,
        first_name="Grace",
        last_name="Hopper",
        email="grace@example.com",
        phone="+1 555 010 9999",
        region="_default",
        work_status="Citizen",
        needs_sponsorship=True,
        can_work_without_sponsorship=False,
        school="Example Institute of Technology",
        degree="Bachelor of Science",
    )

    async def _run():
        async with async_playwright() as pw:
            browser, _, page = await _new_offline_page(pw)
            try:
                await page.goto((FIXTURES_DIR / "workday_application.html").resolve().as_uri())
                harness = form_harness.FormHarness(page, {"jobId": "switch-1", "company": "SwitchCo", "title": "SWE"}, dry_run=True)
                await harness.run_form(
                    dry_run=True,
                    ask_open_func=lambda _q, _j=None: "Excited to join SwitchCo.",
                )
                # 必須套用 Profile B（Grace Hopper），絕不可套用舊快取 Ada Lovelace
                assert await page.locator("#name--legalName--firstName").input_value() == "Grace"
                assert await page.locator("#name--legalName--lastName").input_value() == "Hopper"
                assert await page.locator("#name--legalName--fullName").input_value() == "Grace Hopper"
                assert await page.locator("input[data-automation-id='email']").input_value() == "grace@example.com"
                assert await page.locator("#wd-sponsorship").input_value() == "Yes"
                assert await page.locator("#wd-school").input_value() == "Other"

                shared_apply_core.record_application_answers(harness.job_info, harness.audit_log)
                assert (dir_b / "answers.md").exists()
                assert not (dir_a / "answers.md").exists()
            finally:
                await browser.close()

    asyncio.run(_run())


def test_regression_name_guard_fixed_position_snake_case_and_exclusions(tmp_path, monkeypatch):
    """回歸測試：position:fixed 欄位、snake_case 屬性、Legal Name 子欄位不可誤覆寫、推薦人欄位不可誤改。"""
    _write_temp_profile(tmp_path, monkeypatch)

    async def _run():
        async with async_playwright() as pw:
            browser, _, page = await _new_offline_page(pw)
            try:
                await page.set_content(
                    """
                    <div style="position: fixed; top: 10px; left: 10px;">
                      <label for="first_name">Legal Name - Given Name</label>
                      <input id="first_name" name="first_name" type="text" value="LOVELACE" style="position: fixed;">
                    </div>
                    <div>
                      <label for="last_name">Legal Name - Family Name</label>
                      <input id="last_name" name="last_name" type="text" value="ADA">
                    </div>
                    <div>
                      <label for="ref_first">Referrer's First Name</label>
                      <input id="ref_first" name="referrer_first_name" type="text" value="Charles">
                    </div>
                    """
                )
                changed = await form_harness.apply_name_guard(page)
                assert changed is True
                assert await page.locator("#first_name").input_value() == "Ada"
                assert await page.locator("#last_name").input_value() == "Lovelace"
                assert await page.locator("#ref_first").input_value() == "Charles"
            finally:
                await browser.close()

    asyncio.run(_run())


def test_regression_safe_select_exact_match_and_valueless_option(tmp_path, monkeypatch):
    """回歸測試：safe_select_dropdown 必須優先完全比對 'No'（不誤選先出現的 'Not sure'）且支援無 value 屬性的 <option>。"""
    _write_temp_profile(tmp_path, monkeypatch)

    async def _run():
        async with async_playwright() as pw:
            browser, _, page = await _new_offline_page(pw)
            try:
                await page.set_content(
                    """
                    <label for="sp">Require sponsorship?</label>
                    <select id="sp">
                      <option>Please select</option>
                      <option>Not sure</option>
                      <option>No</option>
                      <option>Yes</option>
                    </select>
                    """
                )
                harness = form_harness.FormHarness(page, {"jobId": "sel-1"}, dry_run=True)
                ok = await harness.safe_select_dropdown(page.locator("#sp"), "No", "Require sponsorship?")
                assert ok is True
                assert await page.locator("#sp").input_value() == "No"
            finally:
                await browser.close()

    asyncio.run(_run())


def test_regression_diagnose_and_heal_never_writes_ask_user_token(tmp_path, monkeypatch):
    """回歸測試：紅字報錯欄位為 NRIC / Passport 時，diagnose_and_heal 不可把 '__ASK_USER__' 寫進輸入框。"""
    _write_temp_profile(tmp_path, monkeypatch)

    async def _run():
        async with async_playwright() as pw:
            browser, _, page = await _new_offline_page(pw)
            try:
                await page.set_content(
                    """
                    <div class="fb-field" data-automation-id="formField-nric">
                      <label for="nric_err">NRIC / FIN Number *</label>
                      <input id="nric_err" type="text" aria-invalid="true">
                      <div class="artdeco-inline-feedback--error">This field is required</div>
                    </div>
                    <div class="fb-field" data-automation-id="formField-pass">
                      <label for="pass_err">Passport Number *</label>
                      <input id="pass_err" type="text" aria-invalid="true">
                      <div class="artdeco-inline-feedback--error">This field is required</div>
                    </div>
                    """
                )
                job_info = {"jobId": "heal-id"}
                harness = form_harness.FormHarness(page, job_info, dry_run=True)
                await harness.diagnose_and_heal(shared_apply_core.resolve_option)

                assert await page.locator("#nric_err").input_value() == ""
                assert await page.locator("#pass_err").input_value() == ""
                assert "NRIC / FIN Number" in job_info.get("_ask_user_fields", [])
                assert "Passport Number" in job_info.get("_ask_user_fields", [])
            finally:
                await browser.close()

    asyncio.run(_run())


def test_regression_verify_pre_submit_invariants_catches_dom_anomalies_and_ignores_hidden_errors(tmp_path, monkeypatch):
    """回歸測試：hidden error 不可誤觸阻擋；DOM 姓名顛倒／全大寫或可視錯誤必須阻擋送出。"""
    _write_temp_profile(tmp_path, monkeypatch)

    async def _run():
        async with async_playwright() as pw:
            browser, _, page = await _new_offline_page(pw)
            try:
                await page.set_content(
                    """
                    <form id="f">
                      <label for="fn">Given Name</label>
                      <input id="fn" type="text" value="Ada">
                      <label for="ln">Family Name</label>
                      <input id="ln" type="text" value="Lovelace">
                      <div class="artdeco-inline-feedback--error" style="display:none">Hidden error</div>
                      <button type="submit">Submit application</button>
                    </form>
                    """
                )
                harness = form_harness.FormHarness(page, {"jobId": "inv-1"}, dry_run=True)
                safe_ok, _, viols_ok = await harness.verify_pre_submit_invariants()
                assert safe_ok is True, viols_ok

                # 故意把 DOM 改回顛倒且不跑 auto_correct，直接檢查 verify_pre_submit_invariants 能否抓到
                await page.locator("#fn").fill("Lovelace")
                await page.locator("#ln").fill("ADA")
                safe_bad, _, viols_bad = await harness.verify_pre_submit_invariants()
                assert safe_bad is False
                assert any("Given Name" in v for v in viols_bad)
                assert any("Family Name" in v for v in viols_bad)
            finally:
                await browser.close()

    asyncio.run(_run())


def test_regression_workday_formlabel_opaque_id_and_sponsorship_autocorrect(tmp_path, monkeypatch):
    """回歸測試：Workday formLabel 搭配無意義 id（僅靠 [data-automation-id*='label' i] 識別）及錯選簽證擔保下拉之送出前自我修正。"""
    _write_temp_profile(tmp_path, monkeypatch, needs_sponsorship=False, can_work_without_sponsorship=True)

    async def _run():
        async with async_playwright() as pw:
            browser, _, page = await _new_offline_page(pw)
            try:
                await page.set_content(
                    """
                    <form id="wd-opaque">
                      <div data-automation-id="legalNameSection">
                        <div data-automation-id="formField-a1">
                          <span data-automation-id="formLabel">Given Name*</span>
                          <input id="field-1:0" type="text" value="LOVELACE">
                        </div>
                        <div data-automation-id="formField-a2">
                          <span data-automation-id="formLabel">Family Name*</span>
                          <input id="field-2:0" type="text" value="ADA">
                        </div>
                      </div>
                      <div data-automation-id="formField-sp">
                        <span data-automation-id="formLabel">Will you require visa sponsorship?</span>
                        <select id="sp-sel">
                          <option value="Yes" selected>Yes</option>
                          <option value="No">No</option>
                        </select>
                      </div>
                      <div data-automation-id="formField-why">
                        <label for="why-req">Why do you want to work here? *</label>
                        <textarea id="why-req" required></textarea>
                      </div>
                      <button type="submit">Submit</button>
                    </form>
                    """
                )
                harness = form_harness.FormHarness(page, {"jobId": "wd-opaque"}, dry_run=True)

                # 先驗證必填 textarea 留空時，submit_guard 應攔截而非說 OK
                blocked = await harness.submit_guard(dry_run=True)
                assert blocked["ok"] is False
                assert blocked["submitted"] is False
                assert any("必填欄位尚未填寫" in v for v in blocked["violations"])

                # 即使只有 submit_guard，auto_correct_pre_submit 也已把姓名與錯誤的 Yes 簽證擔保修正為正確值
                assert await page.locator("#field-1\\:0").input_value() == "Ada"
                assert await page.locator("#field-2\\:0").input_value() == "Lovelace"
                assert await page.locator("#sp-sel").input_value() == "No"

                # 補填 textarea 後，submit_guard(dry_run=True) 應通過並停在送出前
                await page.locator("#why-req").fill("Strong fit for the analytics team.")
                ready = await harness.submit_guard(dry_run=True)
                assert ready["ok"] is True
                assert ready["submitted"] is False
                assert ready["button_found"] is True
                assert ready["button_text"] == "Submit"
            finally:
                await browser.close()

    asyncio.run(_run())



# ---------------------------------------------------------------------------
# 7. 同意書邊界與日期格式回歸（2026-12-06 真實送出路徑打本機假 ATS 時抓到）
# ---------------------------------------------------------------------------


def test_never_check_consent_patterns_cover_background_medical_and_ai_declarations():
    import external_apply_agent

    importlib.reload(external_apply_agent)
    must_stop = [
        "I consent to a background check",
        "I agree to a background screening and credit check",
        "I consent to a pre-employment medical examination",
        "I authorise a criminal record check",
        "I declare that I did not use AI tools to complete this application",
        "我同意接受背景調查",
        "本人聲明未使用 AI 工具完成本次申請",
    ]
    may_tick = [
        "I agree to the Terms of Service and Privacy Policy",
        "I consent to the collection of my personal data",
        "I acknowledge the data protection notice",
        "Keep me informed about future opportunities",
    ]
    for label in must_stop:
        assert external_apply_agent._needs_user_consent(label), label
    for label in may_tick:
        assert not external_apply_agent._needs_user_consent(label), label


def test_graduation_value_follows_the_label_format_hint(tmp_path, monkeypatch):
    _write_temp_profile(tmp_path, monkeypatch)

    import external_apply_agent

    importlib.reload(external_apply_agent)
    # profile 的 expected_graduation 是 2027-06
    assert external_apply_agent.match_fact_for_text_field("Expected Graduation (YYYY-MM) *")[0] == "2027-06"
    assert external_apply_agent.match_fact_for_text_field("Expected graduation (MM/YYYY)")[0] == "06/2027"
    assert external_apply_agent.match_fact_for_text_field("Graduation Year")[0] == "2027"
    # 日期格只收日期，不收整段可實習期間的說明
    assert external_apply_agent.match_fact_for_text_field("Earliest Start Date")[0] == "2027-01-11"
    assert "Available" in external_apply_agent.match_fact_for_text_field("Availability")[0]


def test_background_check_consent_is_never_ticked_and_halts_submission(tmp_path, monkeypatch):
    """背景調查／體檢／「未使用 AI」同意書必須停下交給使用者，純條款同意則照舊勾選。"""
    _write_temp_profile(tmp_path, monkeypatch, providers=["rules_only"])

    import external_apply_agent

    importlib.reload(external_apply_agent)

    async def _run():
        async with async_playwright() as pw:
            browser, _, page = await _new_offline_page(pw)
            try:
                fixture_url = (FIXTURES_DIR / "ats_consent_boundary.html").resolve().as_uri()
                await page.goto(fixture_url)
                job_info = {
                    "jobId": "consent-guard",
                    "company": "Example Analytics",
                    "title": "Data Analyst Intern",
                    "url": fixture_url,
                    "applyType": "external",
                }
                harness = form_harness.FormHarness(page, job_info, dry_run=True)
                await external_apply_agent.fill_external_step(
                    page,
                    job_info,
                    harness,
                    shared_apply_core.resolve_option,
                    lambda q, ji=None: "Offline rules answer.",
                )

                assert await page.locator("#consent-background").is_checked() is False
                assert await page.locator("#consent-medical").is_checked() is False
                assert await page.locator("#consent-noai").is_checked() is False
                assert await page.locator("#consent-terms").is_checked() is True

                flagged = job_info.get("_ask_user_fields") or []
                joined = " ".join(flagged)
                assert "background check" in joined
                assert "medical" in joined
                assert "did not use AI" in joined

                # 日期格式也要照標籤走
                assert await page.locator("#cand-grad").input_value() == "2027-06"
                assert await page.locator("#cand-start").input_value() == "2027-01-11"
            finally:
                await browser.close()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 8. 以真實背景跑完整表單時抓到的五個欄位對應錯誤（2026-12-06）
# ---------------------------------------------------------------------------


def test_preferred_name_is_not_mistaken_for_a_referral_field(tmp_path, monkeypatch):
    """"preferred name" 裡面含有 "referred"，子字串比對會把慣用名答成 N/A。"""
    _write_temp_profile(tmp_path, monkeypatch)

    import answer_facts
    import external_apply_agent

    importlib.reload(answer_facts)
    importlib.reload(external_apply_agent)

    assert external_apply_agent.match_fact_for_text_field("Preferred Name")[0] == "Ada"
    assert external_apply_agent.match_fact_for_text_field("Referred by")[0] == "N/A"
    assert answer_facts._REFERRAL.search("Employee referral name")
    assert not answer_facts._REFERRAL.search("Preferred Name")


def test_previous_education_fields_are_not_filled_with_the_current_school(tmp_path, monkeypatch):
    _write_temp_profile(tmp_path, monkeypatch)

    import external_apply_agent

    importlib.reload(external_apply_agent)
    m = external_apply_agent.match_fact_for_text_field
    assert m("Current School / University")[0] == "Nanyang Technological University"
    assert m("Previous Institution")[0] == "Example College"
    assert m("Undergraduate University")[0] == "Example College"
    assert m("Previous Qualification")[0] == "Bachelor of Science"
    assert m("Highest qualification obtained")[0] == "Bachelor of Science"


def test_phone_field_with_a_country_code_hint_gets_the_whole_number(tmp_path, monkeypatch):
    """「Mobile Number (with country code)」要完整號碼；只有「Country Code」才填國碼。"""
    _write_temp_profile(tmp_path, monkeypatch)

    import answer_facts

    importlib.reload(answer_facts)
    assert answer_facts._is_phone_code_field("Country Code") is True
    assert answer_facts._is_phone_code_field("Phone country code") is True
    assert answer_facts._is_phone_code_field("國碼") is True
    assert answer_facts._is_phone_code_field("Mobile Number (with country code)") is False
    assert answer_facts._is_phone_code_field("手機號碼（含國碼）") is False
    assert answer_facts._is_phone_code_field("Contact Number") is False


def test_model_answer_does_not_keep_the_question_it_echoed_back(tmp_path, monkeypatch):
    _write_temp_profile(tmp_path, monkeypatch)

    import answer_facts

    importlib.reload(answer_facts)
    q = "Describe a data project you have worked on."
    echoed = "Describe a data project you have worked on.  \nI led the invoice analysis."
    assert answer_facts.clean_open_answer(echoed, q) == "I led the invoice analysis."
    assert answer_facts.clean_open_answer("I led the invoice analysis.", q) == "I led the invoice analysis."


def test_experience_questions_stop_instead_of_inventing_a_project(tmp_path, monkeypatch):
    """profile 沒填 experience 時，要具體經歷的題目一律留給使用者，不給模型編。"""
    _write_temp_profile(tmp_path, monkeypatch, providers=["rules_only"])

    importlib.reload(shared_apply_core)
    monkeypatch.setattr(
        shared_apply_core, "ask_open_question",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("不該問模型")),
    )
    shared_apply_core.PENDING_USER_QUESTIONS.clear()

    assert shared_apply_core.ask_claude_or_local_fallback(
        "Describe a data project you have worked on.", {}) == ""
    assert shared_apply_core.ask_claude_or_local_fallback(
        "Tell us about a time you led a team.", {}) == ""
    assert len(shared_apply_core.PENDING_USER_QUESTIONS) == 2

    # 填了 experience 之後就正常交給 answerers
    prof = yaml.safe_load((tmp_path / "profile.yaml").read_text(encoding="utf-8"))
    prof["experience"] = {"summary": "Analyst with three years of Python.",
                          "projects": "", "skills": []}
    (tmp_path / "profile.yaml").write_text(
        yaml.safe_dump(prof, allow_unicode=True, sort_keys=False), encoding="utf-8")
    applykit_profile._cache = None
    assert shared_apply_core._has_experience_material() is True


# ---------------------------------------------------------------------------
# 9. 公司排除清單的比對（2026-12-06 真實 scan --dry-run 時抓到）
# ---------------------------------------------------------------------------

def test_exclusion_matches_regardless_of_corporate_suffix():
    """清單寫「Sea Limited」要擋住公司名只寫「Sea」的職缺。

    舊版是單向子字串比對（ex in company），「Sea Limited」不在「Sea」裡面，
    所以 Sea 的職缺真的進了待投清單——而使用者明確說過不投這一家。
    """
    from applykit_profile import is_excluded_company as excluded
    ex = ["Shopee", "SPX Express", "Sea Limited"]

    # 清單比公司名長：後綴正規化後要相等
    assert excluded("Sea", ex)
    assert excluded("Sea Ltd", ex)
    assert excluded("Sea Group", ex)
    # 清單比公司名短：前綴相符
    assert excluded("Shopee Singapore Pte Ltd", ex)
    assert excluded("SPX Express Singapore", ex)


def test_exclusion_does_not_overreach_to_unrelated_names():
    """「Sea」不該擋掉 Seagate，也不該擋掉名字中間剛好有 sea 的公司。"""
    from applykit_profile import is_excluded_company as excluded
    ex = ["Shopee", "SPX Express", "Sea Limited"]

    assert not excluded("Seagate Technology", ex)      # 同一個詞的一部分
    assert not excluded("Deep Sea Logistics", ex)      # 不在開頭
    assert not excluded("Overseas Union", ex)
    assert not excluded("Singtel", ex)
    assert not excluded("", ex)
    assert not excluded("Singtel", [])


def test_all_three_entry_points_share_one_exclusion_implementation():
    """scan、external_apply_agent、playwright_direct_apply 不能各留一份比對。

    三份各自演化就是上面那個 bug 的來源：修一處另兩處還是舊的。
    """
    import applykit_profile
    import scan
    mods = [scan]
    for name in ("external_apply_agent", "playwright_direct_apply"):
        try:
            mods.append(__import__(name))
        except Exception:                    # playwright 不在時跳過，不是這條測試的重點
            continue
    ex = ["Sea Limited"]
    for m in mods:
        assert m._is_excluded_company("Sea", ex) is applykit_profile.is_excluded_company("Sea", ex)
        assert m._is_excluded_company("Sea", ex), f"{m.__name__} 沒有擋住 Sea"
