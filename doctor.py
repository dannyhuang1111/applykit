#!/usr/bin/env python3
"""applykit doctor —— 檢查這台電腦跑不跑得動，以及個人檔案有沒有缺。

    python3 doctor.py

每一項都會說「缺什麼」和「怎麼補」，不只印 OK/FAIL。
"""
import importlib.util
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

HOME = Path.home()
# 跟 applykit_profile 用同一個資料目錄來源，才不會安裝器裝在一處、檢查看另一處
CONFIG_DIR = Path(os.environ.get("APPLYKIT_DIR") or (HOME / ".applykit"))
PROFILE = Path(os.environ.get("APPLYKIT_PROFILE") or (CONFIG_DIR / "profile.yaml"))
KEYCHAIN_SERVICE = "applykit"

OK, WARN, FAIL = "✅", "⚠️ ", "❌"
results = []


def check(name, state, detail="", fix=""):
    results.append((name, state, detail, fix))


# ---------- 1. 作業系統與 Python ----------
sysname = platform.system()
if sysname in ("Darwin", "Windows", "Linux"):
    check("作業系統", OK, f"{sysname} {platform.release()}")
else:
    check("作業系統", FAIL, sysname, "只支援 macOS、Windows、Linux")

v = sys.version_info
if v >= (3, 10):
    check("Python 版本", OK, f"{v.major}.{v.minor}.{v.micro}")
else:
    check("Python 版本", FAIL, f"{v.major}.{v.minor}",
          "需要 3.10 以上。macOS：brew install python@3.12；Windows：python.org 下載")

# ---------- 2. 套件 ----------
for mod, pkg, why in [
    ("yaml", "pyyaml", "讀個人檔案"),
    ("playwright", "playwright", "操作瀏覽器填表"),
    ("bs4", "beautifulsoup4", "解析職缺頁"),
]:
    if importlib.util.find_spec(mod):
        check(f"套件 {pkg}", OK, why)
    else:
        check(f"套件 {pkg}", FAIL, why, f"pip install {pkg}")

# ---------- 3. Playwright 的瀏覽器 ----------
if importlib.util.find_spec("playwright"):
    cache = {
        "Darwin": HOME / "Library" / "Caches" / "ms-playwright",
        "Linux": HOME / ".cache" / "ms-playwright",
        "Windows": HOME / "AppData" / "Local" / "ms-playwright",
    }.get(sysname)
    if cache and cache.is_dir() and any(cache.glob("chromium-*")):
        check("Playwright Chromium", OK, str(cache))
    else:
        check("Playwright Chromium", FAIL, "瀏覽器核心還沒下載",
              "playwright install chromium")

# ---------- 4. 本地評分模型（可選） ----------
if shutil.which("ollama"):
    try:
        out = subprocess.run(["ollama", "list"], capture_output=True, text=True, timeout=10).stdout
        if "qwen3" in out or "qwen2.5" in out:
            check("本地評分模型", OK, "Ollama 已安裝且有 qwen 模型")
        else:
            check("本地評分模型", WARN, "Ollama 有裝但沒有 qwen 模型",
                  "ollama pull qwen3:8b（約 5GB，用來在本機評分職缺，不送雲端）")
    except Exception as e:
        check("本地評分模型", WARN, f"Ollama 無回應：{e}", "開啟 Ollama 應用程式")
else:
    check("本地評分模型", WARN, "沒有 Ollama",
          "選配。沒有的話職缺評分會改用關鍵字比對，準確度較低。"
          "安裝：https://ollama.com 然後 ollama pull qwen3:8b")

# ---------- 5. 鑰匙圈 ----------
if sysname == "Darwin":
    if shutil.which("security"):
        check("系統鑰匙圈", OK, "/usr/bin/security")
    else:
        check("系統鑰匙圈", FAIL, "找不到 security 指令", "macOS 應內建，請檢查系統完整性")
elif sysname == "Windows":
    check("系統鑰匙圈", OK if importlib.util.find_spec("keyring") else FAIL,
          "Windows 憑證管理員", "pip install keyring")
else:
    check("系統鑰匙圈", WARN, "Linux 需要 keyring + 一個 secret service",
          "pip install keyring secretstorage")

# ---------- 6. 個人檔案 ----------
REQUIRED = [
    ("identity", "first_name"), ("identity", "last_name"), ("identity", "email"),
    ("identity", "phone"), ("identity", "nationality"),
    ("location", "city"), ("location", "country"),
    ("work_authorization", "status"),
    ("education", "current_school"), ("education", "degree"),
    ("education", "expected_graduation"),
    ("availability", "internship_start"), ("availability", "internship_end"),
    ("documents", "resume"),
]
if not PROFILE.exists():
    check("個人檔案", FAIL, f"找不到 {PROFILE}", "./applykit setup")
else:
    try:
        import yaml
        prof = yaml.safe_load(PROFILE.read_text(encoding="utf-8")) or {}
        missing = [f"{a}.{b}" for a, b in REQUIRED
                   if not str((prof.get(a) or {}).get(b) or "").strip()]
        if missing:
            check("個人檔案", FAIL, f"缺 {len(missing)} 個必填欄位：" + "、".join(missing[:6])
                  + ("…" if len(missing) > 6 else ""), f"編輯 {PROFILE} 或重跑 ./applykit setup")
        else:
            check("個人檔案", OK, f"{len(REQUIRED)} 個必填欄位齊全")

        # 搜尋條件：空的關鍵字會讓 scan 一筆都抓不到，但前面的必填檢查看不出來
        srch = prof.get("search") or {}
        kws = [str(k).strip() for k in (srch.get("keywords") or []) if str(k).strip()]
        locs = [str(l).strip() for l in (srch.get("locations") or []) if str(l).strip()]
        if not kws:
            check("搜尋條件", FAIL, "search.keywords 是空的，scan 會抓不到任何職缺",
                  f"編輯 {PROFILE} 的 search.keywords 或重跑 ./applykit setup")
        elif not locs:
            check("搜尋條件", WARN, f"關鍵字 {len(kws)} 組，但沒設地區",
                  "沒有地區會搜到全球職缺，建議填 search.locations")
        else:
            check("搜尋條件", OK, f"關鍵字 {len(kws)} 組 / 地區 {len(locs)} 個")

        # 履歷檔案真的在嗎
        cv = str((prof.get("documents") or {}).get("resume") or "")
        if cv:
            p = Path(os.path.expanduser(cv))
            if p.is_file():
                mb = p.stat().st_size / 1e6
                state = OK if mb <= 5 else WARN
                check("履歷檔案", state, f"{p.name}（{mb:.1f} MB）",
                      "超過 5MB 有些 ATS 會拒收" if mb > 5 else "")
            else:
                check("履歷檔案", FAIL, f"路徑不存在：{cv}", "改成絕對路徑")

        # 絕不該出現在設定檔裡的東西
        raw = PROFILE.read_text(encoding="utf-8")
        import re
        leaks = []
        if re.search(r"\b[STFGM]\d{7}[A-Z]\b", raw):
            leaks.append("看起來像 NRIC/FIN 的號碼")
        if re.search(r"(?i)(password|passwd|pwd)\s*:\s*\S", raw):
            leaks.append("密碼欄位")
        if leaks:
            check("設定檔沒有敏感資料", FAIL, "偵測到：" + "、".join(leaks),
                  "把這些刪掉。證件號這個工具不需要，密碼請用 setup.py 存進鑰匙圈")
        else:
            check("設定檔沒有敏感資料", OK, "沒有證件號或密碼")
    except Exception as e:
        check("個人檔案", FAIL, f"讀取失敗：{e}", "YAML 格式有錯，對照 profile.example.yaml")

# ---------- 7. 設定檔權限 ----------
if PROFILE.exists() and sysname != "Windows":
    mode = oct(PROFILE.stat().st_mode)[-3:]
    if mode == "600":
        check("設定檔權限", OK, "600（只有你能讀）")
    else:
        check("設定檔權限", WARN, f"目前 {mode}", f"chmod 600 {PROFILE}")

# ---------- 輸出 ----------
print()
print("  applykit 環境檢查")
print("  " + "─" * 58)
w = max(len(r[0]) for r in results)
for name, state, detail, fix in results:
    print(f"  {state} {name:<{w}}  {detail}")
    if fix:
        print(f"     {' ' * w}  → {fix}")
print("  " + "─" * 58)
nf = sum(1 for r in results if r[1] == FAIL)
nw = sum(1 for r in results if r[1] == WARN)
if nf:
    print(f"  {nf} 項要處理才能開始，{nw} 項建議處理。")
    sys.exit(1)
print(f"  都過了{f'（{nw} 項建議處理）' if nw else ''}。可以跑 ./applykit scan --dry-run 試一次。")
