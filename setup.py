#!/usr/bin/env python3
"""applykit setup —— 第一次使用時跑這支，建立你的個人檔案。

    python3 setup.py           建立或修改個人檔案
    python3 setup.py --show    看現在存了什麼（密碼只顯示有或沒有）

資料全部留在這台電腦：
    ~/.applykit/profile.yaml   一般欄位，權限 600
    系統鑰匙圈                  Gmail 應用程式密碼等憑證

證件號碼（NRIC／FIN／護照號）這支程式不收，任何地方都不存。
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

CONFIG_DIR = Path.home() / ".applykit"
PROFILE = CONFIG_DIR / "profile.yaml"
EXAMPLE = Path(__file__).resolve().parent / "profile.example.yaml"

ID_PATTERN = re.compile(r"\b[STFGM]\d{7}[A-Z]\b", re.I)


def ask(prompt, current="", required=False, validate=None, hint=""):
    """問一個欄位。直接按 Enter 保留現值。"""
    while True:
        shown = f"（目前：{current}）" if current else ""
        if hint:
            print(f"    {hint}")
        raw = input(f"  {prompt}{shown}\n  > ").strip()
        val = raw or current
        if not val and required:
            print("    這個欄位必填。\n")
            continue
        if val and ID_PATTERN.search(val):
            print("    看起來像證件號碼。這個工具不收證件號——遇到要求證件號的表單，")
            print("    它會停在那一頁讓你本人輸入。請重新填寫。\n")
            continue
        if val and validate:
            err = validate(val)
            if err:
                print(f"    {err}\n")
                continue
        print()
        return val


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
    if p.stat().st_size > 5e6:
        return "超過 5MB，有些 ATS 會拒收，請先壓縮"
    return None


def v_choice(opts):
    def f(s):
        return None if s in opts else "請填：" + " / ".join(opts)
    return f


def load():
    if PROFILE.exists():
        return yaml.safe_load(PROFILE.read_text(encoding="utf-8")) or {}
    if EXAMPLE.exists():
        base = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8")) or {}
        # 範本的空字串保留結構，值清掉
        return base
    return {}


def g(prof, section, key, default=""):
    return str((prof.get(section) or {}).get(key) or default or "")


def put(prof, section, key, val):
    prof.setdefault(section, {})[key] = val


def show():
    if not PROFILE.exists():
        sys.exit(f"還沒有個人檔案。先跑：python3 {Path(__file__).name}")
    print(PROFILE.read_text(encoding="utf-8"))
    print("鑰匙圈：")
    for k, label in [("gmail_app_password", "Gmail 應用程式密碼"),
                     ("telegram_bot_token", "Telegram bot token")]:
        try:
            print(f"  {label}：{'已存' if secrets_store.get(k) else '沒有'}")
        except secrets_store.SecretError as e:
            print(f"  {label}：讀取失敗（{e}）")


def main():
    if "--show" in sys.argv:
        return show()

    print(__doc__.split("資料全部留在")[0].rstrip())
    print("  按 Enter 可保留括號裡的現值，任何時候 Ctrl-C 中斷。\n")
    prof = load()

    print("── 1 / 7　身分 ──────────────────────────────")
    put(prof, "identity", "first_name", ask("護照上的名", g(prof, "identity", "first_name"), True))
    put(prof, "identity", "last_name", ask("護照上的姓", g(prof, "identity", "last_name"), True))
    put(prof, "identity", "preferred_name", ask("慣用名（選填，表單問 Preferred name 時用）", g(prof, "identity", "preferred_name")))
    put(prof, "identity", "email", ask("收求職信的信箱", g(prof, "identity", "email"), True, v_email,
                                       hint="強烈建議跟日常信箱分開：這個信箱會被工具讀取來追蹤回信。"))
    put(prof, "identity", "phone", ask("手機（含國碼）", g(prof, "identity", "phone"), True, v_phone))
    put(prof, "identity", "nationality", ask("國籍", g(prof, "identity", "nationality"), True))
    put(prof, "identity", "linkedin_url", ask("LinkedIn 個人檔案網址", g(prof, "identity", "linkedin_url")))

    print("── 2 / 7　居住地 ────────────────────────────")
    put(prof, "location", "city", ask("目前居住城市", g(prof, "location", "city"), True))
    put(prof, "location", "address", ask("街道地址（多數 ATS 必填）", g(prof, "location", "address")))
    put(prof, "location", "postal_code", ask("郵遞區號", g(prof, "location", "postal_code")))
    put(prof, "location", "country", ask("國家", g(prof, "location", "country"), True))

    print("── 3 / 7　工作許可 ──────────────────────────")
    print("  這組是最常被用來篩掉人的題目。答錯比答「需要協辦」更糟。\n")
    put(prof, "work_authorization", "status",
        ask("你在目標國家的身分", g(prof, "work_authorization", "status"), True,
            hint="例：Student Pass / Employment Pass / Citizen / Permanent Resident"))
    ns = ask("需要雇主幫你辦工作許可嗎？(yes/no)",
             "yes" if (prof.get("work_authorization") or {}).get("needs_sponsorship") else "", True,
             v_choice(["yes", "no"]))
    put(prof, "work_authorization", "needs_sponsorship", ns == "yes")
    put(prof, "work_authorization", "can_work_without_sponsorship", ns == "no")

    print("── 4 / 7　學歷 ──────────────────────────────")
    put(prof, "education", "current_school", ask("目前學校", g(prof, "education", "current_school"), True))
    put(prof, "education", "degree", ask("學位與主修", g(prof, "education", "degree"), True))
    put(prof, "education", "enrolment", ask("入學年月 YYYY-MM", g(prof, "education", "enrolment"), False, v_ym))
    put(prof, "education", "expected_graduation", ask("預計畢業 YYYY-MM", g(prof, "education", "expected_graduation"), True, v_ym))
    put(prof, "education", "previous_school", ask("前一個學校（選填）", g(prof, "education", "previous_school")))
    put(prof, "education", "previous_degree", ask("前一個學位（選填）", g(prof, "education", "previous_degree")))
    put(prof, "education", "gpa", ask("GPA（照成績單原樣，例 3.54 / 4.3）", g(prof, "education", "gpa"),
                                      hint="不要換算，不要四捨五入。有些表單會要你附成績單對照。"))

    print("── 5 / 7　可實習期間 ────────────────────────")
    put(prof, "availability", "internship_start", ask("最早可開始 YYYY-MM-DD", g(prof, "availability", "internship_start"), True, v_ymd))
    put(prof, "availability", "internship_end", ask("最晚需結束 YYYY-MM-DD", g(prof, "availability", "internship_end"), True, v_ymd))
    put(prof, "availability", "full_time_or_part_time",
        ask("全職或兼職實習", g(prof, "availability", "full_time_or_part_time", "Full-time"), True,
            v_choice(["Full-time", "Part-time"])))
    cb = ask("這個實習要學校認列學分嗎？(yes/no)",
             "yes" if (prof.get("availability") or {}).get("credit_bearing") else "no", True, v_choice(["yes", "no"]))
    put(prof, "availability", "credit_bearing", cb == "yes")

    print("── 6 / 7　文件 ──────────────────────────────")
    put(prof, "documents", "resume", ask("履歷 PDF 的絕對路徑", g(prof, "documents", "resume"), True, v_file))
    tr = ask("成績單 PDF（選填）", g(prof, "documents", "transcript"))
    if tr:
        err = v_file(tr)
        if err:
            print(f"    略過成績單：{err}\n")
            tr = ""
    put(prof, "documents", "transcript", tr)

    print("── 7 / 7　搜尋條件與信箱憑證 ────────────────")
    kw = ask("要巡查的關鍵字（逗號分隔）",
             ", ".join((prof.get("search") or {}).get("keywords") or []), True,
             hint="例：data analyst intern, business analyst intern, AI product intern")
    prof.setdefault("search", {})["keywords"] = [k.strip() for k in kw.split(",") if k.strip()]
    loc = ask("地區（逗號分隔）", ", ".join((prof.get("search") or {}).get("locations") or []), True)
    prof["search"]["locations"] = [k.strip() for k in loc.split(",") if k.strip()]
    ex = ask("不想投的公司（逗號分隔，選填）", ", ".join((prof.get("search") or {}).get("exclude_companies") or []))
    prof["search"]["exclude_companies"] = [k.strip() for k in ex.split(",") if k.strip()]
    dl = ask("一天最多投幾筆", str((prof.get("search") or {}).get("daily_limit") or 20), True,
             lambda s: None if s.isdigit() and 1 <= int(s) <= 50 else "請填 1 到 50")
    prof["search"]["daily_limit"] = int(dl)
    prof["search"]["min_fit"] = (prof.get("search") or {}).get("min_fit") or 4
    prof.setdefault("channels", {})["prefer_external_ats"] = True

    print("  Gmail 應用程式密碼 —— 工具用它讀信，判斷哪一筆投遞有回應。")
    print("  不是你的 Google 密碼。到 myaccount.google.com/apppasswords 產生一組 16 碼。")
    print("  只給「郵件」權限，之後可以隨時撤銷。留空就跳過，但你會失去結果追蹤。")
    pw = input("  > ").strip().replace(" ", "")
    print()
    if pw:
        if len(pw) != 16:
            print("    應用程式密碼是 16 碼，看起來不對，先跳過。稍後可跑："
                  "python3 secrets_store.py put gmail_app_password <密碼>\n")
        else:
            try:
                secrets_store.put("gmail_app_password", pw)
                print("    已存進系統鑰匙圈。\n")
            except secrets_store.SecretError as e:
                print(f"    存入失敗：{e}\n")

    # ---------- 寫檔 ----------
    CONFIG_DIR.mkdir(mode=0o700, exist_ok=True)
    text = yaml.safe_dump(prof, allow_unicode=True, sort_keys=False, default_flow_style=False)
    if ID_PATTERN.search(text):
        sys.exit("中止：內容裡出現像證件號的字串，沒有寫入。")
    PROFILE.write_text(text, encoding="utf-8")
    PROFILE.chmod(0o600)

    print("─" * 46)
    print(f"  寫好了：{PROFILE}（權限 600）")
    print("  下一步：python3 doctor.py　確認環境，然後")
    print("          python3 scan.py --dry-run　看看會挑出哪些職缺（不會送出任何申請）")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n中斷，沒有寫入任何東西。")
