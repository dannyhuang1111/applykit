#!/opt/anaconda3/bin/python3
"""
投遞表單答案的單一事實來源（支援地區規則 regions/*.yaml 與安全延遲載入個人檔案）。

1. load_facts()／facts_block()：延遲從 applykit_profile.facts() 讀候選人事實，
   搭配 regions.load_region() 組成給模型看的精簡事實表。
2. rule_option()／rule_text()：可用規則判斷的題目依地區規則與個人檔案作答；
   證件號碼永遠回傳 ASK_USER；在 _default（或未知地區退回 _default）遇到地區專屬題目一律回傳 ASK_USER。
3. LABEL_JS／GROUP_LABEL_JS／element_label()：找欄位題目標籤，不抓鄰居的 label。
4. ask_short_answer()／clean_*()：短答 prompt 帶事實表、要求用表單語言作答，並濾掉模型說明文字。
"""

import datetime
import json
import os
import re
import sys
import urllib.request
from pathlib import Path

_ROOT = str(Path(__file__).resolve().parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import applykit_profile  # noqa: E402
from applykit_profile import APPLYKIT_DIR, ASK_USER  # noqa: E402,F401
from regions import load_region, sync_profile_state  # noqa: E402


STANDARD_ANSWERS_MD = None  # 事實來源為 applykit_profile.facts()
OLLAMA_API_URL = "http://localhost:11434/api/generate"
OLLAMA_MODEL = "qwen3:8b"

# 與人無關的通用預設；個人資訊一律在執行期延遲從 profile 讀取
_GENERIC_DEFAULTS = {
    "目前薪資 (Current salary)": "0",
    "期望津貼": "Negotiable",
    "到職通知期": "Not applicable (student)",
    "怎麼知道這個職缺": "LinkedIn",
    "有親友在這家公司嗎": "No",
    "性別": "Prefer not to say",
}
_DEFAULT_YEARS: dict[str, str] = {}

_md_cache = {"mtime": None, "kv": {}, "years": {}}

# 沒有正確選項時不要亂猜（例如學校清單裡沒有候選人就讀學校）；呼叫端收到這個值就回空字串
NO_GUESS = "__NO_GUESS__"

_job: dict = {}


def _current_applykit_dir() -> Path:
    sync_profile_state()
    env_dir = os.environ.get("APPLYKIT_DIR")
    return Path(env_dir) if env_dir else applykit_profile.APPLYKIT_DIR


def _get_facts() -> dict[str, str]:
    """安全延遲讀取個人檔案事實表；缺少 profile.yaml 時不拋出 ProfileError。

    每次讀取前會同步 APPLYKIT_PROFILE / APPLYKIT_DIR 與檔案異動，並強制保留證件號碼為 ASK_USER。
    """
    sync_profile_state()
    try:
        data = dict(applykit_profile.facts() or {})
    except applykit_profile.ProfileError:
        data = {}
    except Exception:
        data = {}
    data["證件號碼"] = ASK_USER
    return data


def _get_raw_profile() -> dict:
    sync_profile_state()
    try:
        return dict(applykit_profile.get_profile() or {})
    except Exception:
        return {}


def set_job_context(job_info: dict):
    """記住目前職缺的標題、描述與期間，讓「6 個月」這類題目能依職缺本身的期間判斷。
    外部佇列的 job_info 沒有 duration 時，從 APPLYKIT_DIR / state.json 用 jobId 補。"""
    global _job
    _job = dict(job_info or {})
    if not _job.get("duration") and _job.get("jobId"):
        try:
            state_path = _current_applykit_dir() / "state.json"
            st = json.loads(state_path.read_text(encoding="utf-8"))
            rec = st.get("jobs", {}).get(str(_job["jobId"]), {})
            for k in ("duration", "start"):
                if rec.get(k) and not _job.get(k):
                    _job[k] = rec[k]
        except Exception:
            pass


# ---------------------------------------------------------------------------
# 1. 事實表
# ---------------------------------------------------------------------------

def _strip_value(v: str) -> str:
    v = v.replace("**", "").strip()
    v = re.split(r"（", v, maxsplit=1)[0].strip()
    return v.rstrip("。；;，, ")


def _load_md_overrides() -> tuple[dict, dict]:
    if STANDARD_ANSWERS_MD is None:
        return {}, {}
    try:
        mtime = STANDARD_ANSWERS_MD.stat().st_mtime
    except OSError:
        mtime = None
    if mtime is None:
        return {}, {}
    if _md_cache["mtime"] == mtime:
        return dict(_md_cache["kv"]), dict(_md_cache["years"])

    kv, years = {}, {}
    section = ""
    for line in STANDARD_ANSWERS_MD.read_text(encoding="utf-8").splitlines():
        if line.startswith("## "):
            section = line[3:].strip()
            continue
        if section.startswith("遇到時回答過的題目"):
            break
        m = re.match(r"^- \**([^：]{1,40}?)\**：(.+)$", line)
        if not m:
            continue
        key, val = m.group(1).strip(), _strip_value(m.group(2))
        if not val or "遇到再問" in val:
            continue
        if section.startswith("年資"):
            if re.fullmatch(r"\d+(\.\d+)?", val):
                years[key] = val
        else:
            kv[key] = val
    _md_cache.update(mtime=mtime, kv=kv, years=years)
    return dict(kv), dict(years)


def load_facts() -> dict:
    """組裝候選人事實表與年資表，一律以個人檔案為準並維持證件號碼為 ASK_USER。"""
    profile_facts = _get_facts()
    kv = dict(_GENERIC_DEFAULTS)
    for k, v in profile_facts.items():
        if v and v != ASK_USER:
            kv[k] = v
    kv["證件號碼"] = ASK_USER

    years = dict(_DEFAULT_YEARS)
    raw_profile = _get_raw_profile()
    raw_skills = raw_profile.get("experience_years") or raw_profile.get("skills") or {}
    if isinstance(raw_skills, dict):
        for sk, yr in raw_skills.items():
            yr_s = str(yr).strip()
            if re.fullmatch(r"\d+(\.\d+)?", yr_s):
                years[str(sk).strip()] = yr_s

    md_kv, md_years = _load_md_overrides()
    kv.update(md_kv)
    kv["證件號碼"] = ASK_USER
    years.update(md_years)
    return {"kv": kv, "years": years}


def availability_window() -> tuple[datetime.date, datetime.date] | None:
    """解析可實習期間 (start_date, end_date)；未設定日期時安全回傳 None。"""
    kv = load_facts()["kv"]
    raw = kv.get("可實習期間", "")
    ds = re.findall(r"\d{4}-\d{2}-\d{2}", raw)
    if len(ds) < 2:
        s_raw = kv.get("最早可開始", "")
        e_raw = kv.get("最晚需結束", "")
        ds = re.findall(r"\d{4}-\d{2}-\d{2}", f"{s_raw} {e_raw}")
    if len(ds) >= 2:
        try:
            return datetime.date.fromisoformat(ds[0]), datetime.date.fromisoformat(ds[1])
        except ValueError:
            return None
    return None


def available_months() -> float | None:
    """可實習月數；未設定可實習日期時回傳 None。"""
    win = availability_window()
    if not win:
        return None
    s, e = win
    return round((e - s).days / 30.44, 1)


def _extract_phone_code(facts: dict[str, str]) -> str:
    raw = str(facts.get("電話國碼") or "").strip()
    if raw:
        m = re.match(r"^\+\s*(\d{1,4})(?:\D|$)", raw)
        if m:
            return f"+{m.group(1)}"
    phone = str(facts.get("手機") or "").strip()
    m = re.match(r"^\+\s*(\d{1,4})(?:[\s()-]|$)", phone)
    if m:
        return f"+{m.group(1)}"
    return ""


def _resolve_phone_code(facts: dict[str, str], reg: dict) -> tuple[str, bool]:
    """回傳 (國碼字串, 是否使用了地區預設)。profile 未填且地區無預設時回 ('', False)。"""
    code = _extract_phone_code(facts)
    if code:
        return code, False
    default_code = str(reg.get("default_phone_code") or "").strip()
    if default_code:
        return default_code, True
    return "", False


def _candidate_display_name(facts: dict[str, str] | None = None) -> str:
    f = facts if facts is not None else _get_facts()
    first = str(f.get("First name") or "").strip()
    last = str(f.get("Last name") or "").strip()
    full = f"{first} {last}".strip()
    return full or "候選人"


def facts_block(region: str | None = None) -> str:
    """給模型看的精簡事實表；安全處理缺少 profile 或選填欄位的情況，不含個資硬編碼。"""
    f = load_facts()
    kv, years = f["kv"], f["years"]
    reg = load_region(region)
    lines: list[str] = []

    first = kv.get("First name", "")
    last = kv.get("Last name", "")
    email = kv.get("Email", "")
    phone = kv.get("手機", "")
    phone_code, used_region_code = _resolve_phone_code(kv, reg)

    contact_parts = []
    if first or last:
        contact_parts.append(f"Name: First {first}, Last {last}".strip())
    if email:
        contact_parts.append(f"Email: {email}")
    if phone:
        if phone_code:
            local_phone = re.sub(rf"^{re.escape(phone_code)}\s*", "", phone).replace(" ", "")
            contact_parts.append(f"Phone: {phone} (country code {phone_code}; local number {local_phone})")
        else:
            contact_parts.append(f"Phone: {phone}")
    elif phone_code and used_region_code:
        contact_parts.append(f"Default phone country code ({reg.get('effective_region')}): {phone_code}")
    if contact_parts:
        lines.append("- " + ". ".join(contact_parts) + ".")

    loc_parts = []
    if kv.get("目前所在城市"):
        loc_parts.append(f"City: {kv['目前所在城市']}")
    if kv.get("國家"):
        loc_parts.append(f"Country: {kv['國家']}")
    if kv.get("國籍"):
        loc_parts.append(f"Nationality: {kv['國籍']}")
    if not reg.get("is_default", True):
        loc_parts.append(f"Target region: {reg.get('name') or reg.get('effective_region')}")
    if kv.get("工作許可身分"):
        loc_parts.append(f"Work authorization status: {kv['工作許可身分']}")
    if kv.get("需要雇主協辦工作許可"):
        loc_parts.append(f"Requires visa sponsorship: {kv['需要雇主協辦工作許可']}")
    if kv.get("可否無需協辦即工作"):
        loc_parts.append(f"Can work without sponsorship: {kv['可否無需協辦即工作']}")
    if kv.get("學分實習") == "Yes":
        loc_parts.append("Credit-bearing internship: Yes")
    if loc_parts:
        lines.append("- " + ". ".join(loc_parts) + ".")

    edu_parts = []
    if kv.get("目前學校"):
        edu_parts.append(f"School: {kv['目前學校']}")
    if kv.get("學位"):
        edu_parts.append(f"Degree: {kv['學位']}")
    if kv.get("入學"):
        edu_parts.append(f"enrolled {kv['入學']}")
    if kv.get("預計畢業"):
        edu_parts.append(f"expected graduation {kv['預計畢業']}")
    if edu_parts:
        lines.append("- " + ", ".join(edu_parts) + ".")

    prev_parts = []
    if kv.get("大學"):
        prev_parts.append(f"Previous education: {kv['大學']}")
    if kv.get("GPA"):
        prev_parts.append(f"GPA: {kv['GPA']}")
    if prev_parts:
        lines.append("- " + ", ".join(prev_parts) + ".")

    if kv.get("技能"):
        lines.append(f"- Skills: {kv['技能']}.")
    if kv.get("經歷摘要"):
        lines.append(f"- Background: {kv['經歷摘要']}")
    if kv.get("專案"):
        lines.append(f"- Projects: {kv['專案']}")

    win = availability_window()
    if win:
        s, e = win
        months = available_months()
        ft_pt = (kv.get("全職或兼職") or "Full-time").lower()
        days = kv.get("每週天數") or "5"
        lines.append(
            f"- Internship availability: {ft_pt}, {days} days/week, "
            f"{s:%d/%m/%Y} to {e:%d/%m/%Y} (about {months} months)."
        )
    elif kv.get("全職或兼職") and (first or last or kv.get("目前學校")):
        days = kv.get("每週天數") or "5"
        lines.append(f"- Work type preference: {kv['全職或兼職']}, {days} days/week.")

    comp_parts = []
    if kv.get("期望月薪"):
        comp_parts.append(f"Expected monthly compensation: {kv['期望月薪']}")
    if kv.get("期望月薪數字"):
        cur = kv.get("幣別") or (reg.get("salary") or {}).get("currency") or ""
        unit = f"{cur}/month" if cur else "per month"
        comp_parts.append(f"numbers only: {kv['期望月薪數字']} ({unit})")
    if kv.get("目前薪資 (Current salary)"):
        comp_parts.append(f"Current salary: {kv['目前薪資 (Current salary)']}")
    notice_days = kv.get("通知期（天）")
    if notice_days and notice_days != "0":
        comp_parts.append(f"Notice period: {notice_days} days")
    elif kv.get("到職通知期"):
        comp_parts.append(f"Notice period: {kv['到職通知期']}")
    if comp_parts:
        lines.append("- " + ". ".join(comp_parts) + ".")

    if years:
        en = {
            "資料分析": "data analysis",
            "機器學習": "machine learning",
            "產品管理": "product management",
            "專案管理": "project management",
            "LLM／LangChain／AI Agent": "LLM/LangChain/AI agents",
        }
        yrs = ", ".join(f"{en.get(k, k)} {v}" for k, v in years.items())
        lines.append(f"- Years of experience: {yrs}.")

    lines.append(
        f"- Heard about the job: {kv.get('怎麼知道這個職缺', 'LinkedIn')}. "
        f"Friends/family working there: {kv.get('有親友在這家公司嗎', 'No')}."
    )
    linkedin = kv.get("LinkedIn 個人檔案網址")
    social_prefix = f"LinkedIn: {linkedin}. " if linkedin else ""
    lines.append(
        f"- {social_prefix}Other social profiles (Facebook, X/Twitter, Instagram, GitHub, "
        f"portfolio, website): N/A. Referrer / recruitment agency: N/A. "
        f"Gender/race/disability: {kv.get('性別', 'Prefer not to say')}."
    )
    lines.append("- Privacy notices / acknowledgements: Yes (acknowledged).")
    return "\n".join(lines)


ANSWER_RULES = (
    "作答規則：\n"
    "- 用表單題目的語言作答：英文題目用英文答，中文題目用中文答。\n"
    "- 只輸出要填進欄位的值。不要解釋、不要說找不到資料、不要加註解或 Markdown。\n"
    "- 是非題只答 Yes 或 No（中文題答 是 或 否）。\n"
    "- 事實表沒有的人名、護照號碼、推薦人一律填 N/A，不要編造。\n"
    "- 不要編造任何經歷：公司、職稱、專案、工具、數字、成果，只能用事實表裡寫過的。\n"
    "  事實表沒有具體經歷時，就寫從學位與課程出發的回答，不要憑空生一個專案出來。"
)


# ---------------------------------------------------------------------------
# 2. 標籤清理與 DOM 標籤解析
# ---------------------------------------------------------------------------

_JUNK_LABEL = re.compile(r"^[\s*:：]*$|^\d+\s*/\s*\d+$|^文字欄位$|^(radio|dropdown) question$|^question$", re.I)


def clean_label(s: str) -> str:
    s = (s or "").replace("\xa0", " ")
    s = re.sub(r"\s+", " ", s).strip()
    s = re.sub(r"\s*\b\d+\s*/\s*\d+\s*$", "", s)  # 字數計數器 0/200
    s = s.strip(" *:：")
    return "" if _JUNK_LABEL.match(s) else s


LABEL_JS = r"""e => {
  const txt = n => n ? (n.innerText || n.textContent || '').replace(/\s+/g, ' ').trim() : '';
  const ok = s => { s = (s || '').replace(/\s+/g, ' ').trim().replace(/^[*\s]+|[*\s]+$/g, '');
    return (!s || /^\d+\s*\/\s*\d+$/.test(s)) ? '' : s; };
  let s = '';
  const ids = (e.getAttribute('aria-labelledby') || '').split(/\s+/).filter(Boolean);
  if (ids.length) { s = ok(ids.map(i => txt(document.getElementById(i))).join(' ')); if (s) return s; }
  s = ok(e.getAttribute('aria-label')); if (s) return s;
  if (e.id) { try { s = ok(txt(document.querySelector('label[for="' + CSS.escape(e.id) + '"]'))); if (s) return s; } catch (_) {} }
  const wrap = e.closest('label'); if (wrap) { s = ok(txt(wrap)); if (s) return s; }
  s = ok(e.getAttribute('placeholder')); if (s) return s;
  s = ok(e.getAttribute('title')); if (s) return s;
  let p = e.parentElement;
  for (let i = 0; p && i < 6; i++, p = p.parentElement) {
    const ctrls = p.querySelectorAll('input:not([type=hidden]), select, textarea');
    if (ctrls.length > 1) break;
    for (const l of p.querySelectorAll('label, legend, [class*="label"], [class*="title"], [class*="question"]')) {
      s = ok(txt(l)); if (s) return s;
    }
  }
  return ok(e.getAttribute('name'));
}"""

GROUP_LABEL_JS = r"""e => {
  const txt = n => n ? (n.innerText || n.textContent || '').replace(/\s+/g, ' ').trim() : '';
  const ok = s => { s = (s || '').replace(/\s+/g, ' ').trim().replace(/^[*\s]+|[*\s]+$/g, '');
    return (!s || /^\d+\s*\/\s*\d+$/.test(s)) ? '' : s; };
  let s = '';
  const fs = e.closest('fieldset');
  if (fs) { s = ok(txt(fs.querySelector('legend'))); if (s) return s; }
  const rg = e.closest('[role=radiogroup]');
  if (rg) {
    const ids = (rg.getAttribute('aria-labelledby') || '').split(/\s+/).filter(Boolean);
    if (ids.length) { s = ok(ids.map(i => txt(document.getElementById(i))).join(' ')); if (s) return s; }
    s = ok(rg.getAttribute('aria-label')); if (s) return s;
  }
  const name = e.getAttribute('name');
  const optLabels = new Set();
  const radios = name ? [...document.querySelectorAll('input[type=radio]')].filter(r => r.getAttribute('name') === name) : [e];
  for (const r of radios) {
    if (r.id) { try { optLabels.add(txt(document.querySelector('label[for="' + CSS.escape(r.id) + '"]'))); } catch (_) {} }
    optLabels.add(txt(r.closest('label'))); optLabels.add((r.value || '').trim());
    if (r.parentElement) optLabels.add(txt(r.parentElement));
  }
  let p = e.parentElement;
  for (let i = 0; p && i < 8; i++, p = p.parentElement) {
    const ctrls = [...p.querySelectorAll('input:not([type=hidden]), select, textarea')];
    if (ctrls.some(c => !(c.type === 'radio' && (name ? c.getAttribute('name') === name : c === e)))) break;
    for (const line of (p.innerText || '').split('\n')) {
      const t = ok(line);
      if (t && !optLabels.has(t) && !/^(yes|no|是|否)$/i.test(t)) return t;
    }
  }
  return '';
}"""


async def element_label(locator) -> str:
    try:
        return clean_label(await locator.evaluate(LABEL_JS))
    except Exception:
        return ""


async def radio_group_label(locator) -> str:
    try:
        return clean_label(await locator.evaluate(GROUP_LABEL_JS))
    except Exception:
        return ""


# ---------------------------------------------------------------------------
# 3. 規則輔助函式
# ---------------------------------------------------------------------------

_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
_MON_WORD = r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sept?(?:ember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
_MON_RE = re.compile(r"\b" + _MON_WORD + r"\b\.?(?:\s*/\s*" + _MON_WORD + r"\b)?(?:\s*'?\s*,?\s*(\d{4}|'\d{2}))?", re.I)
_RANGE_WORD = re.compile(r"\b(from|to|till|until|through|thru|between|and|in|by|starting|start)\b|[-–~]", re.I)


def _has_cjk(s: str) -> bool:
    return bool(re.search(r"[㐀-鿿]", s or ""))


def _month_mentions(text: str):
    """回傳 [(year|None, month), ...]。May 只有緊鄰年份或區間詞時才算月份。"""
    out = []
    for m in _MON_RE.finditer(text):
        word, year = m.group(1).lower(), m.group(3)
        if word == "may" and not year:
            before = text[max(0, m.start() - 12):m.start()]
            after = text[m.end():m.end() + 10]
            if not (_RANGE_WORD.search(before) and (_RANGE_WORD.search(after) or _MON_RE.match(after.strip(" -–~")))):
                continue
        y = None
        if year:
            y = int(year) if len(year) == 4 else 2000 + int(year[1:])
        out.append([y, _MONTHS[word[:3]]])
    nxt = None
    for item in reversed(out):
        if item[0] is not None:
            nxt = item[0]
        elif nxt is not None:
            item[0] = nxt
    return [tuple(x) for x in out]


def _default_year(month: int) -> int:
    win = availability_window()
    if win:
        return win[0].year
    return datetime.date.today().year


def _window_from_text(text: str):
    ms = _month_mentions(text)
    if len(ms) < 2:
        return None
    (y1, m1), (y2, m2) = ms[0], ms[-1]
    y1 = y1 or _default_year(m1)
    y2 = y2 or y1
    if (y2, m2) < (y1, m1):
        y2 = y1 + 1
    return (y1, m1), (y2, m2)


def _within_availability(start, end) -> bool:
    win = availability_window()
    if not win:
        return False
    s, e = win
    return (s.year, s.month) <= start and end <= (e.year, e.month)


def _job_window_inside() -> bool:
    """職缺標題或描述本身寫的期間是否落在可實習期間內。"""
    if not availability_window():
        return False
    for txt in (_job.get("duration", ""), _job.get("title", ""), (_job.get("description", "") or "")[:1500]):
        w = _window_from_text(txt or "")
        if w and _within_availability(*w):
            return True
    return False


def availability_answer(q: str):
    """可實習期間類是非題，回傳 'Yes'／'No'／None（日期未設定或非此類題目時回 None）。"""
    win = availability_window()
    if not win:
        return None
    s_date, _ = win
    ql = q.lower()
    if re.search(r"\b(immediately|immediate start|right away|asap|as soon as possible|urgent(ly)?)\b", ql) and \
            re.search(r"\b(start|join|available|begin|commence)\b", ql):
        return "Yes" if s_date <= datetime.date.today() + datetime.timedelta(days=7) else "No"
    ctx = re.search(r"avail|commit|start|begin|commence|intern|period|duration|work (from|between)|from .* to", ql)
    if not ctx:
        return None
    w = _window_from_text(q)
    if w:
        return "Yes" if _within_availability(*w) else "No"
    ms = _month_mentions(q)
    if len(ms) == 1 and re.search(r"\b(start|begin|commence|join)\b", ql):
        y, m = ms[0]
        y = y or _default_year(m)
        return "Yes" if _within_availability((y, m), (y, m)) else "No"

    dm = re.search(r"(\d+(?:\.\d+)?)\s*(?:-|–|to)?\s*(\d+(?:\.\d+)?)?\s*-?\s*months?", ql) or \
        re.search(r"\b(six|five|four|three|twelve)\b[\s-]*months?", ql)
    if dm and re.search(r"avail|commit|intern|duration|work|period", ql):
        words = {"three": 3, "four": 4, "five": 5, "six": 6, "twelve": 12}
        g1 = dm.group(1)
        need = float(words.get(g1, g1) if g1 in words else g1)
        strict = bool(re.search(r"more than|over|longer than|exceed|beyond", ql))
        have = available_months()
        if have is None:
            return None
        if strict:
            return "Yes" if have > need else "No"
        if need <= have:
            return "Yes"
        ms = _month_mentions(q)
        if len(ms) == 1 and need <= 6:
            y, m = ms[0]
            y = y or _default_year(m)
            end_m = m + int(round(need)) - 1
            end = (y + (end_m - 1) // 12, (end_m - 1) % 12 + 1)
            return "Yes" if _within_availability((y, m), end) else "No"
        if need <= 6 and _job_window_inside():
            return "Yes"
        return "No"
    return None


def _find_opt(opts, *patterns, exclude=None):
    for p in patterns:
        for o in opts:
            ol = o.lower().strip()
            if re.search(p, ol) and not (exclude and re.search(exclude, ol)):
                return o
    return None


def _yes(opts):
    return _find_opt(opts, r"^\W*(yes|true)\b|^\W*(是|是的|有|曾)(?:$|\W)")


def _no(opts):
    return _find_opt(opts, r"^\W*(no|false)\b|^\W*(否|沒有|无|不是|未曾|不曾|不)(?:$|\W)", exclude=r"^\W*no[nt]\w")


_PRIVACY = re.compile(
    r"privacy|personal data|pdpa|data protection|acknowledg|terms and conditions|terms of use|"
    r"i (confirm|declare|certify) that|have read|consent to the (collection|use|processing)",
    re.I,
)
_PRIVACY_EXCLUDE = re.compile(
    r"marketing|whatsapp|newsletter|talent (community|pool)|future (job|opportunit|role)|sms|"
    r"\bai\b|artificial intelligence|automated decision|without (the )?(use|help|assistance)",
    re.I,
)
_FRIEND = re.compile(r"\b(friends?|family|relatives?|related to|personal relationship|know (any|some)one)\b", re.I)
_PHONE_CODE = re.compile(r"(country|phone|dial(l?ing)?|calling|area)\s*code|國碼|区号|區碼", re.I)
_PAREN_HINT = re.compile(r"[\(（][^\)）]*[\)）]")
_PHONE_NUMBER_FIELD = re.compile(
    r"\b(mobile|phone|telephone|tel|contact|whatsapp|hp)\b[^.]{0,16}\b(number|no\.?|num)\b|"
    r"\bnumber\b[^.]{0,16}\b(mobile|phone|telephone)\b|手機號碼|電話號碼|联系电话",
    re.I,
)


def _is_phone_code_field(text: str) -> bool:
    """分辨「國碼欄」和「電話號碼欄（括號裡只是格式提示）」。

    「Mobile Number (with country code)」要的是完整號碼，不是 +65。真實投遞模擬時
    這一欄被填成只有國碼，等於留了一個聯絡不到人的電話。
    """
    bare = _PAREN_HINT.sub(" ", str(text or ""))
    if not _PHONE_CODE.search(bare):
        return False
    return not _PHONE_NUMBER_FIELD.search(bare)
_SOCIAL = re.compile(
    r"facebook|twitter|\bx\s*\(|instagram|tiktok|github|portfolio|personal (web)?site|^\W*website\W*$|blog|social media (profile|link|url)",
    re.I,
)
_REFERRAL = re.compile(r"\\breferr(er|ed|al)\\b|recruitment agency|agency name|employee referral", re.I)

_ID_EXCLUDE_RE = re.compile(
    r"passport|護照|student id|matric|employee id|job id|tax|bank|apple id|user id|"
    r"name as per|as per nric|as per fin",
    re.I,
)
_ID_QUESTION_RE = re.compile(
    r"\bnric\b|\bfin\s*(?:number|no\.?|#)\b|\bfin\b|unique identification number|"
    r"identification number|identity number|national id|government id|"
    r"證件號碼|证件号码|唯一識別號碼|唯一识别号码|居留證號碼|身分證字號",
    re.I,
)


def _matches_pattern_entry(text: str, patterns: list[str], exclude_patterns: list[str] | None = None) -> bool:
    if not text or not patterns:
        return False
    if exclude_patterns and any(re.search(ep, text, re.I) for ep in exclude_patterns):
        return False
    return any(re.search(p, text, re.I) for p in patterns)


def _is_id_number_question(q: str, opts: list[str] | None = None) -> bool:
    """判斷是否為證件號碼題（任何地區一律回 ASK_USER，排除 name as per / job id / student id 等）。"""
    if _REFERRAL.search(q) or _ID_EXCLUDE_RE.search(q):
        return False
    if _ID_QUESTION_RE.search(q):
        return True
    if opts and re.search(r"\b(id|identification|identity|document)\s*(type|number|no\.?|#)?\b|證件|身分證", q, re.I):
        return any(re.search(r"\b(nric|fin)\b", o, re.I) for o in opts)
    return False


def _match_region_specific_category(q: str, opts: list[str] | None, reg: dict) -> str | None:
    """回傳命中的地區專屬題目類別名稱（如 'sc_pr', 'mom_passes'），未命中回 None。"""
    patterns_map = reg.get("region_specific_patterns") or {}
    opts_list = opts or []
    for cat, spec in patterns_map.items():
        if not isinstance(spec, dict):
            continue
        excludes = spec.get("exclude_patterns") or []
        q_pats = spec.get("question_patterns") or []
        o_pats = spec.get("option_patterns") or []
        if _matches_pattern_entry(q, q_pats, excludes):
            return cat
        if opts_list and o_pats and not (excludes and any(re.search(ep, q, re.I) for ep in excludes)):
            if any(_matches_pattern_entry(o, o_pats, excludes) for o in opts_list):
                return cat
    return None


def _match_phone_code_option(opts: list[str], code: str, facts: dict[str, str], reg: dict, use_region_kw: bool) -> str | None:
    digits = code.lstrip("+").strip()
    if not digits:
        return None
    if use_region_kw:
        for kw in reg.get("phone_country_keywords") or []:
            hit = _find_opt(opts, rf"\b{re.escape(kw.lower())}\b" if kw.isalpha() else re.escape(kw.lower()))
            if hit:
                return hit
    country = str(facts.get("國家") or "").strip().lower()
    if country:
        hit = _find_opt(opts, rf"{re.escape(country)}.*\+\s*{re.escape(digits)}(?!\d)|\+\s*{re.escape(digits)}(?!\d).*{re.escape(country)}")
        if hit:
            return hit
    return _find_opt(
        opts,
        rf"\(\s*\+\s*{re.escape(digits)}\s*\)",
        rf"(?<!\d)\+\s*{re.escape(digits)}(?!\d)",
    )


def _classify_degree_level(text: str, reg: dict) -> str | None:
    tl = (text or "").lower().strip()
    if not tl:
        return None
    if re.search(r"ph\.?d|doctor|博士", tl):
        return "phd"
    if re.search(r"master|post[- ]?grad|\bm\.?s\.?\b|\bm\.?sc\b|\bm\.?a\.?\b|\bm\.?eng\b|\bmba\b|碩士|研究生", tl):
        return "postgraduate"
    if re.search(r"bachelor|undergrad|\bb\.?s\.?\b|\bb\.?a\.?\b|\bb\.?eng\b|\bb\.?sc\b|\bbba\b|學士|大學|本科", tl):
        return "undergraduate"
    if re.search(r"diploma|polytechnic|\bpoly\b|associate|副學士|專科|文憑", tl):
        return "diploma"
    level_aliases = (reg.get("education") or {}).get("level_aliases") or {}
    for lvl in ("phd", "postgraduate", "undergraduate", "diploma"):
        for alias in level_aliases.get(lvl) or []:
            if re.search(rf"\b{re.escape(alias.lower())}\b", tl):
                return lvl
    return None


def _match_degree_option(opts: list[str], level: str | None) -> str | None:
    if not level:
        return None
    if level == "phd":
        return _find_opt(opts, r"ph\.?d|doctor", r"post[- ]?grad|post graduate", r"master", r"\bgraduate\b")
    if level == "postgraduate":
        return _find_opt(opts, r"post[- ]?grad|post graduate", r"master", r"\bgraduate\b")
    if level == "undergraduate":
        return _find_opt(opts, r"undergrad|bachelor|\bdegree\b", exclude=r"master|post|diploma|associate")
    if level == "diploma":
        return _find_opt(opts, r"diploma|polytechnic|associate")
    return None


def _extract_prev_school(raw_prev: str) -> str:
    s = (raw_prev or "").strip()
    if not s:
        return ""
    return re.split(r"[，,]", s, maxsplit=1)[0].strip()


def _school_acronym(name: str) -> str:
    stop = {"of", "the", "and", "at", "in", "for", "on", "&"}
    words = [w for w in re.findall(r"[A-Za-z0-9]+", name) if w.lower() not in stop]
    if len(words) < 2:
        return ""
    return "".join(w[0].upper() for w in words)


def _school_variants(school: str, reg: dict) -> list[str]:
    s = school.strip()
    if not s:
        return []
    sl = s.lower()
    variants = [s]
    aliases_map = (reg.get("education") or {}).get("school_aliases") or {}
    for group in aliases_map.values():
        if not isinstance(group, list):
            continue
        gl = [str(x).strip().lower() for x in group if str(x).strip()]
        if any(sl == g or (len(g) >= 4 and g in sl) or (len(sl) >= 4 and sl in g) for g in gl):
            for x in group:
                if x not in variants:
                    variants.append(str(x).strip())
    acr = _school_acronym(s)
    if len(acr) >= 3 and acr not in variants:
        variants.append(acr)
    return variants


_GENERIC_SCHOOL_WORDS = {"university", "college", "school", "institution", "institute", "polytechnic", "academy", "other", "others"}


def _match_school_option(opts: list[str], school: str, reg: dict) -> str | None:
    variants = _school_variants(school, reg)
    if not variants:
        return None
    for v in variants:
        vl = v.lower().strip()
        if not vl:
            continue
        hit = _find_opt(opts, rf"\b{re.escape(vl)}\b")
        if hit:
            return hit
    # 若使用者輸入縮寫（如 NCKU），比對選項文字的首字母縮寫
    sl_compact = re.sub(r"[^a-z0-9]", "", school.lower())
    if 2 <= len(sl_compact) <= 8 and school.strip().isalpha():
        for o in opts:
            acr = _school_acronym(o).lower()
            if acr and acr == sl_compact:
                return o
    # 較長全名的子字串比對（排除僅含 university / college 等泛稱）
    if len(school.strip()) >= 6:
        sl = school.strip().lower()
        for o in opts:
            ol = o.lower().strip()
            if ol in _GENERIC_SCHOOL_WORDS:
                continue
            if len(ol) >= 6 and (sl in ol or ol in sl):
                return o
    return None


def _extract_graduation_year(facts: dict[str, str]) -> str:
    raw = str(facts.get("預計畢業") or "").strip()
    m = re.search(r"\b(20\d{2}|19\d{2})\b", raw)
    return m.group(1) if m else ""


def _resolve_user_pass(facts: dict[str, str], reg: dict) -> dict | None:
    status = str(facts.get("工作許可身分") or "").strip()
    if not status:
        return None
    pass_types = (reg.get("work_authorization") or {}).get("pass_types") or []
    for pt in pass_types:
        negs = pt.get("negated_patterns") or []
        if negs and any(re.search(np, status, re.I) for np in negs):
            continue
        for pat in pt.get("profile_patterns") or []:
            if re.search(pat, status, re.I):
                return pt
    return None


def _match_pass_option(opts: list[str], user_pass: dict, reg: dict) -> str | None:
    for pat in user_pass.get("option_patterns") or []:
        hit = _find_opt(opts, pat)
        if hit:
            return hit
    if not user_pass.get("is_citizen_or_pr"):
        for pat in (reg.get("work_authorization") or {}).get("non_citizen_fallback_patterns") or []:
            hit = _find_opt(opts, pat)
            if hit:
                return hit
    return None


_REGION_PASS_CATEGORIES = {
    "sg": {"sc_pr", "mom_passes"},
    "tw": {"tw_work_auth"},
    "us": {"us_work_auth"},
    "uk": {"uk_work_auth"},
    "eu": {"eu_work_auth"},
}
_ALL_PASS_CATEGORIES = {cat for cats in _REGION_PASS_CATEGORIES.values() for cat in cats}
_REGION_ASK_CATEGORIES = {
    "cpf",
    "national_service",
    "tw_id_military",
    "tw_id_numbers",
    "tw_military",
    "tw_labor_health",
    "tw_annual_salary_months",
    "tw_roc_date",
    "us_ssn_eeo",
    "us_eeo",
    "us_ssn_itin",
    "us_clearance_itar",
    "us_background_drug",
    "uk_rtw_ni",
    "uk_share_code",
    "uk_ni_number",
    "uk_dbs_check",
    "uk_diversity_monitoring",
    "eu_tax_id_iban",
    "eu_national_id",
    "eu_member_state_permit",
}
_WORK_AUTH_Q_RE = re.compile(
    r"\b(citizen|citizenship|permanent resident|\bpr\b|sc/pr|work pass|pass type|"
    r"immigration status|residency status|resident status|work authori[sz]ation|"
    r"right to work)\b|"
    r"\b(?:legally\s+)?authori[sz]ed\s+to\s+work\b|\beligible\s+to\s+work\b|"
    r"合法工作|工作權",
    re.I,
)


def _detect_asked_passes(ql: str, reg: dict) -> list[dict]:
    pass_types = (reg.get("work_authorization") or {}).get("pass_types") or []
    hits = []
    for pt in pass_types:
        if pt.get("id") in ("citizen", "pr"):
            continue
        negs = pt.get("negated_patterns") or []
        if negs and any(re.search(np, ql, re.I) for np in negs):
            continue
        if any(re.search(pat, ql, re.I) for pat in (pt.get("option_patterns") or [])):
            hits.append(pt)
    return hits


def _answer_region_pass_yes_no(ql: str, user_pass: dict, reg: dict) -> str | None:
    eff = str(reg.get("effective_region") or "_default").lower()
    pass_types = (reg.get("work_authorization") or {}).get("pass_types") or []
    asked_passes = _detect_asked_passes(ql, reg)

    c_pats = [r"\bcitizen(?:ship)?\b"]
    pr_pats = [r"permanent\s+resident", r"\bpr\b"]
    if eff == "sg":
        c_pats.append(r"\bsingaporean\b")
        pr_pats.extend([r"sc\s*/\s*pr", r"\bspr\b"])
    for pt in pass_types:
        if pt.get("id") == "citizen":
            c_pats.extend(pt.get("option_patterns") or [])
        elif pt.get("id") == "pr":
            for op in pt.get("option_patterns") or []:
                if op != r"^\W*pr\b":
                    pr_pats.append(op)

    asked_c = any(re.search(p, ql, re.I) for p in c_pats)
    asked_pr = any(re.search(p, ql, re.I) for p in pr_pats)
    if eff == "uk" and re.search(r"pre[- ]?settled", ql, re.I) and not re.search(
        r"\bilr\b|indefinite\s+leave|permanent\s+resident|\bpr\b|(?<!pre[- ])\bsettled\s*status\b",
        re.sub(r"pre[- ]?settled(?:\s+status)?", "", ql, flags=re.I),
        re.I,
    ):
        asked_pr = False

    # 若題目明確問是否持有特定 pass（如「若非公民/PR，是否持有 Student Pass？」），優先看特定 pass
    if asked_passes and (re.search(r"\b(hold|have|possess|valid|currently on)\b", ql) or not (asked_c or asked_pr)):
        asked_ids = {p.get("id") for p in asked_passes}
        return "Yes" if user_pass.get("id") in asked_ids else "No"
    if asked_c and asked_pr:
        return "Yes" if user_pass.get("is_citizen_or_pr") else "No"
    if asked_c:
        return "Yes" if user_pass.get("is_citizen") else "No"
    if asked_pr:
        return "Yes" if user_pass.get("is_pr") else "No"
    if asked_passes:
        asked_ids = {p.get("id") for p in asked_passes}
        return "Yes" if user_pass.get("id") in asked_ids else "No"

    auth = user_pass.get("authorized_to_work")
    if re.search(r"\bwork\s*pass\b", ql) and not re.search(
        r"authori[sz]ed|eligible|legally.*work|right to work|合法工作|工作權", ql
    ):
        if user_pass.get("is_citizen_or_pr"):
            return "No"
        if auth is None:
            return ASK_USER
        return "Yes" if auth else "No"
    if re.search(
        r"authori[sz]ed|eligible|legally.*work|right to work|work\s+authori[sz]ation|合法工作|工作權", ql
    ):
        if auth is None:
            return ASK_USER
        return "Yes" if auth else "No"
    return None


def _parse_money_token(num_s: str, suffix: str) -> float:
    val = float(num_s.replace(",", ""))
    if suffix and suffix.lower() == "k":
        val *= 1000.0
    return val


def _match_salary_bracket(opts: list[str], amount: float) -> str | None:
    money_re = re.compile(r"(?:sgd|sg\$|s\$|\$|usd|jpy|twd|eur|£|€|¥)?\s*(\d[\d,]*(?:\.\d+)?)\s*(k)?", re.I)
    for o in opts:
        ol = o.lower().strip()
        if any(w in ol for w in ("negotiable", "not applicable", "prefer not", "n/a")):
            continue
        matches = list(money_re.finditer(ol))
        if not matches:
            continue
        nums = [_parse_money_token(m.group(1), m.group(2) or "") for m in matches]
        if len(nums) >= 2:
            lo, hi = min(nums[0], nums[1]), max(nums[0], nums[1])
            if lo <= amount <= hi:
                return o
        elif len(nums) == 1:
            bound = nums[0]
            if re.search(r"below|under|less than|<\s*(?!\=)", ol):
                if amount < bound:
                    return o
            elif re.search(r"up to|at most|<=", ol):
                if amount <= bound:
                    return o
            elif re.search(r"above|over|more than|>\s*(?!\=)", ol) and "and above" not in ol:
                if amount > bound:
                    return o
            elif re.search(r"and above|at least|>=|\+", ol):
                if amount >= bound:
                    return o
            elif amount == bound:
                return o
    return None


def _question_salary_currency(text: str) -> str | None:
    tl = (text or "").lower()
    if re.search(r"\bsgd\b|\bsg\$|(?:^|[^a-z])s\$|singapore dollar", tl):
        return "SGD"
    if re.search(r"\busd\b|\bus\$", tl):
        return "USD"
    if re.search(r"\bjpy\b|¥|yen\b", tl):
        return "JPY"
    if re.search(r"\btwd\b|\bntd\b|\bnt\$", tl):
        return "TWD"
    if re.search(r"\beur\b|€", tl):
        return "EUR"
    return None


def _is_salary_question(ql: str, opts_l: str, reg: dict) -> bool:
    if re.search(r"current salary|last drawn|present salary|current compensation|目前薪資|現職薪資", ql):
        return False
    kws = (reg.get("salary") or {}).get("keywords") or []
    if any(kw.lower() in ql for kw in kws):
        return True
    syms = (reg.get("salary") or {}).get("currency_symbols") or []
    return any(sym.lower() in opts_l for sym in syms)


# ---------------------------------------------------------------------------
# 4. 選擇題與文字題規則
# ---------------------------------------------------------------------------

def rule_option(q: str, opts: list[str], region: str | None = None):
    """選擇題規則。回傳選項文字、NO_GUESS、ASK_USER，或 None（交給 LLM）。"""
    q = clean_label(q)
    ql = q.lower()
    opts = [o.strip() for o in opts if o and o.strip()]
    if not opts:
        return None
    opts_l = " | ".join(o.lower() for o in opts)

    facts = _get_facts()
    reg = load_region(region)
    is_default = bool(reg.get("is_default", True))

    # 1. 證件號碼：任何地區永遠回 ASK_USER
    if _is_id_number_question(q, opts):
        return ASK_USER

    # 2. _default（或未知地區退回 _default）遇到地區專屬題目一律回 ASK_USER
    if is_default:
        cat = _match_region_specific_category(q, opts, reg)
        if cat:
            return ASK_USER

    # 3. 電話國碼（profile 優先；未填時才用地區預設；_default 且無資料則 ASK_USER）
    if _PHONE_CODE.search(ql) or (re.search(r"\b(phone|mobile|country)\b", ql) and re.search(r"\(\+\d+\)", opts_l)):
        phone_code, used_region_kw = _resolve_phone_code(facts, reg)
        if not phone_code:
            return ASK_USER
        hit = _match_phone_code_option(opts, phone_code, facts, reg, used_region_kw)
        return hit or NO_GUESS

    # 4. 全職／兼職
    if re.search(r"full[\s-]?time", opts_l) and re.search(r"part[\s-]?time", opts_l):
        ft_pt = (facts.get("全職或兼職") or "Full-time").lower()
        if "part" in ft_pt:
            return _find_opt(opts, r"part[\s-]?time", exclude=r"full[\s-]?time") or NO_GUESS
        return _find_opt(opts, r"full[\s-]?time", exclude=r"part[\s-]?time|less than") or NO_GUESS

    yes, no = _yes(opts), _no(opts)

    # 5. 各國工作許可／公民／PR／合法工作權／地區題目（非 _default 時依對應 regions/*.yaml 與 profile 判斷）
    if not is_default:
        eff = str(reg.get("effective_region") or "_default").lower()
        cat = _match_region_specific_category(q, opts, reg)
        if cat in _REGION_ASK_CATEGORIES:
            return ASK_USER
        if cat == "sg_education":
            cur_lvl = _classify_degree_level(facts.get("學位", ""), reg)
            if not cur_lvl:
                return ASK_USER
            if not re.search(r"bachelor|undergrad|master|postgrad", opts_l):
                if eff == "sg" and cur_lvl == "diploma":
                    return _find_opt(opts, r"polytechnic|diploma") or NO_GUESS
                return ASK_USER
        if cat in _ALL_PASS_CATEGORIES and cat not in _REGION_PASS_CATEGORIES.get(eff, set()):
            return ASK_USER

        is_pass_or_citizen_q = (
            cat in _REGION_PASS_CATEGORIES.get(eff, set())
            or bool(_WORK_AUTH_Q_RE.search(ql))
            or bool(_detect_asked_passes(ql, reg))
        )
        if is_pass_or_citizen_q and not re.search(r"sponsorship|sponsor|協辦|協助申請", ql):
            user_pass = _resolve_user_pass(facts, reg)
            if user_pass is None:
                return ASK_USER
            if yes and no and len(opts) <= 3:
                ans = _answer_region_pass_yes_no(ql, user_pass, reg)
                if ans == ASK_USER:
                    return ASK_USER
                if ans == "Yes":
                    return yes
                if ans == "No":
                    return no
            else:
                return _match_pass_option(opts, user_pass, reg) or NO_GUESS

    # 6. 工作簽證 / sponsorship（依 profile 的 work_authorization 判斷）
    if re.search(r"without (?:visa |work )?sponsorship", ql) and yes and no:
        can_work = facts.get("可否無需協辦即工作", "")
        if can_work == "Yes":
            if not is_default:
                user_pass = _resolve_user_pass(facts, reg)
                if user_pass is not None and user_pass.get("authorized_to_work") in (False, None):
                    return ASK_USER
            return yes
        if can_work == "No":
            return no
        return ASK_USER
    if re.search(r"\b(?:require|need)\b.{0,30}\bsponsorship\b|\b(?:require|need)\s+(?:a\s+)?(?:visa|immigration)\b|\bvisa sponsorship\b", ql) and yes and no:
        needs = facts.get("需要雇主協辦工作許可", "")
        if needs == "Yes":
            return yes
        if needs == "No":
            return no
        return ASK_USER

    # 7. 薪資／津貼級距（依 profile 期望月薪數字與幣別匹配）
    if _is_salary_question(ql, opts_l, reg):
        q_cur = _question_salary_currency(f"{q} {opts_l}")
        prof_cur = (facts.get("幣別") or (reg.get("salary") or {}).get("currency") or "").upper()
        if q_cur and prof_cur and q_cur != prof_cur:
            return ASK_USER
        monthly_s = str(facts.get("期望月薪數字") or "").strip()
        if monthly_s:
            try:
                amount = float(monthly_s.replace(",", ""))
                hit = _match_salary_bracket(opts, amount)
                return hit or NO_GUESS
            except ValueError:
                pass
        return _find_opt(opts, r"\bnegotiable\b") or ASK_USER

    # 8. 學歷層級（Diploma / Undergraduate / Postgraduate、Bachelor / Master）
    if sum(bool(re.search(p, opts_l)) for p in [r"diploma|polytechnic", r"undergrad|bachelor", r"postgrad|post-graduate|master"]) >= 2 \
            and not re.search(r"school|university|institution|college|major|field", ql):
        cur_lvl = _classify_degree_level(facts.get("學位", ""), reg)
        prev_lvl = _classify_degree_level(facts.get("大學", ""), reg)
        if re.search(r"highest (completed|attained|obtained)|completed (degree|qualification)|already (have|hold|completed)", ql):
            target_lvl = prev_lvl or ("undergraduate" if cur_lvl in ("postgraduate", "phd") and facts.get("大學") else None)
            if not target_lvl:
                return ASK_USER
            return _match_degree_option(opts, target_lvl) or NO_GUESS
        if not cur_lvl:
            return ASK_USER
        return _match_degree_option(opts, cur_lvl) or NO_GUESS

    # 9. 是否正在攻讀特定學位（依 facts()["學位"] 判斷）
    if yes and no:
        if re.search(r"pursuing (a |an )?(bachelor|undergraduate)", ql) and not re.search(r"master|postgrad", ql):
            cur_lvl = _classify_degree_level(facts.get("學位", ""), reg)
            if not cur_lvl:
                return ASK_USER
            return yes if cur_lvl == "undergraduate" else no
        if re.search(r"pursuing (a |an )?(master|postgrad)", ql) and not re.search(r"bachelor|undergrad", ql):
            cur_lvl = _classify_degree_level(facts.get("學位", ""), reg)
            if not cur_lvl:
                return ASK_USER
            return yes if cur_lvl in ("postgraduate", "phd") else no

    # 10. 預計畢業年份（從 facts()["預計畢業"] 解析）
    if re.search(r"(expected|anticipated)?\s*graduation\s*year|year of (expected )?graduation|graduating year|預計畢業|畢業年份", ql):
        grad_year = _extract_graduation_year(facts)
        if not grad_year:
            return ASK_USER
        return _find_opt(opts, rf"\b{re.escape(grad_year)}\b") or NO_GUESS

    # 11. 親友在該公司任職
    if _FRIEND.search(ql) and "family name" not in ql and no:
        return no

    # 12. 利益衝突、曾應徵、曾任職、解僱、推薦等（一律 No / 不 / 否）
    if any(k in ql for k in [
        "曾應徵", "曾被解僱", "被要求辭去", "員工推薦", "美光員工", "親友", "推薦人", "以前任職", "先前受僱", "以前在", "工作過", "曾任職", "先前工作", "前僱主", "曾受僱",
        "previously applied", "previously worked", "former employee", "prior employment", "worked for", "employed by", "referred by", "employee referral", "dismissed", "terminated",
        "disciplinary", "conflict of interest", "convicted", "relative",
    ]) and no:
        return no

    # 13. 技能評估：上次使用技能時間
    if any(k in ql for k in ["上次使用此技能", "上次使用", "last used", "when did you last use", "most recent use"]):
        hit = _find_opt(opts, r"過去\s*1\s*年|past\s*1\s*year|within\s*1\s*year|目前仍在|currently|0-1|recent", r"1\s*年|1\s*year|1-2")
        return hit or (opts[0] if opts else None)

    # 14. 可實習期間／時長／立即到職（未設日期時 availability_answer 回 None，絕不亂選）
    if yes and no:
        av = availability_answer(q)
        if av == "Yes":
            return yes
        if av == "No":
            return no

    # 15. 隱私聲明／已閱讀確認
    if _PRIVACY.search(ql) and not _PRIVACY_EXCLUDE.search(ql):
        hit = _find_opt(
            opts,
            r"^\W*(yes|i consent|i agree|i confirm|i acknowledge|agree|accept|confirm|acknowledged?|i have read|understood)\b|^\W*是",
            exclude=r"^\W*(no|not|don'?t|do not|disagree|decline)\b",
        )
        if hit:
            return hit

    # 16. 學校清單：優先比對 profile 的 目前學校 與 大學（含常見縮寫）與 Other
    if re.search(r"\b(school|university|institution|college)\b|學校|大學", ql) and not re.search(r"location|country|city|year|type|level|degree|major|field", ql):
        if len(opts) >= 3:
            cur_school = str(facts.get("目前學校") or "").strip()
            prev_school = _extract_prev_school(facts.get("大學", ""))
            if not cur_school and not prev_school:
                return ASK_USER
            if re.search(r"\bcurrent\b|目前", ql):
                candidates = [cur_school]
            elif re.search(r"\b(previous|undergraduate|former|prior|bachelor)\b|大學|先前", ql):
                candidates = [prev_school, cur_school]
            else:
                candidates = [cur_school, prev_school]
            for sc in candidates:
                if sc:
                    hit = _match_school_option(opts, sc, reg)
                    if hit:
                        return hit
            return _find_opt(opts, r"^\W*others?\b|\bother\b") or NO_GUESS

    # 17. 求職來源
    if re.search(r"how did you (hear|learn|find|know)|where did you (hear|find|see)|source", ql):
        hit = _find_opt(opts, r"linkedin")
        if hit:
            return hit
    return None


def rule_text(q: str, region: str | None = None):
    """文字欄位規則。回傳 (值, 依據)、(ASK_USER, 依據)，或 None。"""
    q = clean_label(q)
    ql = q.lower()
    if not ql:
        return None

    facts = _get_facts()
    reg = load_region(region)
    is_default = bool(reg.get("is_default", True))
    is_question = "?" in q or "？" in q or bool(re.match(r"\s*(are|do|did|have|has|will|would|can|could|is|i am|i confirm)\b", ql))

    # 1. 姓名規則（先於證件號檢查，確保 Name as per NRIC/FIN 回全名）
    if any(k in ql for k in ["given name", "first name", "given name(s)"]) or ("western script" in ql and "given" in ql):
        first = facts.get("First name", "")
        return (first, "個人檔案(Given Name)") if first else None
    if any(k in ql for k in ["family name", "last name", "surname", "family name(s)"]) or ("western script" in ql and "family" in ql):
        last = facts.get("Last name", "")
        return (last, "個人檔案(Family Name)") if last else None
    if any(k in ql for k in ["full name", "legal name", "name as per nric", "name as per fin", "name as per passport", "姓名", "全名"]) and not _REFERRAL.search(ql):
        full = f'{facts.get("First name", "")} {facts.get("Last name", "")}'.strip()
        return (full, "個人檔案(Full Name)") if full else None

    # 2. 證件號碼／FIN 規則：任何地區一律回 ASK_USER
    if _is_id_number_question(q):
        return ASK_USER, "需使用者本人輸入（證件號碼）"

    # 3. _default（或未知地區退回 _default）遇到地區專屬題目一律回 ASK_USER
    if is_default:
        cat = _match_region_specific_category(q, None, reg)
        if cat:
            return ASK_USER, f"未設定地區或退回 _default，地區專屬題目（{cat}）需使用者確認"

    # 4. 目前薪資規則
    if any(k in ql for k in [
        "current salary", "current gross salary", "present salary", "last drawn salary", "last drawn",
        "current compensation", "current pay", "current remuneration", "目前薪資", "現職薪資", "目前待遇",
    ]) or ("current" in ql and any(k in ql for k in ["salary", "compensation", "remuneration", "pay", "allowance"])):
        return "0", "標準事實庫(Current Salary: 0)"

    # 5. 求職來源規則
    if any(k in ql for k in ["how did you hear", "hear about us", "source", "從何得知", "得知", "渠道"]):
        return "LinkedIn", "標準事實庫(求職來源)"

    # 6. 期望薪資／津貼
    if any(k in ql for k in ["expected salary", "expected monthly", "expected allowance", "expected stipend", "expected compensation", "expected pay", "期望月薪", "期望薪資", "期望津貼"]):
        q_cur = _question_salary_currency(q)
        prof_cur = (facts.get("幣別") or (reg.get("salary") or {}).get("currency") or "").upper()
        if q_cur and prof_cur and q_cur != prof_cur:
            return ASK_USER, f"個人檔案幣別（{prof_cur}）與題目幣別（{q_cur}）不符"
        monthly_num = str(facts.get("期望月薪數字") or "").strip()
        expected_full = str(facts.get("期望月薪") or "").strip()
        numeric_hint = bool(re.search(r"numbers?\s*only|numeric|digits|\bsgd\b|\busd\b|\bjpy\b|\btwd\b", ql))
        if monthly_num:
            if numeric_hint:
                return monthly_num, f"個人檔案(期望月薪數字 {monthly_num})"
            return expected_full or monthly_num, "個人檔案(期望月薪)"
        if numeric_hint:
            return ASK_USER, "未設定期望月薪數字，需使用者確認"
        if expected_full:
            return expected_full, "個人檔案(期望月薪)"

    # 7. 各國工作許可／公民／PR／合法工作權文字或是非題（非 _default 時依對應 regions/*.yaml 與 profile 判斷）
    if not is_default:
        eff = str(reg.get("effective_region") or "_default").lower()
        cat = _match_region_specific_category(q, None, reg)
        if cat in _REGION_ASK_CATEGORIES or cat == "sg_education":
            return ASK_USER, f"地區專屬題目（{cat}）需使用者確認"
        if cat in _ALL_PASS_CATEGORIES and cat not in _REGION_PASS_CATEGORIES.get(eff, set()):
            return ASK_USER, f"跨地區工作許可題目（{cat}）需使用者確認"
        if cat in _REGION_PASS_CATEGORIES.get(eff, set()) or _WORK_AUTH_Q_RE.search(ql) or _detect_asked_passes(ql, reg):
            if re.search(r"sponsorship|sponsor|協辦|協助申請", ql):
                pass  # 交由下方 sponsorship 規則處理
            else:
                user_pass = _resolve_user_pass(facts, reg)
                if user_pass is None:
                    return ASK_USER, "未設定工作許可身分，需使用者確認"
                if is_question:
                    ans = _answer_region_pass_yes_no(ql, user_pass, reg)
                    if ans == ASK_USER:
                        return ASK_USER, f"工作許可授權需使用者確認({user_pass.get('label')})"
                    if ans is not None:
                        return ans, f"個人檔案({user_pass.get('label')})"
                status = facts.get("工作許可身分", "")
                if status:
                    return status, "個人檔案(工作許可身分)"
                return ASK_USER, "未設定工作許可身分，需使用者確認"

    # 8. 工作簽證 sponsorship（跨地區通用，依 profile 判斷）
    if re.search(r"without (?:visa |work )?sponsorship", ql):
        can_work = facts.get("可否無需協辦即工作", "")
        if can_work == "Yes":
            if not is_default:
                user_pass = _resolve_user_pass(facts, reg)
                if user_pass is not None and user_pass.get("authorized_to_work") in (False, None):
                    return ASK_USER, f"工作許可授權受限({user_pass.get('label')})，需使用者確認"
            return can_work, "個人檔案(可否無需協辦即工作)"
        return (can_work, "個人檔案(可否無需協辦即工作)") if can_work else (ASK_USER, "未設定無需協辦工作資格")
    if re.search(r"\b(?:require|need)\b.{0,30}\bsponsorship\b|\b(?:require|need)\s+(?:a\s+)?(?:visa|immigration)\b|\bvisa sponsorship\b", ql):
        needs = facts.get("需要雇主協辦工作許可", "")
        return (needs, "個人檔案(需要雇主協辦工作許可)") if needs else (ASK_USER, "未設定工作許可需求")

    # 9. 地址、郵遞區號、基本個人資料欄位
    if any(k in ql for k in ["address line 1", "street address", "street", "address 1", "residential address", "home address"]) or ql in ["address", "地址", "居住地址"]:
        addr = facts.get("地址", "")
        return (addr, "個人檔案(Address)") if addr else None
    if any(k in ql for k in ["postal code", "zip code", "postcode", "postal", "zip", "郵遞區號"]):
        postal = facts.get("郵遞區號", "")
        return (postal, "個人檔案(Postal Code)") if postal else None
    if not is_question and re.fullmatch(r"(current\s+)?(city|city of residence|location \(city\)|目前所在城市|城市)", ql):
        city = facts.get("目前所在城市", "")
        return (city, "個人檔案(City)") if city else None
    if not is_question and re.fullmatch(r"(country|country of residence|country/region|目前國家|國家)", ql):
        country = facts.get("國家", "")
        return (country, "個人檔案(Country)") if country else None
    if not is_question and re.search(r"preferred (first )?name|\bnickname\b|慣用名|偏好稱呼", ql):
        pref = facts.get("Preferred name", "") or facts.get("First name", "")
        return (pref, "個人檔案(Preferred Name)") if pref else None
    if not is_question and re.fullmatch(r"(e-?mail(\s+address)?|電子郵件|信箱)", ql):
        email = facts.get("Email", "")
        return (email, "個人檔案(Email)") if email else None
    if not is_question and "linkedin" in ql and not _REFERRAL.search(ql):
        linkedin = facts.get("LinkedIn 個人檔案網址", "")
        return (linkedin, "個人檔案(LinkedIn)") if linkedin else None

    # 10. 學校與預計畢業年份（動態來自 profile）
    if not is_question and re.search(r"^(current\s+)?(school|university|institution|college)(\s+name)?$|^name of (current )?(school|university|institution)$|^(目前)?(學校|就讀學校|大學名稱)$", ql):
        school = facts.get("目前學校", "")
        return (school, "個人檔案(目前學校)") if school else None
    if not is_question and re.search(r"(expected|anticipated)?\s*graduation\s*year|year of (expected )?graduation|graduating year|預計畢業年份|畢業年份", ql):
        grad_year = _extract_graduation_year(facts)
        return (grad_year, "個人檔案(預計畢業年份)") if grad_year else (ASK_USER, "未設定預計畢業年份")

    # 11. 技能描述（只用 profile 提供的學位與學校，不編造未提供的專案）
    if any(k in ql for k in ["描述您在職業生涯中如何使用此技能", "如何使用此技能", "how you used this skill", "how have you used this skill", "describe how you"]):
        deg = facts.get("學位", "")
        school = facts.get("目前學校", "")
        if deg and school:
            return f"Applied this skill in {deg} coursework and related academic projects at {school}.", "個人檔案(技能應用說明)"
        return None

    # 12. 非 LinkedIn 社群與推薦人
    if _SOCIAL.search(ql) and "linkedin" not in ql:
        return "N/A", "標準答案：除 LinkedIn 外無社群連結"
    if _REFERRAL.search(ql):
        return "N/A", "標準答案：無推薦人／仲介"

    # 13. 電話國碼
    if _is_phone_code_field(ql):
        phone_code, used_region_kw = _resolve_phone_code(facts, reg)
        if not phone_code:
            return ASK_USER, "未設定電話國碼，需使用者確認"
        src = f"地區預設國碼({reg.get('effective_region')} {phone_code})" if used_region_kw else f"個人檔案(電話國碼 {phone_code})"
        return phone_code, src

    # 14. 全職／兼職與學歷層級
    av = availability_answer(q) if is_question else None
    if not av and re.search(r"part[\s-]?time or full[\s-]?time|full[\s-]?time or part[\s-]?time", ql):
        ft_pt = facts.get("全職或兼職") or "Full-time"
        return ft_pt, "個人檔案(全職或兼職)"
    if re.search(r"diploma\s*/\s*undergraduate|undergraduate\s*/\s*postgraduate", ql):
        cur_lvl = _classify_degree_level(facts.get("學位", ""), reg)
        lvl_labels = {
            "diploma": "Diploma",
            "undergraduate": "Undergraduate",
            "postgraduate": "Postgraduate",
            "phd": "PhD",
        }
        if cur_lvl in lvl_labels:
            return lvl_labels[cur_lvl], f"個人檔案(學位層級 {lvl_labels[cur_lvl]})"
        return ASK_USER, "未設定學位層級，需使用者確認"

    # 15. 是非問句（親友、可實習期間、隱私聲明）
    if is_question:
        if _FRIEND.search(ql) and "family name" not in ql:
            return "No", "標準答案：無親友在該公司"
        if av:
            win = availability_window()
            if win:
                s, e = win
                if re.search(r"share|specify|indicate|state|provide|when|dates?\b|period", ql):
                    ft_pt = (facts.get("全職或兼職") or "Full-time").lower()
                    days = facts.get("每週天數") or "5"
                    av = f"{av} - available {ft_pt} ({days} days/week) {s:%d %b %Y} to {e:%d %b %Y}"
                return av, f"標準答案：可實習 {s} ～ {e}"
        if _PRIVACY.search(ql) and not _PRIVACY_EXCLUDE.search(ql):
            return "Yes", "隱私聲明確認"

    # 16. 技能年資
    m = re.search(r"how many years.*\b(?:with|in|of|using)\s+([a-z0-9+#./ ]+?)\s*\??\*?$", ql)
    if m:
        skill = m.group(1).strip().lower()
        for k, v in load_facts()["years"].items():
            if k.lower() == skill or k.lower().replace(" ", "") == skill.replace(" ", ""):
                return v, f"標準答案年資表：{k} {v}"
    return None


# ---------------------------------------------------------------------------
# 5. LLM 短答與輸出清理
# ---------------------------------------------------------------------------

_META = re.compile(
    r"i (couldn'?t|could not|did not|didn'?t) find|i checked (his|your)|nothing records|no record|"
    r"\[specific|\[careers|建議選項|找不到|沒找到|没找到|這題是|这题是|這一欄|这一栏|我搜了|我沒有|我没有",
    re.I,
)


def _strip_think(s: str) -> str:
    return re.sub(r"<think>.*?</think>", "", s or "", flags=re.S).strip()


def clean_short_answer(ans: str, question: str) -> str:
    ans = _strip_think(ans).replace("**", "")
    lines = [l.strip().strip("\"'「」`") for l in ans.splitlines() if l.strip()]
    if not lines:
        return ""
    first = re.sub(r"^(answer|答案)\s*[:：]\s*", "", lines[0], flags=re.I).strip()
    if _META.search(first):
        return ""
    if _has_cjk(first) and not _has_cjk(question):
        return ""
    return first


def _strip_echoed_question(ans: str, question: str) -> str:
    """本地模型常把題目原樣抄在第一行再開始作答，那一行會跟著填進表單。"""
    q = re.sub(r"\s+", " ", str(question or "")).strip().strip("*:：").rstrip("?？。.").lower()
    if len(q) < 8:
        return ans
    out = list(str(ans or "").splitlines())
    while out:
        line = re.sub(r"\s+", " ", out[0]).strip().strip("*:：").rstrip("?？。.").lower()
        if not line:
            out.pop(0)
            continue
        if line == q or (line.startswith(q) and len(line) <= len(q) + 3):
            out.pop(0)
            continue
        break
    return "\n".join(out).strip()


def clean_open_answer(ans: str, question: str) -> str:
    """長答案：拿掉 Markdown、題目是英文時去掉中文段落、整段是說明文字就回空字串。"""
    ans = _strip_think(ans).replace("**", "")
    ans = _strip_echoed_question(ans, question)
    paras = [p.strip() for p in re.split(r"\n\s*\n", ans) if p.strip()]
    if not _has_cjk(question):
        paras = [p for p in paras if not _has_cjk(p)]
    paras = [p for p in paras if not _META.search(p)]
    return "\n\n".join(paras).strip()


def short_prompt(question: str, job_info: dict | None = None) -> str:
    job = job_info or _job
    name = _candidate_display_name()
    head = f"正在為{name}應徵「{job.get('company', '')} - {job.get('title', '')}」。\n" if job.get("company") else ""
    return (
        f"你是{name}的求職代理人。\n"
        "【候選人背景（標準答案）】：\n"
        f"{facts_block()}\n\n"
        f"{head}"
        f"表單欄位題目：\n「{question}」\n\n"
        f"{ANSWER_RULES}\n"
        "請給出 1~3 個單字或數字的簡明真實答案，直接輸出答案："
    )


def open_prompt(question: str, job_info: dict) -> str:
    job = job_info or _job or {}
    name = _candidate_display_name()
    company = job.get("company") or ""
    title = job.get("title") or ""
    desc = (job.get("description", "") or "")[:1200]
    role_line = f"目前正在為{name}向「{company}」應徵「{title}」。\n" if (company or title) else ""
    desc_block = f"職缺資訊如下：\n{desc}\n\n" if desc else ""
    return (
        f"你是{name}的求職代理人。\n"
        f"{role_line}"
        f"{desc_block}"
        "【候選人背景（標準答案）】：\n"
        f"{facts_block()}\n\n"
        f"{name}在表單中遇到這道題目：\n「{question}」\n\n"
        f"{ANSWER_RULES}\n"
        "- 如果是作文題，寫專業、具體、有說服力的回答；如果其實是短欄位（網址、名稱、日期、選項），只輸出那個值。\n"
        "直接輸出準備填入表單的內文，不要開場白。"
    )


def ask_short_answer(
    question: str,
    job_info: dict | None = None,
    fallback: str = "",
    region: str | None = None,
) -> tuple[str, str]:
    """先查規則，規則沒有才問本地模型（帶事實表）。回傳 (答案, 依據)。"""
    r = rule_text(question, region=region)
    if r:
        return r

    try:
        from vanda_model_bridge import ask_vanda_model
        p = short_prompt(clean_label(question) or question, job_info)
        vanda_ans = clean_short_answer(ask_vanda_model(p), question)
        if vanda_ans:
            return vanda_ans, "Vanda 36L 微調模型擬答（本地 MLX）"
    except Exception as e:
        print(f"    [Vanda 橋接跳過] {e}")

    payload = {
        "model": OLLAMA_MODEL,
        "prompt": short_prompt(clean_label(question) or question, job_info),
        "stream": False,
        "think": False,
        "options": {"temperature": 0.1},
    }
    try:
        req = urllib.request.Request(
            OLLAMA_API_URL,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=30) as res:
            ans = clean_short_answer(json.loads(res.read()).get("response", ""), question)
        if ans:
            return ans, "本地模型擬答（標準答案事實表）"
    except Exception as e:
        print(f"    [短答模型失敗] {e}")
    return fallback, "降級預設值"
