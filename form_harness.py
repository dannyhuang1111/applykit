import asyncio
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from enum import Enum
from pathlib import Path

# ─── applykit：個人資料一律從使用者的個人檔案讀，不寫在原始碼裡 ───
_BASE_DIR = Path(__file__).resolve().parent
if str(_BASE_DIR) not in sys.path:
    sys.path.insert(0, str(_BASE_DIR))

import applykit_profile  # noqa: E402
from applykit_profile import APPLYKIT_DIR, ASK_USER, ProfileError, facts as _facts_ak  # noqa: E402,F401

try:
    import answer_facts as af  # noqa: E402
except (ProfileError, ImportError):
    af = None

from langfuse_tracer import tracer  # noqa: E402


def _sync_profile_state() -> None:
    """同步 APPLYKIT_DIR / APPLYKIT_PROFILE 與 profile 檔案異動，避免測試或重設後讀到舊快取。"""
    try:
        from regions import sync_profile_state

        sync_profile_state()
    except Exception:
        env_dir = os.environ.get("APPLYKIT_DIR")
        env_profile = os.environ.get("APPLYKIT_PROFILE")
        if env_dir:
            applykit_profile.APPLYKIT_DIR = Path(env_dir)
            if not env_profile:
                applykit_profile.PROFILE_PATH = applykit_profile.APPLYKIT_DIR / "profile.yaml"
        if env_profile:
            applykit_profile.PROFILE_PATH = Path(env_profile)
        applykit_profile._cache = None


def _facts() -> dict[str, str]:
    """安全延遲讀取個人檔案事實表；尚未建立 profile.yaml 時回傳空 dict，不於 import 期炸出 ProfileError。"""
    _sync_profile_state()
    try:
        data = dict(_facts_ak() or {})
    except (ProfileError, OSError):
        data = {}
    except Exception:
        data = {}
    data["證件號碼"] = ASK_USER
    return data


def _fact(key: str, default: str = "") -> str:
    val = _facts().get(key)
    return str(val) if val not in (None, "") else default


def _get_af():
    global af
    _sync_profile_state()
    if "answer_facts" in sys.modules:
        af = sys.modules["answer_facts"]
        return af
    try:
        import answer_facts as _af

        af = _af
        return _af
    except Exception:
        return af


def _get_shared_core():
    try:
        import shared_apply_core as sc

        return sc
    except Exception:
        return None


_F = _facts()
_PHONE_NATIONAL = "".join(c for c in _fact("手機") if c.isdigit())[-8:]
_FULL_NAME = f'{_fact("First name")} {_fact("Last name")}'.strip()
# ──────────────────────────────────────────────────────────────


OLLAMA_API_URL = "http://localhost:11434/api/generate"
OLLAMA_MODEL = "qwen3:8b"

STD_APPLY_FIRST_NAME = _fact("First name")
STD_APPLY_LAST_NAME = _fact("Last name")
CANDIDATE_FULL_NAME = _FULL_NAME

_INITIAL_FIRST_NAME = STD_APPLY_FIRST_NAME
_INITIAL_LAST_NAME = STD_APPLY_LAST_NAME
_INITIAL_FULL_NAME = CANDIDATE_FULL_NAME

_PLACEHOLDER_OPTS = {
    "", "-", "--", "---", "select", "select...", "select an option",
    "please select", "choose", "choose...", "choose an option", "請選擇",
}

_NON_SUBMIT_BTN_RE = re.compile(
    r"\b(next|continue|review|back|previous|save|cancel|discard|delete|close|dismiss|edit)\b|"
    r"下一步|繼續|檢閱|檢視|返回|上一步|取消|刪除|關閉",
    re.I,
)
_SUBMIT_BTN_RE = re.compile(
    r"\b(submit(\s+application)?|send(\s+application)?|apply\s+now)\b|"
    r"立即應徵|送出申請|送出應徵|提交申請|送出|提交",
    re.I,
)


def _is_ask_user(val: object) -> bool:
    return val == ASK_USER or ASK_USER in str(val or "")


def _is_sensitive_id(text: str) -> bool:
    sc = _get_shared_core()
    if sc is not None and hasattr(sc, "is_sensitive_id_question"):
        return bool(sc.is_sensitive_id_question(text))
    ql = (text or "").lower()
    if not ql or any(ex in ql for ex in ("name as per", "as per nric", "as per fin", "as per passport", "student id", "employee id", "job id")):
        return False
    return bool(
        re.search(
            r"\bnric\b|\bfin\b|unique identification number|identification number|identity number|"
            r"national id|government id|passport\s*(?:number|no\.?|#|id)|護照號碼|證件號碼|居留證號碼|身分證字號",
            ql,
        )
    )


def _candidate_names() -> tuple[str, str, str]:
    """回傳目前有效的 (first_name, last_name, full_name)；優先使用動態個人檔案，亦支援測試 monkeypatch。"""
    if (
        STD_APPLY_FIRST_NAME != _INITIAL_FIRST_NAME
        or STD_APPLY_LAST_NAME != _INITIAL_LAST_NAME
        or CANDIDATE_FULL_NAME != _INITIAL_FULL_NAME
    ):
        fn = (STD_APPLY_FIRST_NAME or "").strip()
        ln = (STD_APPLY_LAST_NAME or "").strip()
        full = (CANDIDATE_FULL_NAME or f"{fn} {ln}").strip()
        return fn, ln, full

    live = _facts()
    fn = str(live.get("First name") or STD_APPLY_FIRST_NAME or "").strip()
    ln = str(live.get("Last name") or STD_APPLY_LAST_NAME or "").strip()
    full = f"{fn} {ln}".strip() or (CANDIDATE_FULL_NAME or "").strip()
    return fn, ln, full


def _current_region() -> dict:
    try:
        from regions import load_region

        return load_region()
    except Exception:
        return {"is_default": True, "effective_region": "_default"}


def _expected_school_candidates(facts: dict[str, str]) -> list[str]:
    cur = str(facts.get("目前學校") or "").strip()
    prev = str(facts.get("大學") or "").split("，")[0].split(",")[0].strip()
    return [s for s in (cur, prev) if s]


def _school_matches_profile(val: str, facts: dict[str, str], reg: dict) -> bool:
    vl = (val or "").lower().strip()
    if not vl:
        return False
    if vl == "other" or bool(re.search(r"\bother\b", vl)):
        return True
    candidates = _expected_school_candidates(facts)
    if not candidates:
        return True
    af_mod = _get_af()
    for sc in candidates:
        if af_mod is not None and hasattr(af_mod, "_match_school_option"):
            try:
                if af_mod._match_school_option([val], sc, reg):
                    return True
            except Exception:
                pass
        sl = sc.lower()
        if vl == sl or (len(sl) >= 4 and (sl in vl or (len(vl) >= 4 and vl in sl))):
            return True
    return False


async def apply_name_guard(page) -> bool:
    """
    極致姓名守衛 (NameGuard 2.0)：
    徹底杜絕履歷解析造成 Given Name / Family Name 顛倒、漏填 Full Name 及全大寫警告。
    規範：
    1. Given Name(s) / First Name 必須等於個人檔案的名，維持設定大小寫，不可填成姓
    2. Family Name / Last Name 必須等於個人檔案的姓，維持設定大小寫，不可填成名
    3. Full Name 必須等於「名 姓」
    4. 支援 Western Script / Local Script / Workday legalNameSection / Easy Apply 任意變體
    5. 使用 React Native Prototype Setter 與 Playwright Native Fill 雙重驅動，消除 Workday 警示。
    """
    fn, ln, full = _candidate_names()
    if not fn and not ln and not full:
        return False

    corrected = False
    try:
        # 1. DOM 深度精準掃描與校正 (使用 React 原生 setter 確保狀態同步)
        dom_report = await page.evaluate(
            '''([fn, ln, full]) => {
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

            function isVisible(el) {
                const style = window.getComputedStyle(el);
                if (!style || style.display === 'none' || style.visibility === 'hidden') return false;
                if (el.getClientRects().length === 0) return false;
                return true;
            }

            function normalizeMeta(raw) {
                return (raw || '')
                    .replace(/([a-z])([A-Z])/g, '$1 $2')
                    .toLowerCase()
                    .replace(/[_-]+/g, ' ')
                    .replace(/\\s+/g, ' ')
                    .trim();
            }

            function getLabelText(inp) {
                let labelText = '';
                if (inp.labels && inp.labels.length > 0) {
                    labelText = Array.from(inp.labels).map(l => l.innerText || l.textContent || '').join(' ');
                }
                if (!labelText && inp.id) {
                    try {
                        const l = document.querySelector(`label[for="${CSS.escape(inp.id)}"]`);
                        if (l) labelText = l.innerText || l.textContent || '';
                    } catch (_) {}
                }
                if (inp.getAttribute('aria-labelledby')) {
                    const ids = inp.getAttribute('aria-labelledby').split(/\\s+/).filter(Boolean);
                    const ariaTxt = ids.map(id => {
                        const el = document.getElementById(id);
                        return el ? (el.innerText || el.textContent || '') : '';
                    }).join(' ').trim();
                    if (ariaTxt) labelText = (labelText + ' ' + ariaTxt).trim();
                }
                if (!labelText) {
                    let p = inp.parentElement;
                    for (let i = 0; p && i < 4; i++, p = p.parentElement) {
                        const ctrls = p.querySelectorAll('input:not([type="hidden"]):not([type="radio"]):not([type="checkbox"]), select, textarea');
                        if (ctrls.length > 1) break;
                        const cLabels = p.querySelectorAll('label, legend, [data-automation-id*="label" i]');
                        if (cLabels.length > 0) {
                            labelText = Array.from(cLabels).map(l => l.innerText || l.textContent || '').join(' ').trim();
                            if (labelText) break;
                        }
                    }
                }
                return labelText.trim();
            }

            let changes = [];
            const inputs = Array.from(document.querySelectorAll('input[type="text"], input:not([type]), input[type="search"]'));

            inputs.forEach((inp) => {
                if (!isVisible(inp) || inp.disabled || inp.readOnly) return;

                const labelText = getLabelText(inp);
                const autoId = inp.getAttribute('data-automation-id') || '';
                const ariaLbl = inp.getAttribute('aria-label') || '';
                const nameAttr = inp.getAttribute('name') || '';
                const idAttr = inp.getAttribute('id') || '';
                const placeholder = inp.placeholder || '';

                const rawMeta = [labelText, autoId, ariaLbl, nameAttr, idAttr, placeholder].join(' ');
                const meta = rawMeta.toLowerCase();
                const norm = normalizeMeta(rawMeta);
                const labelNorm = normalizeMeta([labelText, ariaLbl, placeholder].join(' '));
                const curVal = (inp.value || '').trim();

                if (/\\b(referr(?:er|ed|al)?|referee|emergency|manager|supervisor|parent|guardian|spouse|witness|company|employer|school|university|organization|middle\\s*name)\\b/.test(norm)) {
                    return;
                }
                if (/\\bpreferred\\s*name\\b/.test(norm) && !/\\b(first|given)\\b/.test(norm)) {
                    return;
                }

                const isGiven = (
                    /\\b(given\\s*name|first\\s*name|firstname|fname)\\b/.test(norm) ||
                    (/\\bgiven\\b/.test(norm) && !/\\b(family|last|surname|full)\\b/.test(norm)) ||
                    (norm.includes('名') && !norm.includes('姓') && !norm.includes('全名') && !norm.includes('姓名'))
                );
                const isFamily = (
                    /\\b(family\\s*name|last\\s*name|lastname|surname|lname)\\b/.test(norm) ||
                    (/\\bfamily\\b/.test(norm) && !/\\b(given|first|full)\\b/.test(norm)) ||
                    (norm.includes('姓') && !norm.includes('全名') && !norm.includes('姓名'))
                );
                const isFull = !isGiven && !isFamily && (
                    /\\b(full\\s*name|fullname|legal\\s*name|candidate\\s*name|your\\s*name)\\b/.test(norm) ||
                    /^name\\*?$/.test(labelNorm) ||
                    norm.includes('全名') ||
                    norm.includes('姓名')
                );

                // 優先 1: Given Name（填 fn）
                if (isGiven && fn) {
                    if (curVal !== fn) {
                        setReactValue(inp, fn);
                        changes.push({field: 'Given Name', from: curVal, to: fn, id: idAttr || autoId});
                    }
                }
                // 優先 2: Family Name（填 ln）
                else if (isFamily && ln) {
                    if (curVal !== ln) {
                        setReactValue(inp, ln);
                        changes.push({field: 'Family Name', from: curVal, to: ln, id: idAttr || autoId});
                    }
                }
                // 優先 3: Full Name（填 full）
                else if (isFull && full) {
                    if (curVal !== full) {
                        setReactValue(inp, full);
                        changes.push({field: 'Full Name', from: curVal, to: full, id: idAttr || autoId});
                    }
                }
                // 應急防護：若當前值為大寫姓名或顛倒全名，且有線索可辨識欄位類型，強制矯正
                else if (curVal && full && (curVal === full.toUpperCase() || curVal === `${ln} ${fn}`.toUpperCase()) && (meta.includes('name') || norm.includes('姓名'))) {
                    setReactValue(inp, full);
                    changes.push({field: 'Full Name (Heuristic)', from: curVal, to: full, id: idAttr || autoId});
                }
                else if (curVal && ln && curVal === ln.toUpperCase()) {
                    if ((norm.includes('given') || norm.includes('first')) && fn) {
                        setReactValue(inp, fn);
                        changes.push({field: 'Given Name (Heuristic)', from: curVal, to: fn, id: idAttr || autoId});
                    } else if ((norm.includes('family') || norm.includes('last')) && ln) {
                        setReactValue(inp, ln);
                        changes.push({field: 'Family Name (Heuristic)', from: curVal, to: ln, id: idAttr || autoId});
                    }
                }
                else if (curVal && fn && (curVal === fn.toUpperCase() || curVal === fn.toUpperCase().replace(/[-\\s]/g, ''))) {
                    if ((norm.includes('family') || norm.includes('last')) && ln) {
                        setReactValue(inp, ln);
                        changes.push({field: 'Family Name (Heuristic)', from: curVal, to: ln, id: idAttr || autoId});
                    } else if ((norm.includes('given') || norm.includes('first')) && fn) {
                        setReactValue(inp, fn);
                        changes.push({field: 'Given Name (Heuristic)', from: curVal, to: fn, id: idAttr || autoId});
                    }
                }
            });

            return changes;
        }''',
            [fn, ln, full],
        )

        if dom_report:
            for item in dom_report:
                print(f"    🔧 [NameGuard DOM] {item['field']} 校正為: '{item['to']}' (原值: '{item['from']}')")
            corrected = True

        # 2. Playwright Native Fill 再次核驗，特別支援 Workday / Western Script
        field_configs = [
            (
                "Full Name",
                [
                    page.get_by_label(re.compile(r"^(?:full\s*name|legal\s*name|candidate\s*name|name)\s*[*:]?$", re.I)),
                    page.locator("input[data-automation-id*='fullName' i]"),
                    page.locator("div[data-automation-id*='fullName' i] input"),
                    page.locator("input[id*='fullName' i]"),
                    page.locator("input[name*='fullName' i]"),
                    page.locator("input[id*='full_name' i]"),
                    page.locator("input[name*='full_name' i]"),
                    page.locator("#name--legalName--fullName"),
                    page.locator("input[aria-label*='Full Name' i]"),
                ],
                full,
                re.compile(r"first|given|last|family|surname|middle|referr|emergency|company|school", re.I),
            ),
            (
                "Given Name",
                [
                    page.get_by_label(re.compile(r"given\s*name|first\s*name|western\s*script.*given|given.*western\s*script", re.I)),
                    page.locator("input[data-automation-id*='firstName' i]"),
                    page.locator("input[data-automation-id*='givenName' i]"),
                    page.locator("div[data-automation-id*='firstName' i] input"),
                    page.locator("div[data-automation-id*='GivenName' i] input"),
                    page.locator("input[id*='firstName' i]"),
                    page.locator("input[name*='firstName' i]"),
                    page.locator("input[id*='first_name' i]"),
                    page.locator("input[name*='first_name' i]"),
                    page.locator("#name--legalName--firstName"),
                    page.locator("#_____firstname"),
                    page.locator("input[aria-label*='Given Name' i]"),
                    page.locator("input[aria-label*='First Name' i]"),
                ],
                fn,
                re.compile(r"last|family|surname|full|middle|referr|emergency", re.I),
            ),
            (
                "Family Name",
                [
                    page.get_by_label(re.compile(r"family\s*name|last\s*name|surname|western\s*script.*family|family.*western\s*script", re.I)),
                    page.locator("input[data-automation-id*='lastName' i]"),
                    page.locator("input[data-automation-id*='familyName' i]"),
                    page.locator("div[data-automation-id*='lastName' i] input"),
                    page.locator("div[data-automation-id*='FamilyName' i] input"),
                    page.locator("input[id*='lastName' i]"),
                    page.locator("input[name*='lastName' i]"),
                    page.locator("input[id*='last_name' i]"),
                    page.locator("input[name*='last_name' i]"),
                    page.locator("#name--legalName--lastName"),
                    page.locator("#_____lastname"),
                    page.locator("input[aria-label*='Family Name' i]"),
                    page.locator("input[aria-label*='Last Name' i]"),
                ],
                ln,
                re.compile(r"first|given|full|middle|referr|emergency", re.I),
            ),
        ]

        for fname, loc_list, target_val, exclude_re in field_configs:
            if not target_val:
                continue
            for loc in loc_list:
                try:
                    count = await loc.count()
                    for i in range(count):
                        inp = loc.nth(i)
                        if not await inp.is_visible() or not await inp.is_enabled():
                            continue
                        ro = await inp.get_attribute("readonly")
                        if ro is not None and ro.lower() not in ("false", "0"):
                            continue
                        meta_str = await inp.evaluate(
                            """el => {
                                const lbl = (el.labels && el.labels.length)
                                    ? Array.from(el.labels).map(l => l.innerText || '').join(' ')
                                    : '';
                                return [
                                    lbl,
                                    el.getAttribute('data-automation-id') || '',
                                    el.getAttribute('aria-label') || '',
                                    el.getAttribute('name') || '',
                                    el.getAttribute('id') || ''
                                ].join(' ').replace(/([a-z])([A-Z])/g, '$1 $2').replace(/[_-]+/g, ' ');
                            }"""
                        )
                        if exclude_re.search(meta_str or ""):
                            continue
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
    表單型態安全執行挽具 (Form Harness)：
    1. 動作安全圍欄 (Action Type-Safety Guard)：杜絕向 Radio/Select 執行 fill()，並嚴守證件號 ASK_USER 邊界。
    2. 不變量前置/後置校驗 (Pre/Post Invariant Verification)。
    3. 送出前門禁審查與 Dry-Run 防護 (Submit Guard)：在點擊提交前進行事實審計，dry_run=True 絕不點擊送出。
    4. 自癒閉環 (Self-Healing Loop)：結構化定位錯誤並依型態安全自癒。
    """

    def __init__(self, page, job_info: dict, trace_session=None, audit_records: list = None, dry_run: bool = True):
        self.page = page
        self.job_info = job_info if job_info is not None else {}
        self.trace_session = trace_session
        self.audit_log = audit_records if audit_records is not None else []
        self.dry_run = bool(dry_run)
        af_mod = _get_af()
        if af_mod is not None:
            try:
                af_mod.set_job_context(self.job_info)
            except Exception:
                pass

    def _record_ask_user(self, field_desc: str, ftype: str = "文字", reason: str = "需使用者本人輸入（證件號碼）") -> None:
        desc = (field_desc or "證件號碼").strip()
        ask_fields = self.job_info.setdefault("_ask_user_fields", [])
        if desc not in ask_fields:
            ask_fields.append(desc)
        already = any(
            r.get("field") == desc and (r.get("value") == ASK_USER or r.get("status") == "ASK_USER")
            for r in self.audit_log
        )
        if not already:
            rec = {
                "field": desc,
                "type": ftype,
                "value": ASK_USER,
                "reason": reason,
                "status": "ASK_USER",
            }
            self.audit_log.append(rec)
            if self.trace_session:
                self.trace_session.log_event("ASK_USER_BLOCKED", rec)

        sc = _get_shared_core()
        if sc is not None and hasattr(sc, "record_pending_question"):
            try:
                from answerers.base import AnswerResult

                sc.record_pending_question(
                    desc,
                    self.job_info,
                    AnswerResult(answer=ASK_USER, provider="rules_only", needs_user=True, reason=reason),
                )
            except Exception:
                pass

    async def _element_label(self, locator) -> str:
        af_mod = _get_af()
        raw = ""
        if af_mod is not None:
            try:
                raw = await af_mod.element_label(locator)
            except Exception:
                raw = ""
        if raw:
            return raw
        try:
            fallback = await locator.evaluate(
                """e => {
                    const clean = s => (s || '').replace(/\\s+/g, ' ').trim().replace(/^[*\\s]+|[*\\s]+$/g, '');
                    let p = e.parentElement;
                    for (let i = 0; p && i < 5; i++, p = p.parentElement) {
                        const ctrls = p.querySelectorAll('input:not([type=hidden]), select, textarea');
                        if (ctrls.length > 1) break;
                        for (const l of p.querySelectorAll('label, legend, [data-automation-id*="label" i], [class*="label"], [class*="title"], [class*="question"]')) {
                            const t = clean(l.innerText || l.textContent);
                            if (t) return t;
                        }
                    }
                    return clean(e.getAttribute('data-automation-id') || e.getAttribute('name') || e.getAttribute('id'));
                }"""
            )
            return af_mod.clean_label(fallback) if af_mod is not None else (fallback or "").strip()
        except Exception:
            return ""

    async def _element_meta(self, locator) -> str:
        lbl = await self._element_label(locator)
        try:
            attrs = await locator.evaluate(
                """e => [
                    e.getAttribute('aria-label') || '',
                    e.getAttribute('placeholder') || '',
                    e.getAttribute('name') || '',
                    e.getAttribute('id') || '',
                    e.getAttribute('data-automation-id') || ''
                ].join(' ')"""
            )
        except Exception:
            attrs = ""
        return f"{lbl} {attrs}".strip()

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

    async def safe_fill_text(self, locator, text_val: str, field_desc: str = "", reason: str = "", full_text: str = "") -> bool:
        """型態安全的文字填入防護動作；遇到 ASK_USER 或證件號碼欄位絕不填寫。"""
        el_type = await self.inspect_element_type(locator)
        if el_type in (FieldType.RADIO, FieldType.CHECKBOX, FieldType.SELECT):
            print(f"  🛑 [Harness 動作攔截] 企圖對 {el_type.value} 元素執行 fill()！已自動轉發安全處理。")
            return False

        dom_label = await self._element_label(locator)
        dom_meta = await self._element_meta(locator)
        eff_desc = field_desc or dom_label or "文字欄位"
        if _is_ask_user(text_val) or _is_sensitive_id(field_desc) or _is_sensitive_id(dom_label) or _is_sensitive_id(dom_meta):
            print(f"  🛑 [ASK_USER 攔截] 欄位「{eff_desc}」涉及證件號碼或需本人填寫，保留空白！")
            self._record_ask_user(eff_desc, "文字", reason or "需使用者本人輸入（證件號碼）")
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
            await asyncio.sleep(0.1)
            await locator.fill(str(text_val), timeout=3000)
            await locator.evaluate("el => el.dispatchEvent(new Event('input', { bubbles: true }))")
            await locator.evaluate("el => el.dispatchEvent(new Event('change', { bubbles: true }))")
            rec = {
                "field": eff_desc,
                "type": "開放問答" if el_type == FieldType.TEXTAREA else "文字",
                "value": str(text_val),
                "reason": reason or "標準事實庫",
                "status": "PASS",
            }
            if full_text:
                rec["full_text"] = full_text
            self.audit_log.append(rec)
            if self.trace_session:
                self.trace_session.log_event("FILL_FIELD", rec)
            return True
        except Exception as e:
            print(f"  ⚠️ [Harness 寫入失敗] {eff_desc}: {e}")
            return False

    async def safe_check_radio(self, locator, option_desc: str = "", field_desc: str = "", reason: str = "") -> bool:
        """型態安全的單選按鈕勾選動作；遇 ASK_USER 絕不自動勾選。"""
        if _is_ask_user(option_desc) or _is_sensitive_id(field_desc):
            self._record_ask_user(field_desc or "單選題", "單選 (Radio)", reason or "需使用者本人確認")
            return False

        try:
            r_id = await locator.get_attribute("id") or ""
            try:
                await locator.check(force=True)
            except Exception:
                pass
            await asyncio.sleep(0.15)
            is_checked = await locator.is_checked()
            if not is_checked:
                # 備用 1：點擊父層容器 (LinkedIn 自訂 radio 樣式常在父層 div)
                parent_el = locator.locator("xpath=ancestor::div[1]").first
                if await parent_el.count() > 0:
                    await parent_el.click(force=True)
                    await asyncio.sleep(0.15)
                    is_checked = await locator.is_checked()
            if not is_checked and r_id:
                # 備用 2：點擊相鄰標籤（使用屬性選取避開特殊字元）
                esc_id = r_id.replace('"', '\\"')
                lbl = self.page.locator(f'label[for="{esc_id}"]').first
                if await lbl.count() > 0:
                    await lbl.click(force=True)
                    await asyncio.sleep(0.15)
                    is_checked = await locator.is_checked()
            if not is_checked:
                # 備用 3：JS 強制設定 checked 並派發事件
                try:
                    await locator.evaluate(
                        "e => { e.checked = true; e.dispatchEvent(new Event('input', {bubbles: true})); e.dispatchEvent(new Event('change', {bubbles: true})); }"
                    )
                    await asyncio.sleep(0.15)
                    is_checked = await locator.is_checked()
                except Exception:
                    pass
            print(f"    -> [精準單選] 「{field_desc[:35]}」選取: {option_desc} (狀態: {'成功' if is_checked else '未確認'})")
            rec = {
                "field": field_desc or "單選題",
                "type": "單選 (Radio)",
                "value": option_desc or "Checked",
                "reason": reason or "標準事實庫",
                "status": "PASS" if is_checked else "UNVERIFIED",
            }
            self.audit_log.append(rec)
            if self.trace_session:
                self.trace_session.log_event("CHECK_RADIO", rec)
            return is_checked
        except Exception as e:
            print(f"  ⚠️ [Harness 單選勾選異常] {field_desc}: {e}")
            return False

    async def safe_select_dropdown(self, locator, target_val: str, field_desc: str = "", reason: str = "") -> bool:
        """型態安全的下拉選單選擇動作；完全匹配優先於子字串匹配，並支援無 value 屬性的 <option>。"""
        if _is_ask_user(target_val) or _is_sensitive_id(field_desc):
            self._record_ask_user(field_desc or "下拉選單", "下拉 (Select)", reason or "需使用者本人選擇")
            return False
        if not str(target_val or "").strip():
            return False

        try:
            if not await locator.is_visible() or await locator.is_disabled():
                return False
            await locator.scroll_into_view_if_needed(timeout=3000)
            options = await locator.locator("option").all()
            entries = []
            for opt in options:
                if await opt.is_disabled():
                    continue
                t = (await opt.inner_text()).strip()
                v = await opt.get_attribute("value")
                if t:
                    entries.append((t, v))

            target_low = str(target_val).strip().lower()
            matched_entry = None
            # Pass 1: 完全匹配（避免 "No" 誤中先出現的 "Not sure"）
            for t, v in entries:
                if target_low == t.lower() or (v is not None and target_low == v.strip().lower()):
                    matched_entry = (t, v)
                    break
            # Pass 2: 前綴或子字串匹配（跳過佔位選項）
            if matched_entry is None:
                for t, v in entries:
                    tl = t.lower()
                    if tl in _PLACEHOLDER_OPTS:
                        continue
                    if target_low in tl or tl in target_low:
                        matched_entry = (t, v)
                        break

            if matched_entry is not None:
                matched_label, matched_val = matched_entry
                if matched_val is not None:
                    await locator.select_option(value=matched_val)
                else:
                    await locator.select_option(label=matched_label)
                await locator.evaluate("el => el.dispatchEvent(new Event('change', { bubbles: true }))")
                rec = {
                    "field": field_desc or "下拉選單",
                    "type": "下拉 (Select)",
                    "value": matched_label,
                    "reason": reason or "標準事實庫",
                    "status": "PASS",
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
                is_easy_apply = await dlg.evaluate(
                    """el => {
                    const text = el.innerText || '';
                    const hasModalClass = el.classList.contains('jobs-easy-apply-modal') ||
                                          el.querySelector('.jobs-easy-apply-modal') !== null ||
                                          el.getAttribute('data-test-modal-id') === 'easy-apply-modal' ||
                                          el.querySelector('.jobs-easy-apply-content') !== null;
                    const hasApplyText = text.includes('Apply') || text.includes('應徵') || text.includes('應聘');
                    const hasPaging = /\\d+\\/\\d+\\s*(pages?|頁)/i.test(text) || text.includes('page') || text.includes('頁');
                    return hasModalClass || (hasApplyText && hasPaging) || text.includes('Apply to ');
                }"""
                )
                if is_easy_apply:
                    continue

                if await dlg.is_visible():
                    d_txt = await dlg.inner_text()
                    print(f"  🛡️ [Harness 解除遮罩] 偵測到獨立彈窗: 「{d_txt[:30].strip()}...」")
                    confirm_btn = dlg.locator(
                        "button.artdeco-button--primary, button:has-text('刪除'), button:has-text('確定'), "
                        "button:has-text('Confirm'), button:has-text('Delete'), button:has-text('繼續')"
                    ).first
                    if await confirm_btn.count() > 0 and await confirm_btn.is_visible():
                        await confirm_btn.click()
                        print("  -> 自動點擊確認開放對話框！")
                    else:
                        await self.page.keyboard.press("Escape")
                        print("  -> 發送 Escape 鍵關閉遮蔽層！")
                    dismissed = True
                    await asyncio.sleep(0.5)
            except Exception:
                pass
        return dismissed

    async def auto_correct_pre_submit(self) -> bool:
        """
        送出前自我修正防護 (Pre-Submit Auto-Correction Guard)：
        依目前使用者的個人檔案與地區規則掃描 DOM，自動修正明顯違背事實庫之設定。
        """
        corrected = False
        print("  🛡️ [SubmitGuard 自我修正] 正在掃描並修正表單選項與個人資訊...")
        try:
            if await apply_name_guard(self.page):
                corrected = True

            facts = _facts()
            reg = _current_region()
            af_mod = _get_af()

            # 1. 修正單選按鈕 (Radio Buttons)
            radio_groups = await self.page.locator("fieldset, div[role='radiogroup'], div.fb-radio-buttons").all()
            for rg in radio_groups:
                try:
                    txt = (await rg.inner_text()).lower()

                    # 利益衝突 / 親屬員工 / 董事職位 / 兼職 / 犯罪紀錄 (必須為 No)
                    if any(k in txt for k in ["friend or family", "relative", "conflict of interest", "directorship", "side business", "criminal", "disciplinary"]):
                        no_rad = rg.locator("input[value='No' i], label:has-text('No'), span:text-is('No')").first
                        if await no_rad.count() > 0 and await no_rad.is_visible():
                            is_no_checked = await rg.locator("input[value='No' i]:checked").count() > 0
                            if not is_no_checked:
                                await no_rad.click()
                                corrected = True
                                for itm in self.audit_log:
                                    if any(k in str(itm.get("field", "")).lower() for k in ["friend", "family", "relative", "conflict", "directorship", "criminal"]):
                                        itm["value"] = "No"
                                        itm["status"] = "CORRECTED_TO_NO"

                    # 簽證擔保 (Sponsorship) - 區分 without sponsorship 與 require sponsorship，且依 profile 動態決定
                    if any(k in txt for k in ["sponsorship", "visa support", "require work pass", "require visa"]):
                        is_without = bool(re.search(r"\bwithout\b.{0,20}\b(sponsorship|visa)\b", txt))
                        expected = (
                            str(facts.get("可否無需協辦即工作") or "Yes")
                            if is_without
                            else str(facts.get("需要雇主協辦工作許可") or "No")
                        )
                        if expected in ("Yes", "No"):
                            target_rad = rg.locator(f"input[value='{expected}' i], label:text-is('{expected}'), span:text-is('{expected}')").first
                            if await target_rad.count() > 0 and await target_rad.is_visible():
                                is_checked = await rg.locator(f"input[value='{expected}' i]:checked").count() > 0
                                if not is_checked:
                                    await target_rad.click()
                                    corrected = True
                                    for itm in self.audit_log:
                                        if any(k in str(itm.get("field", "")).lower() for k in ["sponsorship", "visa support", "require work pass"]):
                                            itm["value"] = expected
                                            itm["status"] = f"CORRECTED_TO_{expected.upper()}"

                    # 公民 / PR 身分 - 僅在非 _default 地區依 profile / answer_facts 修正
                    if not reg.get("is_default", True) and any(k in txt for k in ["singapore citizen", "permanent resident"]) and "student pass" not in txt:
                        expected = None
                        if af_mod is not None:
                            ans = af_mod.rule_option(txt, ["Yes", "No"])
                            if ans in ("Yes", "No"):
                                expected = ans
                        if expected in ("Yes", "No"):
                            target_rad = rg.locator(f"input[value='{expected}' i], label:text-is('{expected}'), span:text-is('{expected}')").first
                            if await target_rad.count() > 0 and await target_rad.is_visible():
                                is_checked = await rg.locator(f"input[value='{expected}' i]:checked").count() > 0
                                if not is_checked:
                                    await target_rad.click()
                                    corrected = True
                                    for itm in self.audit_log:
                                        if any(k in str(itm.get("field", "")).lower() for k in ["citizen", "permanent resident"]):
                                            itm["value"] = expected
                                            itm["status"] = f"CORRECTED_TO_{expected.upper()}"
                except Exception:
                    pass

            # 2. 修正下拉選單 (Select / Dropdowns)
            selects = await self.page.locator("select").all()
            school_candidates = _expected_school_candidates(facts)
            for sel in selects:
                try:
                    if not await sel.is_visible() or await sel.is_disabled():
                        continue
                    lbl_text = await self._element_label(sel)
                    lbl_low = lbl_text.lower()
                    if any(k in lbl_low for k in ["school", "university", "教育", "學校"]) and school_candidates:
                        cur_text = await sel.evaluate(
                            "e => (e.selectedIndex >= 0 && e.options[e.selectedIndex]) ? (e.options[e.selectedIndex].text || '').trim() : ''"
                        )
                        if not _school_matches_profile(cur_text, facts, reg):
                            opts = await sel.locator("option").all()
                            opt_pairs = [((await o.inner_text()).strip(), await o.get_attribute("value")) for o in opts if (await o.inner_text()).strip()]
                            opt_texts = [t for t, _ in opt_pairs if t.lower() not in _PLACEHOLDER_OPTS]
                            chosen = None
                            if af_mod is not None:
                                res = af_mod.rule_option(lbl_text, opt_texts)
                                if res and res not in (ASK_USER, af_mod.NO_GUESS):
                                    chosen = res
                            if not chosen:
                                for t in opt_texts:
                                    if _school_matches_profile(t, facts, reg) and t.lower() != "other":
                                        chosen = t
                                        break
                            if not chosen:
                                for t in opt_texts:
                                    if re.search(r"\bother\b", t, re.I):
                                        chosen = t
                                        break
                            if chosen and await self.safe_select_dropdown(sel, chosen, lbl_text, reason="SubmitGuard 學校校正"):
                                corrected = True
                    elif any(k in lbl_low for k in ["sponsorship", "visa support", "require work pass", "require visa"]):
                        is_without = bool(re.search(r"\bwithout\b.{0,20}\b(sponsorship|visa)\b", lbl_low))
                        expected = (
                            str(facts.get("可否無需協辦即工作") or "Yes")
                            if is_without
                            else str(facts.get("需要雇主協辦工作許可") or "No")
                        )
                        cur_text = await sel.evaluate(
                            "e => (e.selectedIndex >= 0 && e.options[e.selectedIndex]) ? (e.options[e.selectedIndex].text || '').trim() : ''"
                        )
                        if expected in ("Yes", "No") and cur_text and cur_text.lower() not in _PLACEHOLDER_OPTS and cur_text.lower() != expected.lower():
                            if await self.safe_select_dropdown(sel, expected, lbl_text, reason="SubmitGuard 簽證擔保校正"):
                                corrected = True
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

        facts = _facts()
        reg = _current_region()
        af_mod = _get_af()
        fn, ln, _full = _candidate_names()

        # 0. ASK_USER / 證件號碼強制阻斷檢查（絕不可自動送出含 ASK_USER 或未填證件號的表單）
        for item in self.audit_log:
            if _is_ask_user(item.get("value")) or item.get("status") == "ASK_USER":
                violations.append(f"欄位「{item.get('field', '證件號碼')}」需要使用者本人輸入 (ASK_USER)")

        for f_name in self.job_info.get("_ask_user_fields") or []:
            msg = f"欄位「{f_name}」需要使用者本人輸入 (ASK_USER)"
            if msg not in violations:
                violations.append(msg)

        # 檢查表單填寫紀錄的各項事實不變量
        for item in self.audit_log:
            fld = str(item.get("field", "")).lower()
            val = str(item.get("value", "")).lower()
            if _is_ask_user(item.get("value")) or item.get("status") == "ASK_USER":
                continue

            # 不變量 1：學校欄位必須符合個人檔案學校（或 Other）
            if (
                any(k in fld for k in ("school", "university", "學校"))
                and not any(k in fld for k in ("合約", "contract", "bond", "保障", "簽訂", "agreement"))
                and _expected_school_candidates(facts)
            ):
                if not _school_matches_profile(str(item.get("value", "")), facts, reg):
                    violations.append(f"學校欄位異常: 選了與個人檔案不符的學校「{item.get('value')}」")

            # 不變量 2：Sponsorship 題答案必須符合個人檔案設定
            if any(k in fld for k in ("sponsorship", "visa support", "require work pass")):
                if re.search(r"\bwithout\b.{0,20}\b(sponsorship|visa)\b", fld):
                    exp_can = str(facts.get("可否無需協辦即工作") or "").lower()
                    if exp_can == "yes" and val in ("no", "false", "0"):
                        violations.append("無需擔保即可工作欄位回答錯誤為 No (應為 Yes)")
                    elif exp_can == "no" and val in ("yes", "true", "1"):
                        violations.append("無需擔保即可工作欄位回答錯誤為 Yes (應為 No)")
                else:
                    exp_sp = str(facts.get("需要雇主協辦工作許可") or "").lower()
                    if exp_sp == "no" and val in ("yes", "true", "1"):
                        violations.append("簽證擔保欄位回答錯誤為 Yes (應為 No)")
                    elif exp_sp == "yes" and val in ("no", "false", "0"):
                        violations.append("簽證擔保欄位回答錯誤為 No (應為 Yes)")

            # 不變量 3：公民/PR題答案（非 _default 地區依個人檔案比對）
            if not reg.get("is_default", True) and any(k in fld for k in ("singapore citizen", "permanent resident")) and "or student pass" not in fld and af_mod is not None:
                exp_sc = af_mod.rule_option(fld, ["Yes", "No"])
                if exp_sc == "No" and val in ("yes", "true", "1"):
                    violations.append("公民/PR身份欄位回答錯誤為 Yes (應為 No)")
                elif exp_sc == "Yes" and val in ("no", "false", "0"):
                    violations.append("公民/PR身份欄位回答錯誤為 No (應為 Yes)")

            # 不變量 4：信箱欄位格式校驗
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
            _fn_l = fn.lower()
            _ln_l = ln.lower()
            _fn_variants = {_fn_l, _fn_l.replace("-", " "), _fn_l.replace("-", "")}
            if any(k in fld for k in ("given name", "first name", "firstname", "名字")):
                if _ln_l and _ln_l in val and _fn_l not in val:
                    violations.append(f"Given Name 填入錯誤姓氏: {item.get('value')} (應為 {fn})")
            if any(k in fld for k in ("family name", "last name", "lastname", "surname", "姓氏")):
                if any(v and v in val for v in _fn_variants) and _ln_l not in val:
                    violations.append(f"Family Name 填入錯誤名字: {item.get('value')} (應為 {ln})")

            # 不變量 7：規則題的答案必須與 answer_facts 規則一致
            if af_mod is not None:
                rule = af_mod.rule_text(item.get("field", ""))
                if rule and str(item.get("type", "")).startswith(("單選", "下拉")):
                    exp = rule[0].split()[0].lower() if rule[0].split() else ""
                    if exp in ("yes", "no"):
                        got = (
                            "yes"
                            if re.match(r"^\W*(yes|true|是|i (agree|consent|confirm|acknowledge))", val)
                            else "no"
                            if re.match(r"^\W*(no|false|否)\b", val)
                            else ""
                        )
                        if got and got != exp:
                            violations.append(f"規則題答錯: 「{item.get('field', '')[:50]}」選了 {item.get('value')}，標準答案 {rule[0]}")

                # 電話國碼依個人檔案動態校驗
                if re.search(r"(country|phone|dial(l?ing)?|calling)\s*code|國碼", fld) and val:
                    exp_code = af_mod._extract_phone_code(facts) if hasattr(af_mod, "_extract_phone_code") else ""
                    digits = exp_code.lstrip("+").strip()
                    if digits and not re.search(rf"\+\s*{re.escape(digits)}\b", val):
                        violations.append(f"電話國碼與個人檔案不符（應含 +{digits}）: {item.get('value')}")

                # 學歷層級依個人檔案動態校驗
                if re.search(r"diploma|undergraduate|postgraduate", fld) and hasattr(af_mod, "_classify_degree_level"):
                    cur_lvl = af_mod._classify_degree_level(facts.get("學位", ""), reg)
                    if cur_lvl == "postgraduate" and re.search(r"^\W*(diploma|undergraduate)", val):
                        violations.append(f"學歷層級錯誤（應為 Postgraduate）: {item.get('value')}")
                    elif cur_lvl == "undergraduate" and re.search(r"^\W*(postgraduate|master|phd)", val):
                        violations.append(f"學歷層級錯誤（應為 Undergraduate）: {item.get('value')}")

            exp_ft = str(facts.get("全職或兼職") or "Full-time").lower()
            if re.search(r"part[\s-]?time|full[\s-]?time", fld):
                if "full" in exp_ft and re.search(r"part[\s-]?time|less than 5", val):
                    violations.append(f"全職/兼職選成兼職: {item.get('value')}")
                elif "part" in exp_ft and re.search(r"full[\s-]?time", val) and "part" not in val:
                    violations.append(f"全職/兼職選成全職: {item.get('value')}")

            if re.search(r"facebook|twitter|instagram|\bx \(fka", fld) and (len(val) > 40 or re.search(r"[\u3400-\u9fff]", val)):
                violations.append(f"社群欄位填了說明文字（應為 N/A）: {item.get('field')}")

        # 不變量 8：DOM 實時檢查（證件號未填、ASK_USER 殘留、姓名顛倒／全大寫、可視報錯）
        try:
            dom_audit = await self.page.evaluate(
                """([fn, ln, askToken]) => {
                function isVis(el) {
                    const st = window.getComputedStyle(el);
                    return st && st.display !== 'none' && st.visibility !== 'hidden' && el.getClientRects().length > 0;
                }
                function labelFor(el) {
                    let s = '';
                    if (el.labels && el.labels.length) {
                        s = Array.from(el.labels).map(l => l.innerText || '').join(' ');
                    }
                    if (!s && el.id) {
                        try {
                            const l = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
                            if (l) s = l.innerText || '';
                        } catch (_) {}
                    }
                    if (!s && el.getAttribute('aria-labelledby')) {
                        s = el.getAttribute('aria-labelledby').split(/\\s+/).map(id => document.getElementById(id)?.innerText || '').join(' ');
                    }
                    if (!s) {
                        let p = el.parentElement;
                        for (let i = 0; p && i < 4; i++, p = p.parentElement) {
                            if (p.querySelectorAll('input:not([type=hidden]), select, textarea').length > 1) break;
                            const lbl = p.querySelector('label, legend, [data-automation-id*="label" i]');
                            if (lbl && lbl.innerText) { s = lbl.innerText; break; }
                        }
                    }
                    return (s + ' ' + (el.getAttribute('aria-label') || '') + ' ' + (el.getAttribute('placeholder') || '') + ' ' + (el.getAttribute('name') || '') + ' ' + (el.getAttribute('id') || '') + ' ' + (el.getAttribute('data-automation-id') || '')).trim();
                }

                const out = { askTokens: [], emptyIds: [], nameIssues: [], items: [] };
                const controls = document.querySelectorAll('input:not([type="hidden"]):not([type="radio"]):not([type="checkbox"]):not([type="file"]), textarea');
                controls.forEach(el => {
                    if (!isVis(el)) return;
                    const val = (el.value || '').trim();
                    const meta = labelFor(el);
                    const req = el.hasAttribute('required') || el.getAttribute('aria-required') === 'true';
                    if (val.includes(askToken)) {
                        out.askTokens.push(meta.slice(0, 50));
                    }
                    out.items.push({ meta, val, req });
                });
                return out;
            }""",
                [fn, ln, ASK_USER],
            )
            for tok in dom_audit.get("askTokens") or []:
                violations.append(f"DOM 欄位殘留 ASK_USER 標記: {tok}")

            fn_l, ln_l = fn.lower(), ln.lower()
            for itm in dom_audit.get("items") or []:
                meta = str(itm.get("meta") or "")
                val = str(itm.get("val") or "").strip()
                req = bool(itm.get("req"))
                norm = re.sub(r"[_-]+", " ", re.sub(r"([a-z])([A-Z])", r"\1 \2", meta)).lower()

                if _is_sensitive_id(meta) and (not val or _is_ask_user(val)):
                    violations.append(f"偵測到證件號碼欄位「{meta[:40]}」未填（需使用者本人輸入 ASK_USER）")
                    continue

                if req and not val:
                    violations.append(f"必填欄位尚未填寫: {meta[:40] or '(unnamed)'}")

                if fn and ln and not re.search(r"\b(referr(?:er|ed|al)?|referee|emergency|manager|company|school)\b", norm):
                    if re.search(r"\b(given\s*name|first\s*name|firstname)\b", norm) and val:
                        if val.lower() == ln_l or (fn != fn.upper() and val == fn.upper()):
                            violations.append(f"DOM Given Name 值異常: '{val}' (應為 '{fn}')")
                    elif re.search(r"\b(family\s*name|last\s*name|lastname|surname)\b", norm) and val:
                        if val.lower() == fn_l or (ln != ln.upper() and val == ln.upper()):
                            violations.append(f"DOM Family Name 值異常: '{val}' (應為 '{ln}')")
        except Exception:
            pass

        # 不變量 9：頁面上是否仍有可視紅字報錯未排除
        err_locators = self.page.locator(
            ".artdeco-inline-feedback--error:visible, [aria-invalid='true']:visible, [data-automation-id='errorMessage']:visible"
        )
        err_count = await err_locators.count()
        if err_count > 0:
            for i in range(min(err_count, 3)):
                try:
                    el = err_locators.nth(i)
                    if await el.is_visible():
                        txt = (await el.inner_text()).strip()
                        if txt:
                            violations.append(f"頁面仍有未排除的紅字報錯: {txt[:40]}")
                except Exception:
                    pass

        # 不變量 10：頁面審查區塊（Review Page）與可視作答雙重文字審計（<select>/radio 僅採目前選中值）
        try:
            review_txt = await self.page.evaluate(
                """() => {
                const root = document.querySelector('dialog[open], .jobs-easy-apply-modal') || document.body;
                function extractAuditText(node) {
                    if (!node) return '';
                    if (node.nodeType === Node.TEXT_NODE) return node.nodeValue || '';
                    if (node.nodeType !== Node.ELEMENT_NODE) return '';
                    const st = window.getComputedStyle(node);
                    if (st && (st.display === 'none' || st.visibility === 'hidden')) return '';
                    const tag = node.tagName;
                    if (tag === 'SCRIPT' || tag === 'STYLE' || tag === 'NOSCRIPT') return '';
                    if (tag === 'SELECT') {
                        const opt = node.selectedIndex >= 0 ? node.options[node.selectedIndex] : null;
                        return opt ? (' ' + (opt.text || '').trim() + '\\n') : '';
                    }
                    if (tag === 'LABEL') {
                        const radios = node.querySelectorAll('input[type="radio"]');
                        if (radios.length === 1 && !radios[0].checked) return '';
                        const forId = node.getAttribute('for');
                        if (forId) {
                            const target = document.getElementById(forId);
                            if (target && target.type === 'radio' && !target.checked) return '';
                        }
                    }
                    let buf = '';
                    for (const child of node.childNodes) {
                        buf += extractAuditText(child);
                    }
                    const isBlock = /^(DIV|P|LI|TR|SECTION|ARTICLE|HEADER|FOOTER|H[1-6]|LEGEND|FIELDSET|BR|DT|DD)$/.test(tag) ||
                        (st && (st.display === 'block' || st.display === 'flex' || st.display === 'grid'));
                    return isBlock ? (buf.endsWith('\\n') ? buf : buf + '\\n') : buf;
                }
                return extractAuditText(root);
            }"""
            )
            if ASK_USER in review_txt:
                violations.append("頁面審查內容包含未解析的 ASK_USER 標記")

            for bad_school in ["Albertus Magnus", "Yeshiva", "Academy of Art", "Adelphi", "Albany"]:
                if bad_school.lower() in review_txt.lower() and not _school_matches_profile(bad_school, facts, reg):
                    violations.append(f"頁面文字檢測到未授權學校名稱: {bad_school}")

            if re.search(r"(friend or family|relative|directorship|side business|criminal)[^\n\r]{0,100}\n\s*(yes|true)", review_txt, re.I):
                violations.append("頁面審查內容檢測到利益衝突／親友／副業回答為 Yes")

            exp_sp = str(facts.get("需要雇主協辦工作許可") or "No").lower()
            if exp_sp == "no" and re.search(r"(?<!without\s)(sponsorship|visa support|require.*visa)[^\n\r]{0,100}\n\s*(yes|true)", review_txt, re.I):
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

    async def find_submit_button(self, scope=None):
        """定位目前畫面上可視且可用的最終送出按鈕（排除 Next / Review / Cancel 等非送出鈕）。"""
        root = scope if scope is not None else self.page
        selectors = [
            "button:has-text('Submit application')",
            "button:has-text('Submit Application')",
            "button:has-text('Send application')",
            "[data-automation-id='submitButton']",
            "[data-test='submit-application']",
            "button:has-text('立即應徵')",
            "button:has-text('送出申請')",
            "button:has-text('送出應徵')",
            "button:has-text('提交申請')",
            "button:has-text('Submit')",
            "input[type='submit']",
            "button[type='submit']",
            "[data-automation-id*='submit' i]",
            "button:has-text('送出')",
            "button:has-text('提交')",
        ]
        for sel in selectors:
            loc = root.locator(sel)
            cnt = await loc.count()
            for i in range(cnt):
                cand = loc.nth(i)
                try:
                    if not await cand.is_visible() or not await cand.is_enabled():
                        continue
                    txt = (await cand.inner_text() or await cand.get_attribute("value") or await cand.get_attribute("aria-label") or "").strip()
                    if _NON_SUBMIT_BTN_RE.search(txt) and not _SUBMIT_BTN_RE.search(txt):
                        continue
                    if _SUBMIT_BTN_RE.search(txt) or (await cand.get_attribute("type") == "submit" and not _NON_SUBMIT_BTN_RE.search(txt)):
                        return cand
                except Exception:
                    continue
        return None

    async def find_next_button(self, scope=None):
        """定位目前畫面上可視且可用的前進按鈕（Next / Continue / Review）。"""
        root = scope if scope is not None else self.page
        selectors = [
            "button:has-text('Next')",
            "button:has-text('Continue')",
            "button:has-text('Save and Continue')",
            "button:has-text('Save & Continue')",
            "button:has-text('Review')",
            "button:has-text('下一步')",
            "button:has-text('繼續')",
            "button:has-text('檢閱')",
            "button:has-text('檢視')",
            "button[data-automation-id*='next' i]",
            "button[data-automation-id='saveAndContinueButton']",
        ]
        for sel in selectors:
            loc = root.locator(sel)
            cnt = await loc.count()
            for i in range(cnt):
                cand = loc.nth(i)
                try:
                    if await cand.is_visible() and await cand.is_enabled():
                        return cand
                except Exception:
                    continue
        return None

    async def submit_guard(self, submit_locator=None, *, dry_run: bool | None = None, scope=None) -> dict:
        """
        送出守衛：先執行自我修正與不變量檢查，再識別送出按鈕。
        當 dry_run=True（預設）時絕不點擊送出按鈕，也不觸發導航或送出事件。
        """
        eff_dry_run = self.dry_run if dry_run is None else bool(dry_run)
        await self.auto_correct_pre_submit()
        is_safe, reason, violations = await self.verify_pre_submit_invariants()

        btn = submit_locator if submit_locator is not None else await self.find_submit_button(scope=scope)
        btn_txt = ""
        if btn is not None:
            try:
                btn_txt = (await btn.inner_text() or await btn.get_attribute("value") or "").strip()
            except Exception:
                btn_txt = ""

        if not is_safe:
            return {
                "ok": False,
                "submitted": False,
                "dry_run": eff_dry_run,
                "button_found": btn is not None,
                "button_text": btn_txt,
                "reason": reason,
                "violations": violations,
            }

        if btn is None:
            return {
                "ok": False,
                "submitted": False,
                "dry_run": eff_dry_run,
                "button_found": False,
                "button_text": "",
                "reason": "Submit button not found.",
                "violations": ["找不到可視的送出按鈕"],
            }

        if eff_dry_run:
            if self.trace_session:
                self.trace_session.log_event("DRY_RUN_SKIP_SUBMIT", {"button": btn_txt})
            return {
                "ok": True,
                "submitted": False,
                "dry_run": True,
                "button_found": True,
                "button_text": btn_txt,
                "reason": f"dry_run=True: identified submit button '{btn_txt}' without clicking.",
                "violations": [],
            }

        await btn.scroll_into_view_if_needed(timeout=3000)
        await btn.click()
        if self.trace_session:
            self.trace_session.log_event("APPLICATION_SUBMITTED", {"button": btn_txt})
        return {
            "ok": True,
            "submitted": True,
            "dry_run": False,
            "button_found": True,
            "button_text": btn_txt,
            "reason": f"Submitted via '{btn_txt}'.",
            "violations": [],
        }

    def _match_text_fact(self, meta: str) -> tuple[str, str]:
        """依欄位標籤／屬性從目前個人檔案事實表比對文字欄位答案；證件號永遠回 ASK_USER。"""
        if _is_sensitive_id(meta):
            return ASK_USER, "需使用者本人輸入（證件號碼）"

        f = _facts()
        m = (meta or "").lower()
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
        gpa_val = f.get("GPA", "")
        nationality_val = f.get("國籍", "")

        if any(k in m for k in ["email", "e-mail", "mail"]):
            return (email_val, "個人檔案(Email)") if email_val else ("", "")
        if any(k in m for k in ["phone", "mobile", "tel", "contact number", "手機", "電話"]):
            return (phone_val, "個人檔案(Phone)") if phone_val else ("", "")
        if "linkedin" in m:
            return (linkedin_val, "個人檔案(LinkedIn)") if linkedin_val else ("", "")
        if any(k in m for k in ["postal code", "zip code", "postcode", "postal", "zip", "郵遞區號"]):
            return (postal_val, "個人檔案(Postal Code)") if postal_val else ("", "")
        if any(k in m for k in ["address line 1", "street address", "street", "address 1", "residential address", "home address"]):
            return (address_val, "個人檔案(Address)") if address_val else ("", "")
        if any(k in m for k in ["city", "location", "town", "residence", "城市"]):
            return (city_val, "個人檔案(City)") if city_val else ("", "")
        if "country" in m and "code" not in m:
            return (country_val, "個人檔案(Country)") if country_val else ("", "")
        if any(k in m for k in ["university", "school", "college", "institution", "學校"]):
            return (school_val, "個人檔案(University)") if school_val else ("", "")
        if "degree" in m:
            return (degree_val, "個人檔案(Degree)") if degree_val else ("", "")
        if any(k in m for k in ["gpa", "cgpa"]):
            return (gpa_val, "個人檔案(GPA)") if gpa_val else ("", "")
        if any(k in m for k in ["nationality", "citizenship", "國籍"]):
            return (nationality_val, "個人檔案(Nationality)") if nationality_val else ("", "")
        if any(k in m for k in ["full name", "legal name"]) and full_name:
            return full_name, "個人檔案(Full Name)"
        return "", ""

    async def fill_current_step(self, *, scope=None, resolve_option_func=None, ask_open_func=None) -> dict:
        """
        填寫目前步驟的可視表單欄位：
        - 執行姓名守衛 (apply_name_guard)
        - 單選／下拉選單經 resolve_option 判斷（含工作許可／贊助題）
        - 開放式簡答／申論題 (textarea) 經由 answerers/ 回答
        - 遇 NRIC / FIN / Passport 等證件號碼欄位立刻標記 ASK_USER 並保留空白
        """
        sc = _get_shared_core()
        af_mod = _get_af()
        if resolve_option_func is None:
            resolve_option_func = sc.resolve_option if sc is not None else (lambda _q, _o: "")
        if ask_open_func is None:
            ask_open_func = sc.ask_claude_or_local_fallback if sc is not None else (lambda _q, _j=None: "")

        if scope is None:
            modal = self.page.locator("dialog[open], .jobs-easy-apply-modal, [data-test-modal-id='easy-apply-modal']").first
            scope = modal if (await modal.count() > 0 and await modal.is_visible()) else self.page.locator("body")

        await apply_name_guard(self.page)

        unanswered = []

        # 1. Radio groups
        for rg in await scope.locator("fieldset, div[role='radiogroup']").all():
            try:
                if not await rg.is_visible():
                    continue
                radios = await rg.locator("input[type='radio']").all()
                if not radios:
                    continue
                if any([await r.is_checked() for r in radios]):
                    continue
                q_text = ""
                leg = rg.locator("legend").first
                if await leg.count() > 0:
                    q_text = (await leg.inner_text()).strip()
                if not q_text and af_mod is not None:
                    q_text = await af_mod.radio_group_label(radios[0])
                if not q_text:
                    q_text = (await rg.inner_text()).splitlines()[0].strip()

                opts, opt_map = [], {}
                for rad in radios:
                    r_id = await rad.get_attribute("id") or ""
                    l_txt = ""
                    if r_id:
                        esc_id = r_id.replace('"', '\\"')
                        lbl = rg.locator(f'label[for="{esc_id}"]').first
                        if await lbl.count() > 0:
                            l_txt = (await lbl.inner_text()).strip()
                    if not l_txt:
                        lbl = rad.locator("xpath=ancestor::label[1] | following-sibling::label[1]").first
                        if await lbl.count() > 0:
                            l_txt = (await lbl.inner_text()).strip()
                    if not l_txt:
                        l_txt = (await rad.get_attribute("value") or "").strip()
                    if l_txt:
                        opts.append(l_txt)
                        opt_map[l_txt] = rad

                if q_text and opts:
                    if _is_sensitive_id(q_text):
                        self._record_ask_user(q_text, "單選 (Radio)")
                        continue
                    chosen = resolve_option_func(q_text, opts)
                    if _is_ask_user(chosen):
                        self._record_ask_user(q_text, "單選 (Radio)")
                    elif chosen and chosen in opt_map:
                        await self.safe_check_radio(opt_map[chosen], chosen, q_text)
                    else:
                        unanswered.append(q_text)
            except Exception:
                pass

        # 2. <select> dropdowns
        for sel in await scope.locator("select").all():
            try:
                if not await sel.is_visible() or await sel.is_disabled():
                    continue
                q_text = await self._element_label(sel)
                if not q_text:
                    continue
                if _is_sensitive_id(q_text):
                    self._record_ask_user(q_text, "下拉 (Select)")
                    continue
                cur_val = (await sel.input_value() or "").strip()
                cur_txt = await sel.evaluate(
                    "e => (e.selectedIndex >= 0 && e.options[e.selectedIndex]) ? (e.options[e.selectedIndex].text || '').trim() : ''"
                )
                if cur_val and cur_val.lower() not in _PLACEHOLDER_OPTS and cur_txt.lower() not in _PLACEHOLDER_OPTS:
                    continue

                opts = await sel.locator("option").all()
                opt_texts = [
                    (await o.inner_text()).strip()
                    for o in opts
                    if (await o.inner_text()).strip() and (await o.inner_text()).strip().lower() not in _PLACEHOLDER_OPTS
                ]
                if not opt_texts:
                    continue
                chosen = resolve_option_func(q_text, opt_texts)
                if _is_ask_user(chosen):
                    self._record_ask_user(q_text, "下拉 (Select)")
                elif chosen:
                    await self.safe_select_dropdown(sel, chosen, q_text)
                else:
                    unanswered.append(q_text)
            except Exception:
                pass

        # 3. Text inputs
        text_inputs = await scope.locator(
            "input:not([type='hidden']):not([type='radio']):not([type='checkbox']):not([type='file']):not([type='submit']):not([type='button'])"
        ).all()
        for inp in text_inputs:
            try:
                if not await inp.is_visible() or await inp.is_disabled():
                    continue
                ro = await inp.get_attribute("readonly")
                if ro is not None and ro.lower() not in ("false", "0"):
                    continue

                lbl = await self._element_label(inp)
                meta = await self._element_meta(inp)
                field_desc = lbl or meta[:50] or "文字欄位"

                # 證件號碼邊界永遠優先（即使欄位為空或唯讀除外）
                if _is_sensitive_id(lbl) or _is_sensitive_id(meta):
                    self._record_ask_user(field_desc, "文字")
                    continue

                norm_meta = re.sub(r"[_-]+", " ", re.sub(r"([a-z])([A-Z])", r"\1 \2", meta)).lower()
                if re.search(r"\b(given\s*name|first\s*name|firstname|family\s*name|last\s*name|lastname|surname|full\s*name|fullname|legal\s*name)\b", norm_meta):
                    continue

                cur_val = (await inp.input_value() or "").strip()
                if cur_val:
                    continue

                rule = af_mod.rule_text(lbl) if (af_mod is not None and lbl) else None
                if rule:
                    val, reason = rule
                else:
                    val, reason = self._match_text_fact(meta)

                if _is_ask_user(val):
                    self._record_ask_user(field_desc, "文字", reason or "需使用者本人輸入")
                    continue
                if val:
                    await self.safe_fill_text(inp, val, field_desc, reason=reason)
                else:
                    is_req = (
                        (await inp.get_attribute("required") is not None)
                        or (await inp.get_attribute("aria-required") == "true")
                        or ("*" in (lbl or ""))
                    )
                    if is_req and lbl:
                        ans = ask_open_func(lbl, self.job_info)
                        if _is_ask_user(ans):
                            self._record_ask_user(field_desc, "文字")
                        elif ans:
                            await self.safe_fill_text(inp, ans, field_desc, reason="開放問答擬答")
                        else:
                            unanswered.append(field_desc)
            except Exception:
                pass

        # 4. Open-ended <textarea> questions
        for ta in await scope.locator("textarea").all():
            try:
                if not await ta.is_visible() or await ta.is_disabled():
                    continue
                lbl = await self._element_label(ta)
                meta = await self._element_meta(ta)
                q_text = lbl or meta[:60] or "Open Question"

                if _is_sensitive_id(q_text) or _is_sensitive_id(meta):
                    self._record_ask_user(q_text, "開放問答")
                    continue

                cur_val = (await ta.input_value() or "").strip()
                if cur_val:
                    continue

                ans = ask_open_func(q_text, self.job_info)
                if _is_ask_user(ans):
                    self._record_ask_user(q_text, "開放問答")
                elif ans:
                    await self.safe_fill_text(ta, ans, q_text, reason="開放問答擬答", full_text=ans)
                else:
                    unanswered.append(q_text)
            except Exception:
                pass

        await apply_name_guard(self.page)
        return {
            "ask_user_fields": list(self.job_info.get("_ask_user_fields") or []),
            "unanswered": unanswered,
        }

    async def run_form(
        self,
        *,
        dry_run: bool | None = None,
        max_steps: int = 10,
        resolve_option_func=None,
        ask_open_func=None,
        scope=None,
    ) -> dict:
        """
        完整驅動單頁或多步驟表單至送出門禁（支援 dry_run=True 安全停在送出前）。
        遇到 ASK_USER 立即停止且絕不送出。
        """
        eff_dry_run = self.dry_run if dry_run is None else bool(dry_run)
        steps_completed = 0

        for _ in range(max_steps):
            steps_completed += 1
            step_res = await self.fill_current_step(
                scope=scope,
                resolve_option_func=resolve_option_func,
                ask_open_func=ask_open_func,
            )

            if step_res["ask_user_fields"]:
                return {
                    "ok": False,
                    "status": "ASK_USER",
                    "submitted": False,
                    "dry_run": eff_dry_run,
                    "steps": steps_completed,
                    "ask_user_fields": step_res["ask_user_fields"],
                    "unanswered": step_res["unanswered"],
                    "button_found": False,
                    "button_text": "",
                    "reason": f"ASK_USER boundary triggered: {step_res['ask_user_fields']}",
                    "violations": [f"需使用者本人輸入 (ASK_USER): {f}" for f in step_res["ask_user_fields"]],
                }

            next_btn = await self.find_next_button(scope=scope)
            if next_btn is not None:
                prev_fp = await self.page.locator("dialog[open], body").first.inner_text()
                await next_btn.click()
                await asyncio.sleep(0.1)
                new_fp = await self.page.locator("dialog[open], body").first.inner_text()
                if new_fp == prev_fp:
                    healed = await self.diagnose_and_heal(
                        resolve_option_func or (lambda q, o: (_get_shared_core().resolve_option(q, o) if _get_shared_core() else "")),
                        ask_open_func=ask_open_func,
                    )
                    if healed:
                        await next_btn.click()
                        await asyncio.sleep(0.1)
                        new_fp = await self.page.locator("dialog[open], body").first.inner_text()
                    if new_fp == prev_fp:
                        return {
                            "ok": False,
                            "status": "STUCK_ON_STEP",
                            "submitted": False,
                            "dry_run": eff_dry_run,
                            "steps": steps_completed,
                            "ask_user_fields": list(self.job_info.get("_ask_user_fields") or []),
                            "unanswered": step_res["unanswered"],
                            "button_found": False,
                            "button_text": "",
                            "reason": "Form step did not advance after clicking Next.",
                            "violations": ["點擊下一步後畫面未推進"],
                        }
                continue

            submit_btn = await self.find_submit_button(scope=scope)
            if submit_btn is not None:
                guard_res = await self.submit_guard(submit_btn, dry_run=eff_dry_run, scope=scope)
                guard_res["status"] = "DRY_RUN_READY" if (guard_res["ok"] and eff_dry_run) else ("SUBMITTED" if guard_res["submitted"] else "BLOCKED")
                guard_res["steps"] = steps_completed
                guard_res["ask_user_fields"] = []
                guard_res["unanswered"] = step_res["unanswered"]
                return guard_res

            break

        return {
            "ok": False,
            "status": "NO_SUBMIT_OR_MAX_STEPS",
            "submitted": False,
            "dry_run": eff_dry_run,
            "steps": steps_completed,
            "ask_user_fields": list(self.job_info.get("_ask_user_fields") or []),
            "unanswered": [],
            "button_found": False,
            "button_text": "",
            "reason": "Reached step limit or no navigation/submit button found.",
            "violations": ["找不到下一步或送出按鈕"],
        }

    async def diagnose_and_heal(self, resolve_option_func, ask_open_func=None) -> bool:
        """
        結構化自癒診斷器：
        1. 排除彈窗遮罩。
        2. 清理未填教育卡片。
        3. 型態安全修復紅字報錯（Radio 依題幹選，Text/Textarea 依事實填，嚴守 ASK_USER 絕不填入輸入框）。
        """
        span = None
        if self.trace_session:
            span = self.trace_session.start_span("HarnessSelfHeal")

        print("  🔧 [Harness 自癒] 啟動結構化型態自癒引擎...")
        healed_any = False
        sc = _get_shared_core()
        if ask_open_func is None and sc is not None:
            ask_open_func = sc.ask_claude_or_local_fallback

        # 1. 關閉彈窗
        if await self.dismiss_blocking_dialogs():
            healed_any = True

        # 2. 清除未填教育背景
        del_edu = self.page.locator("button:has-text('刪除教育背景'), button:has-text('Delete education')").first
        if await del_edu.count() > 0 and await del_edu.is_visible():
            try:
                await del_edu.click()
                print("    -> [自癒] 清除未填寫的空白教育卡片")
                await asyncio.sleep(0.5)
                await self.dismiss_blocking_dialogs()
                healed_any = True
            except Exception:
                pass

        # 3. 定位可視紅字報錯欄位，型態分流處置
        error_nodes = await self.page.locator(
            ".artdeco-inline-feedback--error:visible, [aria-invalid='true']:visible, [data-automation-id='errorMessage']:visible"
        ).all()
        for err in error_nodes:
            try:
                if not await err.is_visible():
                    continue
                container = err.locator(
                    "xpath=ancestor::div[contains(@componentkey, 'Focus') or contains(@class, 'easyApplyFieldFocus') or "
                    "contains(@class, 'fb-') or contains(@data-automation-id, 'formField') or contains(@class, 'jobs-easy-apply-modal')][1]"
                ).first
                if await container.count() == 0:
                    container = err.locator("xpath=ancestor::div[2]").first

                first_ctrl = container.locator("input:not([type='hidden']), select, textarea").first if await container.count() > 0 else None
                af_mod = _get_af()
                q_text = ""
                if first_ctrl is not None and await first_ctrl.count() > 0:
                    if (await first_ctrl.get_attribute("type") or "").lower() == "radio":
                        q_text = await af_mod.radio_group_label(first_ctrl) if af_mod is not None else ""
                    else:
                        q_text = await self._element_label(first_ctrl)
                if not q_text and await container.count() > 0 and af_mod is not None:
                    lines = [af_mod.clean_label(l) for l in (await container.inner_text()).splitlines()]
                    q_text = next((l for l in lines if l), "")
                if not q_text:
                    continue

                if _is_sensitive_id(q_text):
                    self._record_ask_user(q_text, "文字", "需使用者本人輸入（證件號碼）")
                    continue

                # 檢查容器內是否有 Radio
                radios = await container.locator("input[type='radio']").all() if await container.count() > 0 else []
                if radios:
                    opts, opt_map = [], {}
                    for rad in radios:
                        r_id = await rad.get_attribute("id") or ""
                        esc_id = r_id.replace('"', '\\"')
                        lbl = container.locator(f'label[for="{esc_id}"]') if r_id else rad.locator("xpath=following-sibling::label | preceding-sibling::label | xpath=ancestor::label")
                        l_txt = (await lbl.inner_text()).strip() if await lbl.count() > 0 else ""
                        if not l_txt:
                            l_txt = (await rad.get_attribute("value") or "")
                        if l_txt:
                            opts.append(l_txt)
                            opt_map[l_txt] = rad

                    if opts:
                        chosen = resolve_option_func(q_text, opts)
                        if _is_ask_user(chosen):
                            self._record_ask_user(q_text, "單選 (Radio)")
                            continue
                        if chosen and chosen in opt_map:
                            await self.safe_check_radio(opt_map[chosen], chosen, q_text)
                            print(f"    -> [自癒單選] 「{q_text[:30]}」補選: {chosen}")
                            healed_any = True
                            continue

                # 檢查容器內是否有 Checkbox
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
                    opt_texts = [
                        (await o.inner_text()).strip()
                        for o in options
                        if (await o.inner_text()).strip() and (await o.inner_text()).strip().lower() not in _PLACEHOLDER_OPTS
                    ]
                    chosen = resolve_option_func(q_text, opt_texts)
                    if _is_ask_user(chosen):
                        self._record_ask_user(q_text, "下拉 (Select)")
                        continue
                    if chosen:
                        await self.safe_select_dropdown(selects[0], chosen, q_text)
                        print(f"    -> [自癒下拉] 「{q_text[:30]}」選擇: {chosen}")
                        healed_any = True
                        continue

                # 檢查容器內是否有 Textarea
                textareas = await container.locator("textarea").all() if await container.count() > 0 else []
                if textareas and ask_open_func is not None:
                    ans = ask_open_func(q_text, self.job_info)
                    if _is_ask_user(ans):
                        self._record_ask_user(q_text, "開放問答")
                        continue
                    if ans and await self.safe_fill_text(textareas[0], ans, q_text, reason="自癒：開放問答擬答", full_text=ans):
                        healed_any = True
                        continue

                # 檢查容器內是否有一般文字 Input
                inputs = await container.locator("input:not([type='radio']):not([type='checkbox']):not([type='file'])").all() if await container.count() > 0 else []
                if inputs:
                    fix_val = self.ask_healing_llm_sync(q_text)
                    if _is_ask_user(fix_val):
                        self._record_ask_user(q_text, "文字", "需使用者本人輸入（證件號碼）")
                        continue
                    if not fix_val:
                        continue
                    if await self.safe_fill_text(inputs[0], fix_val, q_text, reason="自癒：規則／標準答案事實表"):
                        print(f"    -> [自癒文字] 「{q_text[:30]}」填入: {fix_val}")
                        healed_any = True
                        continue

            except Exception as e:
                print(f"    自癒處理單一節點出錯: {e}")

        if span:
            span.end(output={"healed": healed_any})

        return healed_any

    def ask_healing_llm_sync(self, question: str) -> str:
        """紅字欄位擬答：先檢查敏感證件號，再查規則與本地模型；沒有可靠答案時回空字串。"""
        if _is_sensitive_id(question):
            return ASK_USER
        af_mod = _get_af()
        if af_mod is None:
            return ""
        ans, _ = af_mod.ask_short_answer(question, self.job_info, fallback="")
        return ans
