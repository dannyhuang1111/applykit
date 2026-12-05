#!/usr/bin/env python3
"""用已登入的專用 Chrome（user-data-dir=chrome-auto-apply，port 自動偵測）搜尋 LinkedIn 一鍵應徵職缺，0 Claude token。

公開職缺 API（jobs-guest）從 2026-11 底開始一直回 429，所以改走登入後的搜尋頁。
新版搜尋頁（/jobs/search-results/）的卡片沒有職缺編號，只能點卡片後從網址的
currentJobId 讀；JD 從右側詳情窗格讀。

量刻意壓低（每個關鍵字 2 頁、隨機停頓），跟人手動搜尋差不多，避免帳號被判定成自動化。
"""

import asyncio
import json
import random
import re
import subprocess
import time
import urllib.parse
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


USER_DATA_DIR = str(APPLYKIT_DIR / "chrome")
CHROME_APP = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
FALLBACK_PORT = 9223  # 9222 被使用者平常用的 Chrome 佔走（2026-11-29 起），專用 Chrome 改用 9223


def dedicated_port():
    """找專用 Chrome（user-data-dir=chrome-auto-apply）實際開的遠端偵錯 port；沒在跑回 None。
    不寫死 9222：那是使用者平常的 Chrome，不能連過去。"""
    try:
        out = subprocess.run(["ps", "-axo", "command"], capture_output=True, text=True, timeout=5).stdout
    except Exception:
        return None
    for line in out.splitlines():
        if "chrome-auto-apply" in line and "--type=" not in line:
            m = re.search(r"--remote-debugging-port=(\d+)", line)
            if m:
                return int(m.group(1))
    return None


def cdp_url():
    return f"http://localhost:{dedicated_port() or FALLBACK_PORT}"

# JD 抓取：右側詳情窗格裡含「About the job」且夠長的最小區塊
JD_JS = r"""() => {
  const all=[...document.querySelectorAll('div,section,article')]
    .map(e=>e.innerText||'').filter(s=>/About the job/.test(s) && s.length>400)
    .sort((a,b)=>a.length-b.length);
  return all[0] || '';
}"""

# 列出搜尋結果卡片（最內層、含 Easy Apply 字樣的元素）
CARDS_JS = r"""() => {
  const cards=[...document.querySelectorAll('div[role="button"], li, a')]
    .filter(e=>/Easy Apply/.test(e.innerText||'') && (e.innerText||'').length<400);
  const uniq=cards.filter(c=>!cards.some(o=>o!==c && c.contains(o)));
  uniq.forEach((c,i)=>c.setAttribute('data-scan-idx', String(i)));
  return uniq.map(c=>{
    const lines=(c.innerText||'').split('\n').map(s=>s.trim()).filter(Boolean);
    const title=(lines[0]||'').replace(/^Selected, /,'').replace(/ \(Verified job\)$/,'');
    const company=lines.find((l,i)=>i>0 && l!==title && !/Verified|^Selected/.test(l)) || '';
    const location=lines.find(l=>/Singapore|\(On-site\)|\(Hybrid\)|\(Remote\)/.test(l) && l!==title && l!==company) || 'Singapore';
    return {title, company, location, applied: /\bApplied\b/.test(c.innerText)};
  });
}"""


def chrome_ready(timeout=2) -> bool:
    port = dedicated_port()
    if not port:
        return False
    try:
        with urllib.request.urlopen(f"http://localhost:{port}/json/version", timeout=timeout) as r:
            return b"webSocketDebuggerUrl" in r.read()
    except Exception:
        return False


def ensure_chrome(wait=30) -> bool:
    """專用 Chrome 沒開就自己開（port 9223，避開使用者平常用的 Chrome）。"""
    if chrome_ready():
        return True
    if not dedicated_port():
        subprocess.Popen([CHROME_APP, f"--remote-debugging-port={FALLBACK_PORT}", "--remote-allow-origins=*",
                          f"--user-data-dir={USER_DATA_DIR}", "--profile-directory=Profile 19",
                          "--no-first-run", "--no-default-browser-check"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(wait):
        time.sleep(1)
        if chrome_ready():
            return True
    return False


def search_url(keyword: str, start: int, days: int) -> str:
    q = urllib.parse.urlencode({
        "keywords": keyword, "location": "Singapore",
        "f_AL": "true", "f_JT": "I", "f_TPR": f"r{days * 86400}", "start": start,
    })
    return f"https://www.linkedin.com/jobs/search-results/?{q}"


async def _scan(keywords, pages, days, known, log):
    from playwright.async_api import async_playwright

    found = {}
    async with async_playwright() as p:
        browser = await p.chromium.connect_over_cdp(cdp_url())
        context = browser.contexts[0] if browser.contexts else await browser.new_context()
        page = await context.new_page()
        try:
            for kw in keywords:
                for n in range(pages):
                    try:
                        await page.goto(search_url(kw, n * 25, days), wait_until="domcontentloaded", timeout=45000)
                        await page.wait_for_timeout(random.randint(3000, 5000))
                        guest = await page.evaluate("() => /\\bJoin now\\b/.test(document.body.innerText) && /\\bSign in\\b/.test(document.body.innerText)")
                        if "/login" in page.url or "/checkpoint" in page.url or "/authwall" in page.url or guest:
                            log("[Chrome 搜尋] LinkedIn 沒有登入或要求驗證，停止搜尋")
                            return found, "not_logged_in"
                        cards = await page.evaluate(CARDS_JS)
                    except Exception as e:
                        log(f"[Chrome 搜尋] '{kw}' 第 {n + 1} 頁載入失敗：{e}")
                        break
                    if not cards:
                        break
                    new_here = 0
                    for i, card in enumerate(cards):
                        if card["applied"]:
                            continue
                        try:
                            await page.click(f'[data-scan-idx="{i}"]', timeout=5000)
                            await page.wait_for_timeout(random.randint(700, 1300))
                        except Exception:
                            continue
                        m = re.search(r"currentJobId=(\d+)", page.url)
                        if not m:
                            continue
                        jid = m.group(1)
                        if jid in known or jid in found:
                            continue
                        try:
                            await page.wait_for_timeout(800)
                            jd = await page.evaluate(JD_JS)
                        except Exception:
                            jd = ""
                        found[jid] = {
                            "jobId": jid, "title": card["title"], "company": card["company"],
                            "location": card["location"], "url": f"https://www.linkedin.com/jobs/view/{jid}/",
                            "description": re.sub(r"\s+\n", "\n", jd).strip(), "applyType": "easy",
                        }
                        new_here += 1
                    log(f"[Chrome 搜尋] '{kw}' 第 {n + 1} 頁：{len(cards)} 張卡片，新職缺 {new_here} 個")
                    await page.wait_for_timeout(random.randint(4000, 8000))
        finally:
            try:
                await page.close()
            except Exception:
                pass
    return found, "ok"


def scan(keywords, known, pages=2, days=14, log=print):
    """回傳 ({jobId: job}, 狀態)。狀態：ok / no_chrome / not_logged_in / error"""
    if not ensure_chrome():
        log("[Chrome 搜尋] 專用 Chrome 開不起來")
        return {}, "no_chrome"
    try:
        return asyncio.run(_scan(keywords, pages, days, set(known), log))
    except Exception as e:
        log(f"[Chrome 搜尋] 失敗：{e}")
        return {}, "error"


if __name__ == "__main__":
    import sys
    kws = sys.argv[1:] or ["data intern"]
    jobs, status = scan(kws, set(), pages=1)
    print(status, len(jobs))
    for j in list(jobs.values())[:5]:
        print(j["jobId"], "|", j["title"], "|", j["company"], "| JD", len(j["description"]))
