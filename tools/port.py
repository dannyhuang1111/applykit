#!/usr/bin/env python3
"""把舊管線搬進乾淨 repo，同時把個人資料換成個人檔案查詢。

    python3 tools/port.py --src ~/.claude/scheduled-tasks/linkedin-job-apply \
                          --scrub .port-literals

--scrub 指向一個「要清掉的字面值」清單（一行一個，例如姓名）。
那個檔案本身含個資，所以在 .gitignore 裡，永遠不進版本控制。

搬完會印三份清單：
  1. 已自動替換的常數
  2. 清掉的 secret_config 區塊
  3. **殘留** —— 自由文字裡的字面值，必須手工處理
"""
import argparse
import re
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# 常數名 -> 替換成的運算式。按名字替換，不按值，所以不必在這裡寫任何個資。
CONST_RULES = {
    "STD_APPLY_EMAIL": '_F["Email"]',
    "STD_APPLY_PHONE": "_PHONE_NATIONAL",
    "STD_APPLY_FIRST_NAME": '_F["First name"]',
    "STD_APPLY_LAST_NAME": '_F["Last name"]',
    "STD_APPLY_ADDRESS": '_F["地址"]',
    "STD_APPLY_POSTAL": '_F["郵遞區號"]',
    "STD_APPLY_PASSWORD": '""  # 刻意移除：這個工具不代為登入，改用持久化瀏覽器工作階段',
    "STD_FIRST_NAME": '_F["First name"]',
    "STD_LAST_NAME": '_F["Last name"]',
    "STD_EMAIL": '_F["Email"]',
    "STD_PHONE": '_F["手機"]',
    "STD_PHONE_NATIONAL": "_PHONE_NATIONAL",
    "CANDIDATE_FULL_NAME": "_FULL_NAME",
    "CANDIDATE_ADDRESS": '_F["地址"]',
    "RESUME_PDF_PATH": '_F["履歷檔案"]',
    "TRANSCRIPT_PDF_PATH": '_F["成績單檔案"]',
    "EXPECTED_SALARY": '_F["期望月薪"]',
    "CLAUDE_BIN": '(shutil.which("claude") or "")',
    "USER_DATA_DIR": 'str(APPLYKIT_DIR / "chrome")',
    "PYTHON_BIN": "sys.executable",
    "VAULT": "APPLYKIT_DIR",
    "STANDARD_ANSWERS_MD": "None  # 事實來源改為 applykit_profile.facts()",
}

HEADER = '''
# ─── applykit：個人資料一律從使用者的個人檔案讀，不寫在原始碼裡 ───
import shutil as _shutil_ak, sys as _sys_ak
from pathlib import Path as _Path_ak
_sys_ak.path.insert(0, str(_Path_ak(__file__).resolve().parent))
from applykit_profile import facts as _facts_ak, ASK_USER, APPLYKIT_DIR  # noqa: E402,F401
_F = _facts_ak()
_PHONE_NATIONAL = "".join(c for c in _F["手機"] if c.isdigit())[-8:]
_FULL_NAME = f'{_F["First name"]} {_F["Last name"]}'.strip()
# ──────────────────────────────────────────────────────────────
'''

SECRET_BLOCK = re.compile(
    r"\ntry:\n    from secret_config import \([^)]*\)\nexcept ImportError:\n(?:    .*\n)+", re.M)
SECRET_IMPORT = re.compile(r"^\s*(?:import secret_config|from secret_config import .*)$", re.M)


def port_file(src: Path, dst: Path, literals):
    text = src.read_text(encoding="utf-8")
    replaced, removed = [], []

    # 1. 砍掉 secret_config 的 try/except 後援區塊（那裡面是明文個資）
    if SECRET_BLOCK.search(text):
        text = SECRET_BLOCK.sub("\n", text)
        removed.append("secret_config try/except 後援區塊")
    if SECRET_IMPORT.search(text):
        text = SECRET_IMPORT.sub("", text)
        removed.append("secret_config import")

    # 2. 常數賦值按名字替換
    for name, expr in CONST_RULES.items():
        pat = re.compile(rf"^{re.escape(name)}\s*=\s*.*$", re.M)
        if pat.search(text):
            text = pat.sub(f"{name} = {expr}", text)
            replaced.append(name)

    # 3. 插入表頭（放在最後一個頂層 import 之後）
    lines = text.split("\n")
    last = 0
    for i, ln in enumerate(lines[:120]):
        if re.match(r"^(import |from )\S", ln):
            last = i
    lines.insert(last + 1, HEADER)
    text = "\n".join(lines)

    # 4. 殘留的字面值
    residue = []
    for i, ln in enumerate(text.split("\n"), 1):
        for lit in literals:
            if lit and lit in ln:
                residue.append((i, lit, ln.strip()[:88]))

    dst.write_text(text, encoding="utf-8")
    return replaced, removed, residue


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", required=True)
    ap.add_argument("--scrub", default="")
    ap.add_argument("--files", nargs="*", default=None)
    args = ap.parse_args()

    src_dir = Path(args.src).expanduser()
    if not src_dir.is_dir():
        sys.exit(f"找不到來源目錄：{src_dir}")

    literals = []
    if args.scrub:
        f = Path(args.scrub).expanduser()
        if f.is_file():
            literals = [l.strip() for l in f.read_text(encoding="utf-8").splitlines()
                        if l.strip() and not l.startswith("#")]
        else:
            print(f"  （沒有 {f}，跳過字面值掃描）")

    DEFAULT = ["local_fast_scan.py", "answer_facts.py", "shared_apply_core.py",
               "form_harness.py", "playwright_direct_apply.py", "external_apply_agent.py"]
    names = args.files or DEFAULT

    all_residue = {}
    for n in names:
        s = src_dir / n
        if not s.is_file():
            print(f"  ⚠️  來源沒有 {n}，跳過")
            continue
        d = ROOT / n
        rep, rem, res = port_file(s, d, literals)
        print(f"\n  {n}")
        if rep:
            print(f"    替換常數 {len(rep)}：{'、'.join(rep)}")
        if rem:
            print(f"    移除：{'、'.join(rem)}")
        if res:
            print(f"    ❗ 殘留 {len(res)} 處字面值，需手工處理")
            all_residue[n] = res
        if not (rep or rem or res):
            print("    （沒有個資耦合，原樣搬移）")

    if all_residue:
        print("\n  " + "─" * 58)
        print("  手工處理清單")
        for n, res in all_residue.items():
            print(f"\n  {n}")
            for ln, lit, ctx in res[:14]:
                print(f"    {ln:>5}  {ctx}")
            if len(res) > 14:
                print(f"    … 另外 {len(res) - 14} 處")
    print("\n  下一步：python3 tools/pii_gate.py")


if __name__ == "__main__":
    main()
