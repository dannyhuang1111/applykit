#!/usr/bin/env python3
"""個人檔案載入層 —— 取代 answer_facts.py 裡寫死的 _DEFAULTS 與 secret_config.py。

管線只跟這支說話，不再認識任何特定使用者：

    from profile import facts, get_profile, gmail_credentials, ASK_USER

    f = facts()                     # 表單欄位 -> 答案，給填表器與 prompt 用
    p = get_profile()               # 原始 dict
    addr, pw = gmail_credentials()  # 密碼來自鑰匙圈，不經過設定檔

遇到 ASK_USER 這個值，填表器必須停下來、通知使用者本人輸入，絕不自己填。
"""
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import secrets_store  # noqa: E402

try:
    import yaml
except ImportError:
    sys.exit("需要 pyyaml：pip install pyyaml")

#: 這個工具的資料目錄：設定檔、瀏覽器工作階段、投遞狀態都在這裡
APPLYKIT_DIR = Path(os.environ.get("APPLYKIT_DIR") or (Path.home() / ".applykit"))
PROFILE_PATH = Path(os.environ.get("APPLYKIT_PROFILE") or (APPLYKIT_DIR / "profile.yaml"))

#: 必須由使用者本人在瀏覽器裡輸入的欄位，工具永不代填
ASK_USER = "__ASK_USER__"

_cache = None


class ProfileError(RuntimeError):
    pass


def get_profile(reload=False) -> dict:
    global _cache
    if _cache is not None and not reload:
        return _cache
    if not PROFILE_PATH.exists():
        raise ProfileError(f"找不到 {PROFILE_PATH}，請先跑 python3 setup.py")
    data = yaml.safe_load(PROFILE_PATH.read_text(encoding="utf-8")) or {}
    missing = [k for k in ("identity", "work_authorization", "education", "documents") if not data.get(k)]
    if missing:
        raise ProfileError(f"{PROFILE_PATH} 缺少區段：{'、'.join(missing)}；請重跑 setup.py")
    _cache = data
    return data


def _g(section, key, default=""):
    return str((get_profile().get(section) or {}).get(key) or default or "").strip()


def _b(section, key):
    return bool((get_profile().get(section) or {}).get(key))


def facts() -> dict:
    """表單題目 -> 答案。鍵沿用舊版 answer_facts 的命名，管線不用改。"""
    p = get_profile()
    av = p.get("availability") or {}
    start, end = _g("availability", "internship_start"), _g("availability", "internship_end")
    comp = p.get("compensation") or {}
    monthly = str(comp.get("expected_monthly") or "").strip()

    return {
        "First name": _g("identity", "first_name"),
        "Last name": _g("identity", "last_name"),
        "Preferred name": _g("identity", "preferred_name") or _g("identity", "first_name"),
        "Email": _g("identity", "email"),
        "手機": _g("identity", "phone"),
        "電話國碼": "+" + _g("identity", "phone").lstrip("+").split()[0] if _g("identity", "phone") else "",
        "目前所在城市": _g("location", "city"),
        "地址": _g("location", "address"),
        "郵遞區號": _g("location", "postal_code"),
        "國家": _g("location", "country"),
        "國籍": _g("identity", "nationality"),
        "LinkedIn 個人檔案網址": _g("identity", "linkedin_url"),

        # 這一欄永遠不是真值。填表器看到就要停。
        "證件號碼": ASK_USER,

        "目前學校": _g("education", "current_school"),
        "學位": _g("education", "degree"),
        "入學": _g("education", "enrolment"),
        "預計畢業": _g("education", "expected_graduation"),
        "大學": (f'{_g("education", "previous_school")}，{_g("education", "previous_degree")}'
               if _g("education", "previous_school") else ""),
        # 表單常把「前一個學校」和「前一個學位」分成兩欄問，合併字串填不進去。
        "前一學校": _g("education", "previous_school"),
        "前一學位": _g("education", "previous_degree"),
        "GPA": _g("education", "gpa"),

        # 開放式問答唯一的素材來源。空的話本地模型就只能編，見 README。
        "經歷摘要": _g("experience", "summary"),
        "專案": _g("experience", "projects"),
        "技能": ", ".join((get_profile().get("experience") or {}).get("skills") or [])
                if isinstance((get_profile().get("experience") or {}).get("skills"), list)
                else _g("experience", "skills"),

        "工作許可身分": _g("work_authorization", "status"),
        "需要雇主協辦工作許可": "Yes" if _b("work_authorization", "needs_sponsorship") else "No",
        "可否無需協辦即工作": "Yes" if _b("work_authorization", "can_work_without_sponsorship") else "No",
        "通知期（天）": str((p.get("work_authorization") or {}).get("notice_period_days") or 0),

        "可實習期間": f"{start} ～ {end}" if start and end else "",
        "最早可開始": start,
        "最晚需結束": end,
        "全職或兼職": _g("availability", "full_time_or_part_time", "Full-time"),
        "每週天數": str(av.get("days_per_week") or 5),
        "學分實習": "Yes" if _b("availability", "credit_bearing") else "No",

        "期望月薪": f'{monthly} {comp.get("currency") or ""}'.strip() if monthly else "Negotiable",
        "期望月薪數字": monthly,
        "幣別": str(comp.get("currency") or "").strip(),
        "履歷檔案": os.path.expanduser(_g("documents", "resume")),
        "成績單檔案": os.path.expanduser(_g("documents", "transcript")),
    }


def facts_block() -> str:
    """給 LLM 看的精簡事實表。證件號那一欄刻意不出現在 prompt 裡。"""
    lines = []
    for k, v in facts().items():
        if not v or v == ASK_USER or k.endswith("檔案"):
            continue
        lines.append(f"- {k}：{v}")
    return "\n".join(lines)


def gmail_credentials():
    """(信箱, 應用程式密碼)。密碼只從鑰匙圈讀，沒有就回 None。"""
    addr = _g("identity", "email")
    try:
        pw = secrets_store.get("gmail_app_password")
    except secrets_store.SecretError:
        pw = None
    return addr, pw


def search_config() -> dict:
    s = get_profile().get("search") or {}
    return {
        "keywords": list(s.get("keywords") or []),
        "locations": list(s.get("locations") or []),
        "exclude_companies": list(s.get("exclude_companies") or []),
        "min_fit": int(s.get("min_fit") or 4),
        "daily_limit": int(s.get("daily_limit") or 20),
        "prefer_external_ats": bool((get_profile().get("channels") or {}).get("prefer_external_ats", True)),
    }


def region(profile: dict | None = None) -> str:
    """回傳使用者選擇的地區代碼（小寫），未設定時回 '_default'。"""
    p = profile if profile is not None else get_profile()
    val = str(p.get("region") or "").strip().lower()
    return val or "_default"


def answering_config(profile: dict | None = None) -> dict:
    """開放式問答後端設定：providers 順序與 Ollama 連線參數。"""
    p = profile if profile is not None else get_profile()
    ans = p.get("answering") or {}
    providers = ans.get("providers")
    if not isinstance(providers, list) or not providers:
        providers = ["ollama", "rules_only"]
    return {
        "providers": [str(x).strip() for x in providers if str(x).strip()],
        "ollama_model": str(ans.get("ollama_model") or "qwen3:8b").strip(),
        "ollama_url": str(ans.get("ollama_url") or "http://localhost:11434/api/generate").strip(),
    }


# 公司名的後綴雜訊。排除清單寫「Sea Limited」而職缺上的公司名是「Sea」時，
# 單向子字串比對（ex in company）擋不住——真實巡查時 Sea 的職缺就這樣進了待投清單。
_COMPANY_NOISE = {
    "limited", "ltd", "inc", "incorporated", "llc", "plc", "pte", "co", "corp",
    "corporation", "company", "group", "holdings", "holding", "international",
    "gmbh", "bv", "nv", "ag", "sa", "sas", "ab", "oy", "as", "kk", "srl", "spa",
    "股份有限公司", "有限公司", "公司", "集團", "集团",
}


def _company_tokens(name: str) -> list[str]:
    """把公司名正規化成比對用的詞序列：小寫、去標點、去掉法人後練。"""
    cleaned = re.sub(r"[^\w\s]+", " ", str(name or "").lower())
    return [t for t in cleaned.split() if t and t not in _COMPANY_NOISE]


def _tokens_prefix(haystack: list[str], needle: list[str]) -> bool:
    """needle 是否是 haystack 開頭的完整詞序列。

    定在開頭而不是任意位置，是因為公司名幾乎都是品牌在前：
    「Shopee Singapore」要擋，「Deep Sea Logistics」不該被「Sea」誤擋。
    """
    return bool(needle) and len(needle) <= len(haystack) and haystack[:len(needle)] == needle


def is_excluded_company(company: str, exclude_companies) -> bool:
    """公司是否在排除清單上。兩邊都正規化，而且雙向比對。

    雙向是必要的：清單寫「Sea Limited」要擋住叫「Sea」的職缺，
    清單寫「Shopee」也要擋住「Shopee Singapore Pte Ltd」。
    比對以完整詞為單位，所以「Sea」不會誤擋「Seagate」。
    """
    comp = _company_tokens(company)
    if not comp:
        return False
    for ex in exclude_companies or []:
        ex_t = _company_tokens(ex)
        if not ex_t:
            continue
        if _tokens_prefix(comp, ex_t) or _tokens_prefix(ex_t, comp):
            return True
    return False


def webhook_url() -> str:
    """選配通知 webhook URL；未設定或 profile 尚未建立時回空字串。"""
    env_url = os.environ.get("APPLYKIT_WEBHOOK_URL", "").strip()
    if env_url:
        return env_url
    try:
        return str((get_profile().get("notifications") or {}).get("webhook_url") or "").strip()
    except Exception:
        return ""


if __name__ == "__main__":
    import json
    f = facts()
    print("—— 事實表（給填表器） ——")
    for k, v in f.items():
        print(f"  {k}: {'<停下來問使用者>' if v == ASK_USER else (v or '(空)')}")
    print("\n—— 搜尋設定 ——")
    print(json.dumps(search_config(), ensure_ascii=False, indent=2))
    addr, pw = gmail_credentials()
    print(f"\nGmail：{addr}，應用程式密碼：{'已存' if pw else '沒有'}")
