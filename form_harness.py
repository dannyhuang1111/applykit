import os
import sys
import json
import time
import asyncio
import re
import urllib.request
import urllib.parse
from enum import Enum
from pathlib import Path
from langfuse_tracer import tracer
import answer_facts as af

# ─── applykit：個人資料一律從使用者的個人檔案讀，不寫在原始碼裡 ───
import shutil as _shutil_ak, sys as _sys_ak
from pathlib import Path as _Path_ak
_sys_ak.path.insert(0, str(_Path_ak(__file__).resolve().parent))
from applykit_profile import facts as _facts_ak, ASK_USER, APPLYKIT_DIR  # noqa: E402,F401
_F = _facts_ak()
_PHONE_NATIONAL = "".join(c for c in _F["手機"] if c.isdigit())[-8:]
_FULL_NAME = f'{_F["First name"]} {_F["Last name"]}'.strip()
# ──────────────────────────────────────────────────────────────


OLLAMA_API_URL = "http://localhost:11434/api/generate"
OLLAMA_MODEL = "qwen3:8b"

STD_APPLY_FIRST_NAME = _F["First name"]
STD_APPLY_LAST_NAME = _F["Last name"]
CANDIDATE_FULL_NAME = _FULL_NAME


async def apply_name_guard(page) -> bool:
    """
    極致姓名守衛 (NameGuard 2.0)：
    徹底杜絕履歷解析造成 Given Name / Family Name 顛倒、漏填 Full Name 及全大寫警告。
    規範：
    1. Given Name(s) / First Name 必須等於個人檔案的名，維持 Title Case，不可填成姓
    2. Family Name / Last Name 必須等於個人檔案的姓，維持 Title Case，不可填成名
    3. Full Name 必須等於「名 姓」
    4. 支援 Western Script / Local Script / Workday / Eightfold / SuccessFactors / Taleo 任意變體
    5. 使用 React Native Prototype Setter 與 Playwright Native Fill 雙重驅動，消除 Workday 警示。
    """
    corrected = False
    try:
        # 1. DOM 深度精準掃描與校正 (使用 React 原生 setter 確保狀態同步)
        dom_report = await page.evaluate('''([fn, ln, full]) => {
            function setReactValue(el, val) {
                const descriptor = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value');
                if (descriptor && descriptor.set) {
                    descriptor.set.call(el, val);
                } else {
                    el.value = val;
                }
                el.dispatchEvent(new Event('input', { bubbles: true }));
                el.dispatchEvent(new Event('change', { bubbles: true }));
                el.dispatchEvent(new Event('blur', { bubbles: true }));
            }

            let changes = [];
            const inputs = Array.from(document.querySelectorAll('input[type="text"], input:not([type]), input[type="search"]'));

            inputs.forEach((inp) => {
                if (!inp.offsetParent && inp.type !== 'hidden') return; // invisible

                let labelText = '';
                if (inp.labels && inp.labels.length > 0) {
                    labelText = Array.from(inp.labels).map(l => l.innerText || '').join(' ');
                }
                if (!labelText && inp.id) {
                    const l = document.querySelector(`label[for="${inp.id}"]`);
                    if (l) labelText = l.innerText || '';
                }
                if (inp.getAttribute('aria-labelledby')) {
                    const ids = inp.getAttribute('aria-labelledby').split(' ');
                    labelText += ' ' + ids.map(id => document.getElementById(id)?.innerText || '').join(' ');
                }

                // 緊鄰容器搜尋（避免選取包含全部姓名的 fieldset / legalNameSection 導致標籤污染）
                let containerText = '';
                const immediateContainer = inp.closest('[data-automation-id*="formField"], .form-group, .css-1ud5i8o, [data-uxi-element-id]') || inp.parentElement;
                if (!labelText && immediateContainer) {
                    const cLabels = immediateContainer.querySelectorAll('label, legend, [data-automation-id*="label"]');
                    if (cLabels.length > 0) {
                        containerText = Array.from(cLabels).map(l => l.innerText || '').join(' ');
                    }
                }

                const autoId = inp.getAttribute('data-automation-id') || '';
                const ariaLbl = inp.getAttribute('aria-label') || '';
                const nameAttr = inp.getAttribute('name') || '';
                const idAttr = inp.getAttribute('id') || '';
                const placeholder = inp.placeholder || '';

                const meta = (labelText + ' ' + containerText + ' ' + autoId + ' ' + ariaLbl + ' ' + nameAttr + ' ' + idAttr + ' ' + placeholder).toLowerCase();
                const curVal = (inp.value || '').trim();

                // 判斷欄位目標類型
                // 優先 1: Given Name（填 fn）
                if (meta.includes('given name') || meta.includes('first name') || meta.includes('firstname') || (meta.includes('given') && !meta.includes('family')) || (meta.includes('名') && !meta.includes('姓') && !meta.includes('全名'))) {
                    if (curVal !== fn) {
                        setReactValue(inp, fn);
                        changes.push({field: 'Given Name', from: curVal, to: fn, id: idAttr || autoId});
                    }
                }
                // 優先 2: Family Name（填 ln）
                else if (meta.includes('family name') || meta.includes('last name') || meta.includes('lastname') || meta.includes('surname') || (meta.includes('family') && !meta.includes('given')) || (meta.includes('姓') && !meta.includes('全名'))) {
                    if (curVal !== ln) {
                        setReactValue(inp, ln);
                        changes.push({field: 'Family Name', from: curVal, to: ln, id: idAttr || autoId});
                    }
                }
                // 優先 3: Full Name（填 full）
                else if (meta.includes('full name') || meta.includes('fullname') || meta.includes('全名') || meta.includes('legal name')) {
                    if (curVal !== full) {
                        setReactValue(inp, full);
                        changes.push({field: 'Full Name', from: curVal, to: full, id: idAttr || autoId});
                    }
                }
                // 應急防護：若當前值為大寫 HUANG 或 JEN-CHIEN 且無明確 label，進行反轉與 Title Case 矯正
                else if (curVal && curVal === ln.toUpperCase()) {
                    if (meta.includes('given') || meta.includes('first')) {
                        setReactValue(inp, fn);
                        changes.push({field: 'Given Name (Heuristic)', from: curVal, to: fn, id: idAttr});
                    } else if (meta.includes('family') || meta.includes('last')) {
                        setReactValue(inp, ln);
                        changes.push({field: 'Family Name (Heuristic)', from: curVal, to: ln, id: idAttr});
                    }
                }
                else if (curVal && (curVal === fn.toUpperCase() || curVal === fn.toUpperCase().replace(/[-\\s]/g, ''))) {
                    if (meta.includes('family') || meta.includes('last')) {
                        setReactValue(inp, ln);
                        changes.push({field: 'Family Name (Heuristic)', from: curVal, to: ln, id: idAttr});
                    } else if (meta.includes('given') || meta.includes('first')) {
                        setReactValue(inp, fn);
                        changes.push({field: 'Given Name (Heuristic)', from: curVal, to: fn, id: idAttr});
                    }
                }
            });

            return changes;
        }''', [STD_APPLY_FIRST_NAME, STD_APPLY_LAST_NAME, CANDIDATE_FULL_NAME])

        if dom_report:
            for item in dom_report:
                print(f"    🔧 [NameGuard DOM] {item['field']} 校正為: '{item['to']}' (原值: '{item['from']}')")
            corrected = True

        # 2. Playwright Native Fill 再次核驗，特別支援 Workday / Western Script
        field_configs = [
            ("Full Name", [
                page.get_by_label(re.compile(r"full\s*name|legal\s*name|candidate\s*name|^\s*name\s*[*:]?$", re.I)),
                page.locator("input[data-automation-id*='fullName' i]"),
                page.locator("div[data-automation-id*='fullName' i] input"),
                page.locator("input[id*='fullName' i]"),
                page.locator("input[name*='fullName' i]"),
                page.locator("#name--legalName--fullName"),
                page.locator("input[aria-label*='Full Name' i]")
            ], CANDIDATE_FULL_NAME),
            ("Given Name", [
                page.get_by_label(re.compile(r"given\s*name|first\s*name|western\s*script.*given|given.*western\s*script", re.I)),
                page.locator("input[data-automation-id*='firstName' i]"),
                page.locator("div[data-automation-id*='firstName' i] input"),
                page.locator("div[data-automation-id*='GivenName' i] input"),
                page.locator("input[id*='firstName' i]"),
                page.locator("input[name*='firstName' i]"),
                page.locator("#name--legalName--firstName"),
                page.locator("#_____firstname"),
                page.locator("input[aria-label*='Given Name' i]"),
                page.locator("input[aria-label*='First Name' i]")
            ], STD_APPLY_FIRST_NAME),
            ("Family Name", [
                page.get_by_label(re.compile(r"family\s*name|last\s*name|surname|western\s*script.*family|family.*western\s*script", re.I)),
                page.locator("input[data-automation-id*='lastName' i]"),
                page.locator("div[data-automation-id*='lastName' i] input"),
                page.locator("div[data-automation-id*='FamilyName' i] input"),
                page.locator("input[id*='lastName' i]"),
                page.locator("input[name*='lastName' i]"),
                page.locator("#name--legalName--lastName"),
                page.locator("#_____lastname"),
                page.locator("input[aria-label*='Family Name' i]"),
                page.locator("input[aria-label*='Last Name' i]")
            ], STD_APPLY_LAST_NAME)
        ]

        for fname, loc_list, target_val in field_configs:
            for loc in loc_list:
                try:
                    count = await loc.count()
                    for i in range(count):
                        inp = loc.nth(i)
                        if await inp.is_visible():
                            val = (await inp.input_value() or "").strip()
                            if val != target_val:
                                await inp.fill("")
                                await inp.fill(target_val)
                                await inp.dispatch_event("input")
                                await inp.dispatch_event("change")
                                await inp.dispatch_event("blur")
                                print(f"    🔧 [NameGuard Native] {fname} 修正為: '{target_val}' (原值: '{val}')")
                                corrected = True
                except Exception:
                    pass

    except Exception as e:
        print(f"  ℹ️ [NameGuard 略過]: {e}")
    return corrected
    return corrected


class FieldType(Enum):
    TEXT = "text"
    RADIO = "radio"
    SELECT = "select"
    CHECKBOX = "checkbox"
    FILE = "file"
    TEXTAREA = "textarea"
    BUTTON = "button"
    UNKNOWN = "unknown"


class FormHarness:
    """
    LinkedIn 表單型態安全執行挽具 (Form Harness)：
    1. 動作安全圍欄 (Action Type-Safety Guard)：杜絕向 Radio 執行 fill 等低級崩潰。
    2. 不變量前置/後置校驗 (Pre/Post Invariant Verification)。
    3. 送出前門禁審查 (Pre-Submit Guard)：在點擊提交前進行 100% 事實全域審計。
    4. 自癒閉環 (Self-Healing Loop)：結構化定位錯誤並依型態安全自癒。
    """
    def __init__(self, page, job_info: dict, trace_session=None, audit_records: list = None):
        self.page = page
        self.job_info = job_info
        self.trace_session = trace_session
        self.audit_log = audit_records if audit_records is not None else []
        af.set_job_context(job_info)

    async def inspect_element_type(self, locator) -> FieldType:
        """型態識別器：精準識別 DOM 元素真實型態"""
        try:
            tag = await locator.evaluate("el => el.tagName.toLowerCase()")
            if tag == "select":
                return FieldType.SELECT
            elif tag == "textarea":
                return FieldType.TEXTAREA
            elif tag == "button":
                return FieldType.BUTTON
            elif tag == "input":
                inp_type = (await locator.get_attribute("type") or "text").lower()
                if inp_type in ("radio",):
                    return FieldType.RADIO
                elif inp_type in ("checkbox",):
                    return FieldType.CHECKBOX
                elif inp_type in ("file",):
                    return FieldType.FILE
                elif inp_type in ("text", "email", "tel", "number", "search", "url"):
                    return FieldType.TEXT
            return FieldType.UNKNOWN
        except Exception:
            return FieldType.UNKNOWN

    async def safe_fill_text(self, locator, text_val: str, field_desc: str = "", reason: str = "") -> bool:
        """型態安全的文字填入防護動作"""
        el_type = await self.inspect_element_type(locator)
        if el_type in (FieldType.RADIO, FieldType.CHECKBOX):
            print(f"  🛑 [Harness 動作攔截] 企圖對 {el_type.value} 元素執行 fill()！已自動轉發安全處理。")
            return False

        try:
            if not await locator.is_visible():
                return False
            if await locator.is_disabled():
                return False
            is_readonly = await locator.get_attribute("readonly")
            if is_readonly is not None and is_readonly.lower() not in ("false", "0"):
                return False
            await locator.scroll_into_view_if_needed(timeout=3000)
            await locator.fill("", timeout=3000)
            await asyncio.sleep(0.2)
            await locator.fill(str(text_val), timeout=3000)
            await locator.evaluate("el => el.dispatchEvent(new Event('input', { bubbles: true }))")
            await locator.evaluate("el => el.dispatchEvent(new Event('change', { bubbles: true }))")
            rec = {
                "field": field_desc or "文字欄位",
                "type": "文字",
                "value": str(text_val),
                "reason": reason or "標準事實庫",
                "status": "PASS"
            }
            self.audit_log.append(rec)
            if self.trace_session:
                self.trace_session.log_event("FILL_FIELD", rec)
            return True
        except Exception as e:
            print(f"  ⚠️ [Harness 寫入失敗] {field_desc}: {e}")
            return False

    async def safe_check_radio(self, locator, option_desc: str = "", field_desc: str = "", reason: str = "") -> bool:
        """型態安全的單選按鈕勾選動作"""
        try:
            r_id = await locator.get_attribute("id") or ""
            try:
                await locator.check(force=True)
            except Exception:
                pass
            await asyncio.sleep(0.2)
            is_checked = await locator.is_checked()
            if not is_checked:
                # 備用 1：點擊父層容器 (LinkedIn 自訂 radio 樣式常在父層 div)
                parent_el = locator.locator("xpath=ancestor::div[1]").first
                if await parent_el.count() > 0:
                    await parent_el.click(force=True)
                    await asyncio.sleep(0.2)
                    is_checked = await locator.is_checked()
            if not is_checked and r_id:
                # 備用 2：點擊相鄰標籤
                lbl = self.page.locator(f"label[for='{r_id}']").first
                if await lbl.count() > 0:
                    await lbl.click(force=True)
                    await asyncio.sleep(0.2)
                    is_checked = await locator.is_checked()
            if not is_checked:
                # 備用 3：JS 強制設定 checked 並派發事件
                try:
                    await locator.evaluate("e => { e.checked = true; e.dispatchEvent(new Event('input', {bubbles: true})); e.dispatchEvent(new Event('change', {bubbles: true})); }")
                    await asyncio.sleep(0.2)
                    is_checked = await locator.is_checked()
                except Exception:
                    pass
            print(f"    -> [精準單選] 「{field_desc[:35]}」選取: {option_desc} (狀態: {'成功' if is_checked else '未確認'})")
            rec = {
                "field": field_desc or "單選題",
                "type": "單選 (Radio)",
                "value": option_desc or "Checked",
                "reason": reason or "標準事實庫",
                "status": "PASS" if is_checked else "UNVERIFIED"
            }
            self.audit_log.append(rec)
            if self.trace_session:
                self.trace_session.log_event("CHECK_RADIO", rec)
            return is_checked
        except Exception as e:
            print(f"  ⚠️ [Harness 單選勾選異常] {field_desc}: {e}")
            return False

    async def safe_select_dropdown(self, locator, target_val: str, field_desc: str = "", reason: str = "") -> bool:
        """型態安全的下拉選單選擇動作"""
        try:
            if not await locator.is_visible():
                return False
            await locator.scroll_into_view_if_needed(timeout=3000)
            options = await locator.locator("option").all()
            opt_texts, opt_values = [], []
            for opt in options:
                t = (await opt.inner_text()).strip()
                v = await opt.get_attribute("value")
                if t:
                    opt_texts.append(t)
                    opt_values.append(v)

            # 依目標值完全或前綴匹配
            matched_val = None
            for t, v in zip(opt_texts, opt_values):
                if target_val.lower() == t.lower() or target_val.lower() in t.lower():
                    matched_val = v
                    break

            if matched_val is not None:
                await locator.select_option(value=matched_val)
                rec = {
                    "field": field_desc or "下拉選單",
                    "type": "下拉 (Select)",
                    "value": target_val,
                    "reason": reason or "標準事實庫",
                    "status": "PASS"
                }
                self.audit_log.append(rec)
                if self.trace_session:
                    self.trace_session.log_event("SELECT_OPTION", rec)
                return True
            return False
        except Exception as e:
            print(f"  ⚠️ [Harness 下拉選擇失敗] {field_desc}: {e}")
            return False

    async def dismiss_blocking_dialogs(self) -> bool:
        """主動偵測並解除遮蔽指針的非 Easy Apply 阻擋對話框 (Dialog Shield，嚴格絕不誤傷主投遞彈窗)"""
        dismissed = False
        dialogs = await self.page.locator("dialog[open], div[data-testid='dialog'], div[role='alertdialog']").all()
        for dlg in dialogs:
            try:
                # 嚴格守衛：若該元素為 Easy Apply 主彈窗或包含頁數指示，絕對不當作遮罩關閉！
                is_easy_apply = await dlg.evaluate("""el => {
                    const text = el.innerText || '';
                    const hasModalClass = el.classList.contains('jobs-easy-apply-modal') ||
                                          el.querySelector('.jobs-easy-apply-modal') !== null ||
                                          el.getAttribute('data-test-modal-id') === 'easy-apply-modal' ||
                                          el.querySelector('.jobs-easy-apply-content') !== null;
                    const hasApplyText = text.includes('Apply') || text.includes('應徵') || text.includes('應聘');
                    const hasPaging = /\\d+\\/\\d+\\s*(pages?|頁)/i.test(text) || text.includes('page') || text.includes('頁');
                    return hasModalClass || (hasApplyText && hasPaging) || text.includes('Apply to ');
                }""")
                if is_easy_apply:
                    continue

                if await dlg.is_visible():
                    d_txt = await dlg.inner_text()
                    print(f"  🛡️ [Harness 解除遮罩] 偵測到獨立彈窗: 「{d_txt[:30].strip()}...」")
                    confirm_btn = dlg.locator("button.artdeco-button--primary, button:has-text('刪除'), button:has-text('確定'), button:has-text('Confirm'), button:has-text('Delete'), button:has-text('繼續')").first
                    if await confirm_btn.count() > 0 and await confirm_btn.is_visible():
                        await confirm_btn.click()
                        print("  -> 自動點擊確認開放對話框！")
                    else:
                        await self.page.keyboard.press("Escape")
                        print("  -> 發送 Escape 鍵關閉遮蔽層！")
                    dismissed = True
                    await asyncio.sleep(1)
            except Exception:
                pass
        return dismissed

    async def auto_correct_pre_submit(self) -> bool:
        """
        送出前自我修正防護 (Pre-Submit Auto-Correction Guard)：
        在最終點擊提交前主動掃描 DOM，若檢測到違背事實庫不變量之設定，主動修正！
        """
        corrected = False
        print("  🛡️ [SubmitGuard 自我修正] 正在掃描並修正表單選項與個人資訊...")
        try:
            # 0. 極致姓名守衛 (防止履歷自動解析導致 Given Name 與 Family Name 顛倒及全大寫警告)
            if await apply_name_guard(self.page):
                corrected = True

            # 1. 修正單選按鈕 (Radio Buttons)
            radio_groups = await self.page.locator("fieldset, div[role='radiogroup'], div.fb-radio-buttons").all()
            for rg in radio_groups:
                try:
                    txt = (await rg.inner_text()).lower()
                    
                    # 修正利益衝突 / 親屬員工 / 董事職位 / 兼職 / 犯罪紀錄 (必須為 No)
                    if any(k in txt for k in ["friend or family", "relative", "conflict of interest", "directorship", "side business", "criminal", "disciplinary"]):
                        no_rad = rg.locator("input[value='No'], label:has-text('No'), span:text-is('No')").first
                        if await no_rad.count() > 0 and await no_rad.is_visible():
                            is_no_checked = await rg.locator("input[value='No']:checked").count() > 0
                            if not is_no_checked:
                                await no_rad.click()
                                print("    🔧 [Harness 自動修正] 利益衝突/親友欄位強制修正點選為 No！")
                                corrected = True
                                for itm in self.audit_log:
                                    if any(k in str(itm.get("field", "")).lower() for k in ["friend", "family", "relative", "conflict", "directorship", "criminal"]):
                                        itm["value"] = "No"
                                        itm["status"] = "CORRECTED_TO_NO"

                    # 修正簽證擔保 (Sponsorship) (必須為 No)
                    if any(k in txt for k in ["sponsorship", "visa support", "require work pass", "require visa"]):
                        no_rad = rg.locator("input[value='No'], label:has-text('No'), span:text-is('No')").first
                        if await no_rad.count() > 0 and await no_rad.is_visible():
                            is_no_checked = await rg.locator("input[value='No']:checked").count() > 0
                            if not is_no_checked:
                                await no_rad.click()
                                print("    🔧 [Harness 自動修正] 簽證擔保欄位強制修正點選為 No！")
                                corrected = True
                                for itm in self.audit_log:
                                    if any(k in str(itm.get("field", "")).lower() for k in ["sponsorship", "visa support", "require work pass"]):
                                        itm["value"] = "No"
                                        itm["status"] = "CORRECTED_TO_NO"

                    # 修正公民/PR身份 (必須為 No)
                    if any(k in txt for k in ["singapore citizen", "permanent resident"]) and "student pass" not in txt:
                        no_rad = rg.locator("input[value='No'], label:has-text('No'), span:text-is('No')").first
                        if await no_rad.count() > 0 and await no_rad.is_visible():
                            is_no_checked = await rg.locator("input[value='No']:checked").count() > 0
                            if not is_no_checked:
                                await no_rad.click()
                                print("    🔧 [Harness 自動修正] 公民/PR欄位強制修正點選為 No！")
                                corrected = True
                                for itm in self.audit_log:
                                    if any(k in str(itm.get("field", "")).lower() for k in ["citizen", "permanent resident"]):
                                        itm["value"] = "No"
                                        itm["status"] = "CORRECTED_TO_NO"
                except Exception:
                    pass

            # 2. 修正下拉選單 (Select / Dropdowns)
            selects = await self.page.locator("select").all()
            for sel in selects:
                try:
                    lbl_text = (await af.element_label(sel)).lower()
                    if any(k in lbl_text for k in ["school", "university", "教育", "學校"]):
                        cur_val = (await sel.input_value() or "").lower()
                        has_nus = "national university of singapore" in cur_val or bool(re.search(r'\bnus\b|\(nus\)', cur_val))
                        has_ncku = "cheng kung" in cur_val or bool(re.search(r'\bncku\b|\(ncku\)', cur_val))
                        has_other = cur_val == "other" or bool(re.search(r'\bother\b', cur_val))
                        if not (has_nus or has_ncku or has_other):
                            opts = await sel.locator("option").all()
                            fixed_school = False
                            for opt in opts:
                                o_txt = (await opt.inner_text()).strip()
                                o_val = (await opt.get_attribute("value") or "").strip()
                                if "national university of singapore" in o_txt.lower() or re.search(r'\bnus\b|\(nus\)', o_txt.lower()):
                                    await sel.select_option(value=o_val or o_txt)
                                    print(f"    🔧 [Harness 自動修正] 學校欄位強制修正為: {o_txt}")
                                    corrected = True
                                    fixed_school = True
                                    for itm in self.audit_log:
                                        if any(k in str(itm.get("field", "")).lower() for k in ["school", "university", "學校"]):
                                            itm["value"] = o_txt
                                            itm["status"] = "CORRECTED_TO_NUS"
                                    break
                            if not fixed_school:
                                for opt in opts:
                                    o_txt = (await opt.inner_text()).strip()
                                    o_val = (await opt.get_attribute("value") or "").strip()
                                    if "other" in o_txt.lower():
                                        await sel.select_option(value=o_val or o_txt)
                                        print(f"    🔧 [Harness 自動修正] 學校欄位修正為 Other")
                                        corrected = True
                                        for itm in self.audit_log:
                                            if any(k in str(itm.get("field", "")).lower() for k in ["school", "university", "學校"]):
                                                itm["value"] = "Other"
                                                itm["status"] = "CORRECTED_TO_OTHER"
                                        break
                except Exception:
                    pass

        except Exception as e:
            print(f"  [Harness 自動修正異常]: {e}")
        return corrected

    async def verify_pre_submit_invariants(self) -> tuple[bool, str, list]:
        """
        門禁安全審查 (Pre-Submit Invariant Guard)：
        在點擊「提交應徵」前的嚴格事實校驗，任何一項不變量違規立即阻止提交！
        """
        violations = []
        span = None
        if self.trace_session:
            span = self.trace_session.start_span("PreSubmitInvariantAudit")

        # 不變量 1：學校欄位絕不可為非目標學校（使用詞邊界校驗，防止如 Albertus Magnus 的 magNUS 穿透）
        for item in self.audit_log:
            fld = str(item.get("field", "")).lower()
            val = str(item.get("value", "")).lower()
            # 學校名稱欄位校驗（排除「與學校有保障合約嗎」等合約題）
            if any(k in fld for k in ("school", "university", "學校")) and not any(k in fld for k in ("合約", "contract", "bond", "保障", "簽訂", "agreement")):
                has_nus = "national university of singapore" in val or bool(re.search(r'\bnus\b|\(nus\)', val))
                has_ncku = "cheng kung" in val or bool(re.search(r'\bncku\b|\(ncku\)', val))
                has_other = val == "other" or bool(re.search(r'\bother\b', val))
                if not (has_nus or has_ncku or has_other):
                    violations.append(f"學校欄位異常: 選了非目標學校「{val}」(必須為 NUS、NCKU 或 Other)")

            # 不變量 2：Sponsorship 題答案不可為 Yes
            if any(k in fld for k in ("sponsorship", "visa support", "require work pass")):
                if val in ("yes", "true", "1"):
                    violations.append(f"簽證擔保欄位回答錯誤為 Yes (應為 No)")

            # 不變量 3：公民/PR題答案不可為 Yes
            if any(k in fld for k in ("singapore citizen", "permanent resident")) and "or student pass" not in fld:
                if val in ("yes", "true", "1"):
                    violations.append(f"公民/PR身份欄位回答錯誤為 Yes (應為 No / Student Pass)")

            # 不變量 4：信箱欄位格式校驗 (Email invariant，排除推薦人/仲介/次要信箱填寫 N/A)
            if any(k in fld for k in ("email", "e-mail", "信箱")):
                is_ref = any(k in fld for k in ("refer", "recommend", "agency", "alternate", "secondary", "other"))
                if is_ref:
                    if val and val not in ("n/a", "none", "na") and "@" not in val:
                        violations.append(f"推薦人信箱格式異常: {val}")
                else:
                    if "@" not in val or val == "singapore":
                        violations.append(f"信箱欄位填入非合法電子郵件: {val}")

            # 不變量 5：利益衝突／親友在職／副業董事欄位不可為 Yes
            if any(k in fld for k in ("friend or family", "relative", "conflict of interest", "directorship", "criminal")):
                if val in ("yes", "true", "1"):
                    violations.append(f"利益衝突欄位回答錯誤為 Yes (應為 No): {fld}")

            # 不變量 6：姓名欄位絕不可顛倒（Given Name 填成姓，或 Family Name 填成名）
            _fn_l = STD_APPLY_FIRST_NAME.lower()
            _ln_l = STD_APPLY_LAST_NAME.lower()
            _fn_variants = {_fn_l, _fn_l.replace("-", " "), _fn_l.replace("-", "")}
            if any(k in fld for k in ("given name", "first name", "firstname", "名字")):
                if _ln_l and _ln_l in val.lower() and _fn_l not in val.lower():
                    violations.append(f"Given Name 填入錯誤姓氏: {val} (應為 {STD_APPLY_FIRST_NAME})")
            if any(k in fld for k in ("family name", "last name", "lastname", "surname", "姓氏")):
                if any(v and v in val.lower() for v in _fn_variants) and _ln_l not in val.lower():
                    violations.append(f"Family Name 填入錯誤名字: {val} (應為 {STD_APPLY_LAST_NAME})")

            # 不變量 6（2026-11-20）：規則題的答案必須與 answer_facts 規則一致
            #   可實習期間、親友在職、隱私聲明（是非題）、電話國碼、全職/兼職、學歷層級
            rule = af.rule_text(item.get("field", ""))
            if rule and str(item.get("type", "")).startswith(("單選", "下拉")):
                exp = rule[0].split()[0].lower() if rule[0].split() else ""
                if exp in ("yes", "no"):
                    got = "yes" if re.match(r"^\W*(yes|true|是|i (agree|consent|confirm|acknowledge))", val) else \
                          "no" if re.match(r"^\W*(no|false|否)\b", val) else ""
                    if got and got != exp:
                        violations.append(f"規則題答錯: 「{item.get('field', '')[:50]}」選了 {item.get('value')}，標準答案 {rule[0]}")
            if re.search(r"(country|phone|dial(l?ing)?|calling)\s*code|國碼", fld) and val and not re.search(r"\+\s*65\b|singapore", val):
                violations.append(f"電話國碼不是 Singapore +65: {item.get('value')}")
            if re.search(r"part[\s-]?time|full[\s-]?time", fld) and re.search(r"part[\s-]?time|less than 5", val):
                violations.append(f"全職/兼職選成兼職: {item.get('value')}")
            if re.search(r"diploma|undergraduate|postgraduate", fld) and re.search(r"^\W*(diploma|undergraduate)", val):
                violations.append(f"學歷層級錯誤（應為 Postgraduate）: {item.get('value')}")
            if re.search(r"facebook|twitter|instagram|\bx \(fka", fld) and (len(val) > 40 or re.search(r"[\u3400-\u9fff]", val)):
                violations.append(f"社群欄位填了說明文字（應為 N/A）: {item.get('field')}")

        # 不變量 5：頁面上是否仍有顯性紅字報錯未排除
        err_locators = self.page.locator(".artdeco-inline-feedback--error, [aria-invalid='true']")
        if await err_locators.count() > 0:
            for i in range(min(await err_locators.count(), 3)):
                txt = (await err_locators.nth(i).inner_text()).strip()
                if txt:
                    violations.append(f"頁面仍有未排除的紅字報錯: {txt[:40]}")

        # 不變量 6：頁面審查區塊（Review Page）雙重文字審計
        try:
            review_txt = await self.page.locator("dialog:visible, body").inner_text()
            # 檢查是否有任何未授權學校名稱
            for bad_school in ["Albertus Magnus", "Yeshiva", "Academy of Art", "Adelphi", "Albany"]:
                if bad_school.lower() in review_txt.lower():
                    violations.append(f"頁面文字檢測到未授權學校名稱: {bad_school}")
            
            # 檢查利益衝突在頁面上的呈現是否為 Yes
            if re.search(r'(friend or family|relative|directorship|side business|criminal)[^\n\r]{0,100}\n\s*(yes|true)', review_txt, re.I):
                violations.append("頁面審查內容檢測到利益衝突／親友／副業回答為 Yes")

            # 檢查簽證擔保在頁面上的呈現是否為 Yes
            if re.search(r'(sponsorship|visa support|require.*visa)[^\n\r]{0,100}\n\s*(yes|true)', review_txt, re.I):
                violations.append("頁面審查內容檢測到簽證擔保回答為 Yes (必須為 No)")
        except Exception:
            pass

        is_passed = len(violations) == 0
        reason = "All invariants passed." if is_passed else f"Found {len(violations)} safety violations."

        if span:
            span.end(output={"passed": is_passed, "violations": violations}, status="SUCCESS" if is_passed else "ERROR")

        if not is_passed:
            print(f"\n🛑 [SubmitGuard 門禁攔截] 該職缺拒絕送出！原因：{violations}")
            if self.trace_session:
                self.trace_session.log_event("SUBMIT_GUARD_BLOCKED", {"violations": violations})

        return is_passed, reason, violations

    async def diagnose_and_heal(self, resolve_option_func) -> bool:
        """
        結構化自癒診斷器：
        1. 排除彈窗遮罩。
        2. 清理未填教育卡片。
        3. 型態安全修復紅字報錯（Radio 依題幹選，Text 依事實填，Select 依選項選）。
        """
        span = None
        if self.trace_session:
            span = self.trace_session.start_span("HarnessSelfHeal")

        print("  🔧 [Harness 自癒] 啟動結構化型態自癒引擎...")
        healed_any = False

        # 1. 關閉彈窗
        if await self.dismiss_blocking_dialogs():
            healed_any = True

        # 2. 清除未填教育背景
        del_edu = self.page.locator("button:has-text('刪除教育背景'), button:has-text('Delete education')").first
        if await del_edu.count() > 0 and await del_edu.is_visible():
            try:
                await del_edu.click()
                print("    -> [自癒] 清除未填寫的空白教育卡片")
                await asyncio.sleep(1)
                await self.dismiss_blocking_dialogs()
                healed_any = True
            except Exception:
                pass

        # 3. 定位紅字報錯欄位，型態分流處置
        error_nodes = await self.page.locator(".artdeco-inline-feedback--error, [aria-invalid='true']").all()
        for err in error_nodes:
            try:
                # 尋找報錯所屬的容器或相鄰 input
                container = err.locator("xpath=ancestor::div[contains(@componentkey, 'Focus') or contains(@class, 'easyApplyFieldFocus') or contains(@class, 'fb-') or contains(@class, 'jobs-easy-apply-modal')][1]").first
                if await container.count() == 0:
                    container = err.locator("xpath=ancestor::div[3]").first
                # 2026-11-20：題目改從欄位本身取（aria／label[for]／legend），容器第一行只當最後備援
                first_ctrl = container.locator("input:not([type='hidden']), select, textarea").first if await container.count() > 0 else None
                q_text = ""
                if first_ctrl is not None and await first_ctrl.count() > 0:
                    if (await first_ctrl.get_attribute("type") or "").lower() == "radio":
                        q_text = await af.radio_group_label(first_ctrl)
                    else:
                        q_text = await af.element_label(first_ctrl)
                if not q_text and await container.count() > 0:
                    lines = [af.clean_label(l) for l in (await container.inner_text()).splitlines()]
                    q_text = next((l for l in lines if l), "")
                if not q_text:
                    continue

                # 檢查容器內是否有 Radio
                radios = await container.locator("input[type='radio']").all() if await container.count() > 0 else []
                if radios:
                    opts, opt_map = [], {}
                    for rad in radios:
                        r_id = await rad.get_attribute("id") or ""
                        lbl = container.locator(f"label[for='{r_id}']") if r_id else rad.locator("xpath=following-sibling::label | preceding-sibling::label | xpath=ancestor::label")
                        l_txt = (await lbl.inner_text()).strip() if await lbl.count() > 0 else ""
                        if not l_txt:
                            l_txt = (await rad.get_attribute("value") or "")
                        if l_txt:
                            opts.append(l_txt)
                            opt_map[l_txt] = rad

                    if opts:
                        chosen = resolve_option_func(q_text, opts)
                        if chosen and chosen in opt_map:
                            await self.safe_check_radio(opt_map[chosen], chosen, q_text)
                            print(f"    -> [自癒單選] 「{q_text[:30]}」補選: {chosen}")
                            healed_any = True
                            continue

                # 檢查容器內是否有 Checkbox (如技能多選必填報錯)
                checkboxes = await container.locator("input[type='checkbox']").all() if await container.count() > 0 else []
                if checkboxes:
                    for cb in checkboxes:
                        lbl = cb.locator("xpath=following-sibling::label | preceding-sibling::label | xpath=ancestor::label").first
                        l_txt = (await lbl.inner_text()).strip() if await lbl.count() > 0 else ""
                        if any(k in l_txt.lower() for k in ["python", "sql", "git", "agree", "consent", "acknowledge", "confirmed", "3-6 months", "3 to 6 months", "6 months", "5 days"]):
                            await cb.check(force=True)
                            print(f"    -> [自癒多選] 補勾選具備技能/條件: {l_txt}")
                            healed_any = True
                    if healed_any:
                        continue

                # 檢查容器內是否有 Select
                selects = await container.locator("select").all() if await container.count() > 0 else []
                if selects:
                    options = await selects[0].locator("option").all()
                    opt_texts = [(await o.inner_text()).strip() for o in options if (await o.inner_text()).strip()]
                    chosen = resolve_option_func(q_text, opt_texts)
                    if chosen:
                        await self.safe_select_dropdown(selects[0], chosen, q_text)
                        print(f"    -> [自癒下拉] 「{q_text[:30]}」選擇: {chosen}")
                        healed_any = True
                        continue

                # 檢查容器內是否有一般文字 Input
                inputs = await container.locator("input:not([type='radio']):not([type='checkbox']):not([type='file'])").all() if await container.count() > 0 else []
                if inputs:
                    fix_val = self.ask_healing_llm_sync(q_text)
                    if not fix_val:
                        continue
                    await self.safe_fill_text(inputs[0], fix_val, q_text, reason="自癒：規則／標準答案事實表")
                    print(f"    -> [自癒文字] 「{q_text[:30]}」填入: {fix_val}")
                    healed_any = True
                    continue

            except Exception as e:
                print(f"    自癒處理單一節點出錯: {e}")

        if span:
            span.end(output={"healed": healed_any})

        return healed_any

    def ask_healing_llm_sync(self, question: str) -> str:
        """紅字欄位擬答：先查規則，再問本地模型（prompt 帶標準答案事實表、用表單語言作答）。
        沒有可靠答案時回空字串，不再硬填 "2"。"""
        ans, _ = af.ask_short_answer(question, self.job_info, fallback="")
        return ans
