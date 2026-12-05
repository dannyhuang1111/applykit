#!/opt/anaconda3/bin/python3
"""
投遞表單答案的單一事實來源（2026-11-20 加）。

1. load_facts()／facts_block()：從 履歷素材/13-投遞標準答案.md 讀候選人事實，組成給模型看的精簡事實表。
   改標準答案檔就會改到所有 prompt，不再在多個檔案各寫一份。
2. rule_option()／rule_text()：可用規則判斷的題目（可實習期間、全職/兼職、學歷層級、電話國碼、
   親友在職、隱私聲明、社群連結）一律走規則，不交給 LLM。
3. LABEL_JS／GROUP_LABEL_JS／element_label()：用欄位自己的 aria-labelledby、aria-label、
   label[for]、placeholder 找題目，不再抓鄰居的 label。
4. ask_short_answer()／clean_*()：短答 prompt 帶事實表、要求用表單的語言作答，並濾掉模型的說明文字。
"""

import datetime
import json
import re
import urllib.request
from pathlib import Path

# ─── applykit：個人資料一律從使用者的個人檔案讀，不寫在原始碼裡 ───
import shutil as _shutil_ak, sys as _sys_ak
from pathlib import Path as _Path_ak
_sys_ak.path.insert(0, str(_Path_ak(__file__).resolve().parent))
from applykit_profile import facts as _facts_ak, ASK_USER, APPLYKIT_DIR  # noqa: E402,F401
_F = _facts_ak()
_PHONE_NATIONAL = "".join(c for c in _F["手機"] if c.isdigit())[-8:]
_FULL_NAME = f'{_F["First name"]} {_F["Last name"]}'.strip()
# ──────────────────────────────────────────────────────────────


STANDARD_ANSWERS_MD = None  # 事實來源改為 applykit_profile.facts()
OLLAMA_API_URL = "http://localhost:11434/api/generate"
OLLAMA_MODEL = "qwen3:8b"

# 備援值：身分類欄位一律來自使用者的個人檔案，其餘是與人無關的通用預設
_GENERIC_DEFAULTS = {
    "目前薪資 (Current salary)": "0",
    "期望津貼": "Negotiable",
    "到職通知期": "Not applicable (student)",
    "怎麼知道這個職缺": "LinkedIn",
    "有親友在這家公司嗎": "No",
    "性別": "Prefer not to say",
}
_DEFAULTS = {**_GENERIC_DEFAULTS, **{k: v for k, v in _F.items() if v and v != ASK_USER}}
# 證件號碼永不帶值：填表器看到 ASK_USER 必須停下來請使用者本人輸入
_DEFAULTS["證件號碼"] = ASK_USER
_DEFAULT_YEARS = {"Python": "4", "SQL": "1", "資料分析": "3", "機器學習": "3", "Tableau": "2", "Power BI": "0"}

_cache = {"mtime": None, "facts": None}

# 沒有正確選項時不要亂猜（例如學校清單裡沒有 NUS）；resolve_option 收到這個值就回空字串
NO_GUESS = "__NO_GUESS__"

_job = {}


def set_job_context(job_info: dict):
    """記住目前職缺的標題、描述與期間，讓「6 個月」這類題目能依職缺本身的期間判斷。
    外部佇列的 job_info 沒有 duration 時，從 state.json 用 jobId 補。"""
    global _job
    _job = dict(job_info or {})
    if not _job.get("duration") and _job.get("jobId"):
        try:
            st = json.loads((Path(__file__).resolve().parent / "state.json").read_text(encoding="utf-8"))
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


def load_facts() -> dict:
    """解析標準答案檔前面幾節的「- 鍵：值」條目。檔案有改（mtime 變）就重讀。"""
    try:
        mtime = STANDARD_ANSWERS_MD.stat().st_mtime
    except OSError:
        mtime = None
    if _cache["facts"] is not None and _cache["mtime"] == mtime:
        return _cache["facts"]

    kv, years = dict(_DEFAULTS), dict(_DEFAULT_YEARS)
    if mtime is not None:
        section = ""
        for line in STANDARD_ANSWERS_MD.read_text(encoding="utf-8").splitlines():
            if line.startswith("## "):
                section = line[3:].strip()
                continue
            if section.startswith("遇到時回答過的題目"):
                break  # 之後是個別公司的長紀錄，不放進 prompt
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
    facts = {"kv": kv, "years": years}
    _cache.update(mtime=mtime, facts=facts)
    return facts


def availability_window() -> tuple[datetime.date, datetime.date]:
    raw = load_facts()["kv"].get("可實習期間", _DEFAULTS["可實習期間"])
    ds = re.findall(r"\d{4}-\d{2}-\d{2}", raw)
    if len(ds) >= 2:
        return datetime.date.fromisoformat(ds[0]), datetime.date.fromisoformat(ds[1])
    return datetime.date(2027, 1, 11), datetime.date(2027, 6, 30)


def available_months() -> float:
    s, e = availability_window()
    return round((e - s).days / 30.44, 1)


def facts_block() -> str:
    """給模型看的精簡事實表（英文，格式沿用 apply_replay 驗證過 23→34/40 的 FACTS）。"""
    f = load_facts()
    kv, years = f["kv"], f["years"]
    s, e = availability_window()
    phone = kv.get("手機", "")
    local_phone = re.sub(r"^\+65\s*", "", phone).replace(" ", "")
    en = {"資料分析": "data analysis", "機器學習": "machine learning", "產品管理": "product management",
          "專案管理": "project management", "LLM／LangChain／AI Agent": "LLM/LangChain/AI agents"}
    yrs = ", ".join(f"{en.get(k, k)} {v}" for k, v in years.items())
    return "\n".join([
        f"- Name: First {kv['First name']}, Last {kv['Last name']}. Email: {kv['Email']}. "
        f"Phone: {phone} (country code Singapore +65; local number {local_phone}).",
        f"- City: {kv['目前所在城市']}. Nationality: {kv['國籍']}. Not a Singapore citizen or PR. "
        f"Work pass: {kv['在新加坡的工作許可身分']}; "
        f"legally authorised for this internship (credit-bearing).",
        f"- School: {kv['目前學校']}, {kv['學位']} (postgraduate / Master's), "
        f"enrolled {kv['入學']}, expected graduation {kv['預計畢業']}.",
        f"- Previous degree: {kv['大學']}, GPA {kv['大學 GPA']}.",
        f"- Internship availability: full-time, 5 days/week, {s:%d/%m/%Y} to {e:%d/%m/%Y} only "
        f"(about {available_months()} months; NOT available outside this window; cannot do more than 6 months; "
        f"cannot start immediately).",
        f"- Expected allowance: {kv['期望津貼']}; if numbers only: {kv['期望津貼（表單只收數字時，SGD／月）']} (SGD/month). "
        f"Notice period: {kv['到職通知期']}.",
        f"- Years of experience: {yrs}. Skills not listed: 0.",
        f"- Languages: Mandarin {kv['Mandarin']}, English {kv['English']}. "
        f"Heard about the job: {kv['怎麼知道這個職缺']}. Never worked for this company. "
        f"Friends/family working there: {kv['有親友在這家公司嗎']}.",
        f"- LinkedIn: {kv['LinkedIn 個人檔案網址']}. Other social profiles (Facebook, X/Twitter, Instagram, GitHub, "
        f"portfolio, website): N/A. Referrer / recruitment agency: N/A. Gender/race/disability: {kv['性別']}.",
        "- Privacy notices / acknowledgements: Yes (acknowledged).",
    ])


ANSWER_RULES = (
    "作答規則：\n"
    "- 用表單題目的語言作答：英文題目用英文答，中文題目用中文答。\n"
    "- 只輸出要填進欄位的值。不要解釋、不要說找不到資料、不要加註解或 Markdown。\n"
    "- 是非題只答 Yes 或 No（中文題答 是 或 否）。\n"
    "- 事實表沒有的人名、護照號碼、推薦人一律填 N/A，不要編造。"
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


# 單一欄位：先看欄位本身的 aria-labelledby、aria-label、label[for]、包住它的 label，
# 再看 placeholder／title，最後才往上找「只包含這一個欄位」的容器裡的標題，絕不跨到鄰居欄位。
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

# 單選題組：fieldset legend → radiogroup 的 aria 標籤 → 只包含同一組 radio 的最近容器裡、不是選項文字的第一行。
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
# 3. 規則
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
    # 沒寫年份的月份沿用後面最近的年份（from Jan to May 2027）
    nxt = None
    for item in reversed(out):
        if item[0] is not None:
            nxt = item[0]
        elif nxt is not None:
            item[0] = nxt
    return [tuple(x) for x in out]


def _default_year(month: int) -> int:
    s, _ = availability_window()
    return s.year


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
    s, e = availability_window()
    return (s.year, s.month) <= start and end <= (e.year, e.month)


def _job_window_inside() -> bool:
    """職缺標題或描述本身寫的期間（例如 Jan till Jun 2027）是否落在可實習期間內。"""
    for txt in (_job.get("duration", ""), _job.get("title", ""), (_job.get("description", "") or "")[:1500]):
        w = _window_from_text(txt or "")
        if w and _within_availability(*w):
            return True
    return False


def availability_answer(q: str):
    """可實習期間類是非題，回傳 'Yes'／'No'／None（不是這類題目）。"""
    ql = q.lower()
    if re.search(r"\b(immediately|immediate start|right away|asap|as soon as possible|urgent(ly)?)\b", ql) and \
            re.search(r"\b(start|join|available|begin|commence)\b", ql):
        return "No"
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

    # 時長題：at least / more than / minimum N months
    dm = re.search(r"(\d+(?:\.\d+)?)\s*(?:-|–|to)?\s*(\d+(?:\.\d+)?)?\s*-?\s*months?", ql) or \
        re.search(r"\b(six|five|four|three|twelve)\b[\s-]*(?:)?months?", ql)
    if dm and re.search(r"avail|commit|intern|duration|work|period", ql):
        words = {"three": 3, "four": 4, "five": 5, "six": 6, "twelve": 12}
        g1 = dm.group(1)
        need = float(words.get(g1, g1) if g1 in words else g1)
        strict = bool(re.search(r"more than|over|longer than|exceed|beyond", ql))
        have = available_months()
        if strict:
            return "Yes" if have > need else "No"
        if need <= have:
            return "Yes"
        ms = _month_mentions(q)
        if len(ms) == 1 and need <= 6:
            # 「6-month internship from Jan 2027」＝ Jan–Jun 2027，用起始月加時長判斷（比照標準答案第 163 條）
            y, m = ms[0]
            y = y or _default_year(m)
            end_m = m + int(round(need)) - 1
            end = (y + (end_m - 1) // 12, (end_m - 1) % 12 + 1)
            return "Yes" if _within_availability((y, m), end) else "No"
        if need <= 6 and _job_window_inside():
            return "Yes"  # 職缺自己的期間就是 1–6 月（標準答案第 163 條）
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
    return _find_opt(opts, r"^\W*(yes|true|是|有)\b", r"^\W*(i (agree|consent|confirm|accept|acknowledge)|agree|accept|confirm|acknowledged?)\b")


def _no(opts):
    return _find_opt(opts, r"^\W*(no|false|否|沒有|无|不|不是|未曾|不曾)\b", exclude=r"^\W*no[nt]\w")


def _yes(opts):
    return _find_opt(opts, r"^\W*(yes|true|是|是的|有|曾)\b")


_PRIVACY = re.compile(r"privacy|personal data|pdpa|data protection|acknowledg|terms and conditions|terms of use|"
                      r"i (confirm|declare|certify) that|have read|consent to the (collection|use|processing)", re.I)
_PRIVACY_EXCLUDE = re.compile(r"marketing|whatsapp|newsletter|talent (community|pool)|future (job|opportunit|role)|sms|"
                              r"\bai\b|artificial intelligence|automated decision|without (the )?(use|help|assistance)", re.I)
_FRIEND = re.compile(r"\b(friends?|family|relatives?|related to|personal relationship|know (any|some)one)\b", re.I)
_PHONE_CODE = re.compile(r"(country|phone|dial(l?ing)?|calling|area)\s*code|國碼|区号|區碼", re.I)
_SOCIAL = re.compile(r"facebook|twitter|\bx\s*\(|instagram|tiktok|github|portfolio|personal (web)?site|^\W*website\W*$|blog|social media (profile|link|url)", re.I)
_REFERRAL = re.compile(r"referr(er|ed|al)|recruitment agency|agency name|employee referral", re.I)
_EDU_OPTS = re.compile(r"diploma|undergrad|postgrad|post-graduate|bachelor|master|phd|doctor", re.I)


def rule_option(q: str, opts: list[str]):
    """選擇題規則。回傳選項文字、NO_GUESS（沒有正確選項，不要亂選），或 None（交給原本的邏輯）。"""
    q = clean_label(q)
    ql = q.lower()
    opts = [o.strip() for o in opts if o and o.strip()]
    if not opts:
        return None
    opts_l = " | ".join(o.lower() for o in opts)

    # 電話國碼
    if _PHONE_CODE.search(ql) or (re.search(r"\b(phone|mobile|country)\b", ql) and re.search(r"\(\+\d+\)", opts_l)):
        hit = _find_opt(opts, r"singapore.*\+\s*65|\+\s*65\b.*singapore", r"\+\s*65\b", r"\bsingapore\b")
        return hit or NO_GUESS

    # 全職／兼職
    if re.search(r"full[\s-]?time", opts_l) and re.search(r"part[\s-]?time", opts_l):
        return _find_opt(opts, r"full[\s-]?time", exclude=r"part[\s-]?time|less than") or NO_GUESS

    # 學歷層級（Diploma / Undergraduate / Postgraduate、Bachelor / Master）
    if sum(bool(re.search(p, opts_l)) for p in [r"diploma", r"undergrad|bachelor", r"postgrad|post-graduate|master"]) >= 2 \
            and not re.search(r"school|university|institution|college|major|field", ql):
        if re.search(r"highest (completed|attained|obtained)|completed (degree|qualification)|already (have|hold|completed)", ql):
            return _find_opt(opts, r"bachelor|undergrad|\bdegree\b", exclude=r"master|post") or NO_GUESS
        return _find_opt(opts, r"post-?graduate|post graduate", r"master", r"\bgraduate\b") or NO_GUESS

    yes, no = _yes(opts), _no(opts)

    # 親友在該公司任職
    if _FRIEND.search(ql) and "family name" not in ql and no:
        return no

    # 利益衝突、親友、曾應徵、曾任職、解僱、推薦等（一律 No / 不 / 否）
    if any(k in ql for k in ["曾應徵", "曾被解僱", "被要求辭去", "員工推薦", "美光員工", "親友", "推薦人", "以前任職", "先前受僱", "以前在", "工作過", "曾任職", "先前工作", "前僱主", "曾受僱",
                             "previously applied", "previously worked", "former employee", "prior employment", "worked for", "employed by", "referred by", "employee referral", "dismissed", "terminated",
                             "disciplinary", "conflict of interest", "convicted", "relative"]) and no:
        return no

    # 技能評估：上次使用技能時間（優先選最近／1年內／目前使用）
    if any(k in ql for k in ["上次使用此技能", "上次使用", "last used", "when did you last use", "most recent use"]):
        hit = _find_opt(opts, r"過去\s*1\s*年|past\s*1\s*year|within\s*1\s*year|目前仍在|currently|0-1|recent", r"1\s*年|1\s*year|1-2")
        return hit or (opts[0] if opts else None)

    # 工作簽證 / sponsorship (學生簽已具實習資格，不需公司 sponsorship)
    if any(k in ql for k in ["require sponsorship", "require a visa", "require immigration", "need sponsorship", "visa sponsorship"]) and no:
        return no

    # 正在讀學士？（他已畢業，現在讀碩士）
    if re.search(r"pursuing (a |an )?(bachelor|undergraduate)", ql) and not re.search(r"master|postgrad", ql) and no:
        return no

    # 可實習期間／時長／立即到職
    if yes and no:
        av = availability_answer(q)
        if av == "Yes":
            return yes
        if av == "No":
            return no

    # 隱私聲明／已閱讀確認
    if _PRIVACY.search(ql) and not _PRIVACY_EXCLUDE.search(ql):
        hit = _find_opt(opts, r"^\W*(yes|i consent|i agree|i confirm|i acknowledge|agree|accept|confirm|acknowledged?|i have read|understood)\b|^\W*是",
                        exclude=r"^\W*(no|not|don'?t|do not|disagree|decline)\b")
        if hit:
            return hit

    # 學校清單：只接受 NUS／NCKU／Other，清單裡沒有就不要選
    if re.search(r"\b(school|university|institution|college)\b|學校|大學", ql) and not re.search(r"location|country|city|year|type", ql):
        if len(opts) >= 3:
            return (_find_opt(opts, r"national university of singapore|\bnus\b")
                    or _find_opt(opts, r"cheng kung|\bncku\b")
                    or _find_opt(opts, r"^\W*others?\b|\bother\b")
                    or NO_GUESS)

    # 來源
    if re.search(r"how did you (hear|learn|find|know)|where did you (hear|find|see)|source", ql):
        hit = _find_opt(opts, r"linkedin")
        if hit:
            return hit
    return None


def rule_text(q: str):
    """文字欄位規則。回傳 (值, 依據) 或 None。"""
    q = clean_label(q)
    ql = q.lower()
    if not ql:
        return None

    # 姓名規則 (Title Case，防止大寫與顛倒)
    if any(k in ql for k in ["given name", "first name", "given name(s)"]) or ("western script" in ql and "given" in ql):
        return _F["First name"], "個人檔案(Given Name)"
    if any(k in ql for k in ["family name", "last name", "surname", "family name(s)"]) or ("western script" in ql and "family" in ql):
        return _F["Last name"], "個人檔案(Family Name)"
    if any(k in ql for k in ["full name", "legal name", "name as per nric", "name as per fin", "name as per passport", "姓名", "全名"]) and not _REFERRAL.search(ql):
        return _FULL_NAME, "個人檔案(Full Name)"

    # 目前薪資規則 (Current Salary 統一填 0)
    if any(k in ql for k in ["current salary", "current gross salary", "present salary", "last drawn salary", "last drawn", "current compensation", "current pay", "current remuneration", "目前薪資", "現職薪資", "目前待遇"]) or ("current" in ql and any(k in ql for k in ["salary", "compensation", "remuneration", "pay", "allowance"])):
        return "0", "標準事實庫(Current Salary: 0)"

    # 求職來源規則 (How Did You Hear About Us / Source)
    if any(k in ql for k in ["how did you hear", "hear about us", "source", "從何得知", "得知", "渠道"]):
        return "LinkedIn", "標準事實庫(求職來源)"

    # 證件號碼／FIN 規則：這個工具不代填證件號，一律回 ASK_USER，
    # 由填表器停在該頁並通知使用者本人輸入。
    if not _REFERRAL.search(ql) and not any(ex in ql for ex in [
        "passport", "護照", "student id", "matric", "employee id", "job id",
        "tax", "bank", "apple id", "user id", "name as per", "as per nric", "as per fin",
    ]):
        if any(k in ql for k in [
            "nric", "fin number", "fin no", "unique identification number",
            "identification number", "identity number", "national id", "government id",
            "證件號碼", "证件号码", "唯一識別號碼", "唯一识别号码", "居留證號碼", "身分證字號",
        ]) or re.search(r"\bfin\b", ql):
            return ASK_USER, "需使用者本人輸入（證件號碼）"

    # 地址規則
    if any(k in ql for k in ["address line 1", "street address", "street", "address 1", "residential address", "home address"]) or ql in ["address", "地址", "居住地址"]:
        return _F["地址"], "個人檔案(Address)"
    if any(k in ql for k in ["postal code", "zip code", "postcode", "postal", "zip", "郵遞區號"]):
        return _F["郵遞區號"], "個人檔案(Postal Code)"

    # 技能描述 (針對技能評估開放問答)
    if any(k in ql for k in ["描述您在職業生涯中如何使用此技能", "如何使用此技能", "how you used this skill", "how have you used this skill", "describe how you"]):
        return (f'Applied this skill extensively in {_F["學位"]} coursework at '
                f'{_F["目前學校"]} and in quantitative analytics projects involving '
                f'statistical hypothesis testing, A/B evaluation and predictive modelling.'), "個人檔案(技能應用說明)"

    if _SOCIAL.search(ql) and "linkedin" not in ql:
        return "N/A", "標準答案：除 LinkedIn 外無社群連結"
    if _REFERRAL.search(ql):
        return "N/A", "標準答案：無推薦人／仲介"
    if _PHONE_CODE.search(ql):
        return "+65", "標準答案：國碼 Singapore +65"
    is_question = "?" in q or re.match(r"\s*(are|do|did|have|has|will|would|can|could|is|i am|i confirm)\b", ql)
    av = availability_answer(q) if is_question else None
    if not av and re.search(r"part[\s-]?time or full[\s-]?time|full[\s-]?time or part[\s-]?time", ql):
        return "Full-time", "標準答案：全職實習"
    if re.search(r"diploma\s*/\s*undergraduate|undergraduate\s*/\s*postgraduate", ql):
        return "Postgraduate", "標準答案：NUS 碩士在讀"
    if is_question:
        if _FRIEND.search(ql) and "family name" not in ql:
            return "No", "標準答案：無親友在該公司"
        if av:
            s, e = availability_window()
            if re.search(r"share|specify|indicate|state|provide|when|dates?\b|period", ql):
                av = f"{av} - available full-time (5 days/week) {s:%d %b %Y} to {e:%d %b %Y}"
            return av, f"標準答案：可實習 {s} ～ {e}"
        if _PRIVACY.search(ql) and not _PRIVACY_EXCLUDE.search(ql):
            return "Yes", "隱私聲明確認"
    m = re.search(r"how many years.*\b(?:with|in|of|using)\s+([a-z0-9+#./ ]+?)\s*\??\*?$", ql)
    if m:
        skill = m.group(1).strip().lower()
        for k, v in load_facts()["years"].items():
            if k.lower() == skill or k.lower().replace(" ", "") == skill.replace(" ", ""):
                return v, f"標準答案年資表：{k} {v}"
    return None


# ---------------------------------------------------------------------------
# 4. LLM 短答與輸出清理
# ---------------------------------------------------------------------------

_META = re.compile(r"i (couldn'?t|could not|did not|didn'?t) find|i checked (his|your)|nothing records|no record|"
                   r"\[specific|\[careers|建議選項|找不到|沒找到|没找到|這題是|这题是|這一欄|这一栏|我搜了|我沒有|我没有", re.I)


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


def clean_open_answer(ans: str, question: str) -> str:
    """長答案：拿掉 Markdown、題目是英文時去掉中文段落、整段是說明文字就回空字串。"""
    ans = _strip_think(ans).replace("**", "")
    paras = [p.strip() for p in re.split(r"\n\s*\n", ans) if p.strip()]
    if not _has_cjk(question):
        paras = [p for p in paras if not _has_cjk(p)]
    paras = [p for p in paras if not _META.search(p)]
    return "\n\n".join(paras).strip()


def short_prompt(question: str, job_info: dict | None = None) -> str:
    job = job_info or _job
    head = f"正在為他應徵「{job.get('company', '')} - {job.get('title', '')}」。\n" if job.get("company") else ""
    return (
        "你是黃任謙 (HUANG JEN-CHIEN) 的求職代理人。\n"
        "【候選人背景（標準答案）】：\n"
        f"{facts_block()}\n\n"
        f"{head}"
        f"表單欄位題目：\n「{question}」\n\n"
        f"{ANSWER_RULES}\n"
        "請給出 1~3 個單字或數字的簡明真實答案，直接輸出答案："
    )


def open_prompt(question: str, job_info: dict) -> str:
    return (
        "你是黃任謙 (HUANG JEN-CHIEN) 的求職代理人。\n"
        f"目前正在為他向「{job_info.get('company')}」應徵「{job_info.get('title')}」。\n"
        f"職缺資訊如下：\n{(job_info.get('description', '') or '')[:1200]}\n\n"
        "【候選人背景（標準答案）】：\n"
        f"{facts_block()}\n"
        "- 經歷：Yotron 企業自動化、Campus Crews 全端與資料庫專案、500 萬筆發票大數據分析與意圖預測模型。\n\n"
        f"他在表單中遇到這道題目：\n「{question}」\n\n"
        f"{ANSWER_RULES}\n"
        "- 如果是作文題，寫專業、具體、有說服力的回答；如果其實是短欄位（網址、名稱、日期、選項），只輸出那個值。\n"
        "直接輸出準備填入表單的內文，不要開場白。"
    )


def ask_short_answer(question: str, job_info: dict | None = None, fallback: str = "") -> tuple[str, str]:
    """先查規則，規則沒有才問本地模型（帶事實表）。回傳 (答案, 依據)。"""
    r = rule_text(question)
    if r:
        return r

    # 優先嘗試 Vanda A40 全層微調 LoRA 模型 (Apple Silicon MLX 4-bit)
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
        req = urllib.request.Request(OLLAMA_API_URL, data=json.dumps(payload).encode("utf-8"),
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as res:
            ans = clean_short_answer(json.loads(res.read()).get("response", ""), question)
        if ans:
            return ans, "本地模型擬答（標準答案事實表）"
    except Exception as e:
        print(f"    [短答模型失敗] {e}")
    return fallback, "降級預設值"
