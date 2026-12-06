#!/usr/bin/env python3
"""個人檔案的欄位定義與驗證規則 —— 終端機問答與網頁表單共用的唯一來源。

setup.py 與 ui.py 都從這裡長出來。欄位加在這裡，兩邊會同時出現；
只改一邊會漂移，而漂移出來的 bug 很難被看見（doctor 當初漏掉
search.keywords 就是這樣：必填檢查全綠，scan 卻一筆都抓不到）。

證件號碼（NRIC／FIN／護照號）不在這張表上，也永遠不會加進來。
那是刻意的邊界，不是還沒做：見 README「這個工具不做的四件事」。
"""
import os
import re
from pathlib import Path

# 像新加坡 NRIC／FIN 的字串。寫檔前拿這個擋，避免使用者把證件號填進別的欄位。
ID_PATTERN = re.compile(r"\b[STFGM]\d{7}[A-Z]\b", re.I)

MAX_RESUME_BYTES = 5e6


# ---------- 驗證器 ----------
# 每個都回傳 None（通過）或一句話的錯誤訊息。

def v_text(s):
    return None


def v_email(s):
    return None if re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", s) else "信箱格式不對"


def v_phone(s):
    return None if s.startswith("+") and len(re.sub(r"\D", "", s)) >= 8 else "要含國碼，例：+65 9123 4567"  # pii-gate: allow


def v_ym(s):
    return None if re.fullmatch(r"\d{4}-\d{2}", s) else "格式是 YYYY-MM"


def v_ymd(s):
    return None if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s) else "格式是 YYYY-MM-DD"


def v_file(s):
    p = Path(os.path.expanduser(s))
    if not p.is_file():
        return f"找不到檔案：{p}"
    if p.stat().st_size > MAX_RESUME_BYTES:
        return "超過 5MB，有些 ATS 會拒收，請先壓縮"
    return None


def v_daily_limit(s):
    return None if str(s).isdigit() and 1 <= int(s) <= 50 else "請填 1 到 50"


def v_choice(opts):
    def f(s):
        return None if s in opts else "請填：" + " / ".join(opts)
    return f


VALIDATORS = {
    "text": v_text,
    "longtext": v_text,
    "email": v_email,
    "phone": v_phone,
    "ym": v_ym,
    "ymd": v_ymd,
    "file": v_file,
    "int": v_daily_limit,
    "csv": v_text,
    "bool": v_choice(["yes", "no"]),
}


class Field:
    """一個欄位。kind 決定驗證規則、終端機怎麼問、網頁畫成什麼元件。"""

    __slots__ = ("section", "key", "label", "kind", "required", "hint", "choices", "default")

    def __init__(self, section, key, label, kind="text", required=False,
                 hint="", choices=(), default=""):
        self.section = section
        self.key = key
        self.label = label
        self.kind = kind
        self.required = required
        self.hint = hint
        self.choices = tuple(choices)
        self.default = default

    @property
    def path(self):
        return f"{self.section}.{self.key}"

    def validator(self):
        if self.choices:
            return v_choice(list(self.choices))
        return VALIDATORS.get(self.kind, v_text)

    def validate(self, value):
        """空值的必填檢查在這裡，其餘交給 kind 的驗證器。選填留空一律通過。"""
        if self.kind == "csv":
            items = value if isinstance(value, list) else [
                x.strip() for x in str(value or "").split(",") if x.strip()]
            if self.required and not items:
                return "這是必填的"
            return None
        s = str(value if value is not None else "").strip()
        if not s:
            return "這是必填的" if self.required else None
        return self.validator()(s)

    def to_json(self):
        return {
            "section": self.section, "key": self.key, "path": self.path,
            "label": self.label, "kind": self.kind, "required": self.required,
            "hint": self.hint, "choices": list(self.choices), "default": self.default,
        }


class Section:
    __slots__ = ("key", "title", "note", "fields")

    def __init__(self, key, title, note, fields):
        self.key = key
        self.title = title
        self.note = note
        self.fields = fields

    def to_json(self):
        return {"key": self.key, "title": self.title, "note": self.note,
                "fields": [f.to_json() for f in self.fields]}


SECTIONS = [
    Section("identity", "身分", "", [
        Field("identity", "first_name", "護照上的名", required=True),
        Field("identity", "last_name", "護照上的姓", required=True),
        Field("identity", "preferred_name", "慣用名",
              hint="選填。表單問 Preferred name 時用。"),
        Field("identity", "email", "收求職信的信箱", kind="email", required=True,
              hint="強烈建議跟日常信箱分開：這個信箱會被工具讀取來追蹤回信。"),
        Field("identity", "phone", "手機（含國碼）", kind="phone", required=True),
        Field("identity", "nationality", "國籍", required=True),
        Field("identity", "linkedin_url", "LinkedIn 個人檔案網址"),
    ]),
    Section("location", "居住地", "", [
        Field("location", "city", "目前居住城市", required=True),
        Field("location", "address", "街道地址", hint="多數 ATS 必填。"),
        Field("location", "postal_code", "郵遞區號"),
        Field("location", "country", "國家", required=True),
    ]),
    Section("work_authorization", "工作許可",
            "這組是最常被用來篩掉人的題目。答錯比答「需要協辦」更糟——"
            "對方事後發現，等於你在申請表上說了假話。", [
                Field("work_authorization", "status", "你在目標國家的身分", required=True,
                      hint=(
                          "依目標地區填寫實際身分（勿填證件號碼）。"
                          "SG：Student Pass / Employment Pass / SC / PR；"
                          "TW：台灣國民 / 永久居留證 (APRC) / 就業金卡 / 工作許可 (ARC)；"
                          "US：US Citizen / Green Card / F-1 OPT / H-1B；"
                          "UK：British Citizen / ILR / Graduate Visa / Skilled Worker；"
                          "EU：EU Citizen / EU Blue Card / National Work Permit"
                      )),
                Field("work_authorization", "needs_sponsorship",
                      "需要雇主幫你辦工作許可嗎？", kind="bool", required=True),
            ]),
    Section("education", "學歷", "", [
        Field("education", "current_school", "目前學校", required=True),
        Field("education", "degree", "學位與主修", required=True),
        Field("education", "enrolment", "入學年月", kind="ym"),
        Field("education", "expected_graduation", "預計畢業", kind="ym", required=True),
        Field("education", "previous_school", "前一個學校"),
        Field("education", "previous_degree", "前一個學位"),
        Field("education", "gpa", "GPA",
              hint="照成績單原樣寫，例 3.54 / 4.3。不要換算，不要四捨五入。"),
    ]),
    Section("availability", "可實習期間", "", [
        Field("availability", "internship_start", "最早可開始", kind="ymd", required=True),
        Field("availability", "internship_end", "最晚需結束", kind="ymd", required=True),
        Field("availability", "full_time_or_part_time", "全職或兼職實習",
              required=True, choices=("Full-time", "Part-time"), default="Full-time"),
        Field("availability", "credit_bearing", "這個實習要學校認列學分嗎？",
              kind="bool", required=True),
    ]),
    Section("experience", "經歷與技能",
            "開放式問答（為什麼想來、描述一個你做過的專案）只會用這一段的內容。"
            "留空的話，本地模型手上沒有任何素材，答出來的東西會是編的——"
            "填表時那會變成你在申請表上寫了沒做過的事。", [
                Field("experience", "summary", "一段話講你是誰、做過什麼",
                      kind="longtext", required=True,
                      hint="三到五句。用過的工具、處理過的資料、做出來的東西，具體一點。"),
                Field("experience", "projects", "兩三個具體專案或作業",
                      kind="longtext",
                      hint="一行一個。做了什麼、用什麼做、結果是什麼。"),
                Field("experience", "skills", "技能", kind="csv",
                      hint="逗號分隔。例：Python, SQL, pandas, scikit-learn"),
            ]),
    Section("documents", "文件", "", [
        Field("documents", "resume", "履歷 PDF 的絕對路徑", kind="file", required=True),
        Field("documents", "transcript", "成績單 PDF 的絕對路徑", kind="file"),
    ]),
    Section("search", "搜尋條件", "", [
        Field("search", "keywords", "要巡查的關鍵字", kind="csv", required=True,
              hint="逗號分隔。例：data analyst intern, business analyst intern"),
        Field("search", "locations", "地區", kind="csv", required=True,
              hint="逗號分隔。例：Singapore"),
        Field("search", "exclude_companies", "不想投的公司", kind="csv",
              hint="逗號分隔，選填。支援部分比對。"),
        Field("search", "daily_limit", "一天最多投幾筆", kind="int",
              required=True, default="20"),
    ]),
]

FIELDS = [f for s in SECTIONS for f in s.fields]
BOOL_PAIRS = {"work_authorization.needs_sponsorship": "can_work_without_sponsorship"}


def field_by_path(path):
    for f in FIELDS:
        if f.path == path:
            return f
    return None


def read_value(prof, field):
    """從 profile dict 讀出適合顯示的值。bool 回 "yes"/"no"，csv 回逗號字串。"""
    sec = prof.get(field.section) or {}
    raw = sec.get(field.key)
    if field.kind == "bool":
        if raw is None:
            return ""
        return "yes" if raw else "no"
    if field.kind == "csv":
        return ", ".join(raw or []) if isinstance(raw, list) else str(raw or "")
    return str(raw if raw is not None else "") or field.default


def write_value(prof, field, value):
    """把表單或問答的字串寫回 profile dict，順便處理 bool 的成對欄位。"""
    sec = prof.setdefault(field.section, {})
    if field.kind == "bool":
        yes = str(value).strip().lower() == "yes"
        sec[field.key] = yes
        pair = BOOL_PAIRS.get(field.path)
        if pair:
            sec[pair] = not yes
        return
    if field.kind == "csv":
        items = value if isinstance(value, list) else [
            x.strip() for x in str(value or "").split(",") if x.strip()]
        sec[field.key] = items
        return
    if field.kind == "int":
        sec[field.key] = int(str(value).strip())
        return
    sec[field.key] = str(value or "").strip()


def apply_defaults(prof):
    """填上不問使用者、但下游會讀的值。"""
    prof.setdefault("search", {})
    prof["search"]["min_fit"] = (prof.get("search") or {}).get("min_fit") or 4
    prof.setdefault("channels", {})["prefer_external_ats"] = True
    return prof


def validate_all(values):
    """values 是 {"section.key": 值}。回傳 {path: 錯誤訊息}，空的代表都過。"""
    errors = {}
    for f in FIELDS:
        err = f.validate(values.get(f.path, ""))
        if err:
            errors[f.path] = err
    return errors


def scan_for_id(text):
    """寫檔前的最後一道：內容裡有像證件號的字串就不要寫。"""
    m = ID_PATTERN.search(text)
    return m.group(0) if m else None
