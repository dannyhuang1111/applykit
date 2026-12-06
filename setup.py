#!/usr/bin/env python3
"""applykit setup —— 第一次使用時跑這支，建立你的個人檔案。

    python3 setup.py           建立或修改個人檔案
    python3 setup.py --show    看現在存了什麼（密碼只顯示有或沒有）

資料全部留在這台電腦：
    ~/.applykit/profile.yaml   一般欄位，權限 600
    系統鑰匙圈                  Gmail 應用程式密碼等憑證

證件號碼（NRIC／FIN／護照號）這支程式不收，任何地方都不存。

欄位定義在 profile_schema.py，網頁表單（ui.py）讀的是同一張表。
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import profile_schema as S  # noqa: E402
import secrets_store  # noqa: E402

try:
    import yaml
except ImportError:
    sys.exit("需要 pyyaml：pip install pyyaml")

# 跟 applykit_profile／doctor 用同一個來源，才不會安裝在一處、讀另一處
CONFIG_DIR = Path(os.environ.get("APPLYKIT_DIR") or (Path.home() / ".applykit"))
PROFILE = Path(os.environ.get("APPLYKIT_PROFILE") or (CONFIG_DIR / "profile.yaml"))
EXAMPLE = Path(__file__).resolve().parent / "profile.example.yaml"

ID_PATTERN = S.ID_PATTERN

# 舊名字，給還在 import 這些的程式用
v_email, v_phone = S.v_email, S.v_phone
v_ym, v_ymd, v_file, v_choice = S.v_ym, S.v_ymd, S.v_file, S.v_choice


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


def ask_multiline(label, current, required, hint):
    """多行輸入：空行結束。已有內容時直接按 Enter 保留。"""
    print()
    print(f"  {label}" + ("  （必填）" if required else "  （選填）"))
    if hint:
        print(f"    {hint}")
    if current:
        first = current.splitlines()[0]
        print(f"    目前：{first[:60]}{'…' if len(current) > 60 else ''}")
        print("    直接按 Enter 保留原本的，或開始打新的（空行結束）")
    else:
        print("    一行一句，打完按兩次 Enter")
    lines = []
    while True:
        try:
            line = input("    > ")
        except EOFError:
            break
        if not line.strip():
            break
        lines.append(line.rstrip())
    text = "\n".join(lines).strip()
    if not text and current:
        return current
    while required and not text:
        print("    這是必填的。")
        try:
            line = input("    > ")
        except EOFError:
            return current
        text = line.strip()
    return text


def ask_field(field, current):
    """照欄位定義問一題。bool 與 choice 自己帶選項提示，longtext 走多行輸入。"""
    label = field.label
    if field.kind == "longtext":
        return ask_multiline(label, current, field.required, field.hint)
    if field.kind == "bool":
        label += " (yes/no)"
    elif field.choices:
        label += "（" + " / ".join(field.choices) + "）"
    return ask(label, current, field.required, field.validator(), field.hint)


def load():
    if PROFILE.exists():
        return yaml.safe_load(PROFILE.read_text(encoding="utf-8")) or {}
    if EXAMPLE.exists():
        # 範本的空字串保留結構，值由使用者填
        return yaml.safe_load(EXAMPLE.read_text(encoding="utf-8")) or {}
    return {}


def g(prof, section, key, default=""):
    return str((prof.get(section) or {}).get(key) or default or "")


def put(prof, section, key, val):
    prof.setdefault(section, {})[key] = val


def serialize(prof):
    """轉成 YAML 文字，順便做寫檔前的證件號檢查。回傳 (text, 違規字串或 None)。"""
    text = yaml.safe_dump(prof, allow_unicode=True, sort_keys=False,
                          default_flow_style=False)
    return text, S.scan_for_id(text)


def save(prof):
    """寫進 PROFILE，權限 600。內容有像證件號的字串就拒絕寫入。"""
    S.apply_defaults(prof)
    text, bad = serialize(prof)
    if bad:
        raise ValueError("內容裡出現像證件號的字串，沒有寫入")
    CONFIG_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    PROFILE.write_text(text, encoding="utf-8")
    PROFILE.chmod(0o600)
    return PROFILE


def show():
    if not PROFILE.exists():
        print(f"還沒有個人檔案。先跑：python3 {Path(__file__).name}")
        return 1
    prof = yaml.safe_load(PROFILE.read_text(encoding="utf-8")) or {}
    print(f"\n  {PROFILE}\n" + "  " + "─" * 44)
    for sec in S.SECTIONS:
        print(f"  ── {sec.title} ──")
        for f in sec.fields:
            val = S.read_value(prof, f) or "（空）"
            print(f"    {f.label}：{val}")
    try:
        has_pw = bool(secrets_store.get("gmail_app_password"))
    except Exception:
        has_pw = False
    print("  ── 憑證 ──")
    print(f"    Gmail 應用程式密碼：{'已存在鑰匙圈' if has_pw else '沒有'}")
    print()
    return 0


def ask_gmail_password():
    print("  Gmail 應用程式密碼 —— 工具用它讀信，判斷哪一筆投遞有回應。")
    print("  不是你的 Google 密碼。到 myaccount.google.com/apppasswords 產生一組 16 碼。")
    print("  只給「郵件」權限，之後可以隨時撤銷。留空就跳過，但你會失去結果追蹤。")
    pw = input("  > ").strip().replace(" ", "")
    print()
    if not pw:
        return
    if len(pw) != 16:
        print("    應用程式密碼是 16 碼，看起來不對，先跳過。稍後可跑："
              "python3 secrets_store.py put gmail_app_password <密碼>\n")
        return
    try:
        secrets_store.put("gmail_app_password", pw)
        print("    已存進系統鑰匙圈。\n")
    except secrets_store.SecretError as e:
        print(f"    存入失敗：{e}\n")


def main():
    if "--show" in sys.argv:
        return show()

    print(__doc__.split("資料全部留在")[0].rstrip())
    print("  按 Enter 可保留括號裡的現值，任何時候 Ctrl-C 中斷。\n")
    prof = load()

    total = len(S.SECTIONS) + 1
    for i, sec in enumerate(S.SECTIONS, 1):
        bar = "─" * max(2, 30 - len(sec.title) * 2)
        print(f"── {i} / {total}　{sec.title} {bar}")
        if sec.note:
            print(f"  {sec.note}\n")
        for f in sec.fields:
            val = ask_field(f, S.read_value(prof, f))
            if f.kind == "file" and not f.required and val:
                err = S.v_file(val)
                if err:
                    print(f"    略過{f.label}：{err}\n")
                    val = ""
            S.write_value(prof, f, val)

    print(f"── {total} / {total}　信箱憑證 ──────────────────────")
    ask_gmail_password()

    try:
        path = save(prof)
    except ValueError as e:
        sys.exit(f"中止：{e}。")

    print("─" * 46)
    print(f"  寫好了：{path}（權限 600）")
    print("  下一步：python3 doctor.py　確認環境，然後")
    print("          python3 scan.py --dry-run　看看會挑出哪些職缺（不會送出任何申請）")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main() or 0)
    except KeyboardInterrupt:
        print("\n中斷，沒有寫入任何東西。")
