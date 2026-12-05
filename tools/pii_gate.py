#!/usr/bin/env python3
"""個資閘門 —— 這支沒過就不能 git init，不能分享，不能發佈。

    python3 tools/pii_gate.py            掃整個 repo
    python3 tools/pii_gate.py <路徑>...  只掃指定檔案

它找的是「不該出現在任何人原始碼裡的具體個人資料」：證件號、電話、
住址、個人信箱、特定使用者的家目錄路徑、個人雲端資料夾。

新增樣式請加到 PATTERNS，不要放寬既有的。
"""
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

SKIP_DIRS = {".git", "__pycache__", ".venv", "node_modules", ".mypy_cache"}
SKIP_NAMES = {"pii_gate.py"}          # 這支自己就寫著樣式
TEXT_EXT = {".py", ".md", ".yaml", ".yml", ".json", ".sh", ".txt", ".toml", ".js", ".html", ".cfg"}

PATTERNS = [
    # (名稱, 正規式, 說明)
    ("新加坡 NRIC/FIN", r"\b[STFGM]\d{7}[A-Z]\b", "證件號碼"),
    ("護照號", r"\b[A-Z]{1,2}\d{7,9}\b(?!\s*(?:px|em|rem))", "可能是護照號"),
    ("新加坡手機", r"(?:\+?65[\s-]?)?[89]\d{3}[\s-]?\d{4}\b", "手機號碼"),
    ("台灣手機", r"\b09\d{2}[\s-]?\d{3}[\s-]?\d{3}\b", "手機號碼"),
    ("個人家目錄", r"/Users/(?!you\b|me\b|username\b)[a-z][a-z0-9_.-]{2,}/", "寫死的家目錄"),
    ("Windows 家目錄", r"C:\\\\Users\\\\(?!you\b|username\b)[A-Za-z0-9_.-]+", "寫死的家目錄"),
    ("iCloud 個人資料夾", r"iCloud~[a-z~]+/Documents", "個人雲端路徑"),
    ("Gmail 具名信箱", r"\b[a-z][a-z0-9._%+-]*@gmail\.com\b", "個人信箱"),
    ("學號", r"\bA0\d{6}[A-Z]\b", "學號"),
    ("明文密碼賦值", r"(?i)\b(password|passwd|pwd|token|secret|api_key)\s*=\s*['\"][^'\"]{6,}['\"]", "原始碼裡的憑證"),
]

# 這些字串是刻意保留的範例或說明，不算違規
ALLOWLIST = {
    "ada@example.com", "you@example.com", "/Users/you/",
    "myaccount.google.com/apppasswords",
}


def scan_text(path: Path, text: str):
    hits = []
    for i, line in enumerate(text.splitlines(), 1):
        if "pii-gate: allow" in line:
            continue
        for name, pat, why in PATTERNS:
            for m in re.finditer(pat, line):
                frag = m.group(0)
                if any(a in line for a in ALLOWLIST):
                    continue
                hits.append((i, name, why, frag, line.strip()[:100]))
    return hits


def main():
    targets = [Path(a) for a in sys.argv[1:]] or None
    files = []
    if targets:
        files = [p for p in targets if p.is_file()]
    else:
        for p in ROOT.rglob("*"):
            if not p.is_file():
                continue
            if any(d in p.parts for d in SKIP_DIRS) or p.name in SKIP_NAMES:
                continue
            if p.suffix.lower() in TEXT_EXT:
                files.append(p)

    total = 0
    for p in sorted(files):
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        hits = scan_text(p, text)
        if hits:
            print(f"\n  {p.relative_to(ROOT) if ROOT in p.parents or p.parent == ROOT else p}")
            for ln, name, why, frag, ctx in hits:
                print(f"    {ln:>5}  [{name}] {frag}")
                print(f"           {ctx}")
            total += len(hits)

    print()
    print("  " + "─" * 58)
    if total:
        print(f"  ❌ 找到 {total} 處個資。清掉才能分享或 git init。")
        print("     確定是誤判的那一行，行末加註解 # pii-gate: allow")
        sys.exit(1)
    print(f"  ✅ 掃了 {len(files)} 個檔案，沒有個資。")


if __name__ == "__main__":
    main()
