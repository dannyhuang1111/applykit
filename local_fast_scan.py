#!/opt/anaconda3/bin/python3
"""
LinkedIn 職缺本地極速巡查程式 (Data Science & Analytics 專注版).

特性：
1. 0 雲端 Token 消耗：抓取、解析、去重與初篩全部在 M1 本地完成。
2. 聚焦領域：數據分析 (Data Analyst)、資料科學 (Data Science / Applied ML / Analytics)、商業智慧 (BI)。
3. 深度評估交由本地 Ollama (qwen2.5vl:7b) 進行 1~5 分評估與理由擬定。
4. 自動對接 jobs_tg.py：生成 batch-input.json 並推播至 Telegram。

用法：
    python3 local_fast_scan.py [--dry-run] [--limit 20]
"""

import argparse
import datetime
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import requests
from bs4 import BeautifulSoup

# ─── applykit：個人資料一律從使用者的個人檔案讀，不寫在原始碼裡 ───
import shutil as _shutil_ak, sys as _sys_ak
from pathlib import Path as _Path_ak
_sys_ak.path.insert(0, str(_Path_ak(__file__).resolve().parent))
from applykit_profile import facts as _facts_ak, ASK_USER, APPLYKIT_DIR  # noqa: E402,F401
_F = _facts_ak()
_PHONE_NATIONAL = "".join(c for c in _F["手機"] if c.isdigit())[-8:]
_FULL_NAME = f'{_F["First name"]} {_F["Last name"]}'.strip()
# ──────────────────────────────────────────────────────────────


BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR))
STATE_FILE = BASE_DIR / "state.json"
BATCH_INPUT_FILE = BASE_DIR / "batch-input.json"
JOBS_TG_PY = BASE_DIR / "jobs_tg.py"
PYTHON_BIN = sys.executable
OLLAMA_API_URL = "http://localhost:11434/api/generate"
OLLAMA_MODEL = "qwen3:8b"

# 13 組以「純數據分析、資料科學、商業分析、BI、AI/ML」為核心的關鍵字 (針對新加坡實習，完全剔除任何 Marketing)
KEYWORDS = [
    "data analyst intern",
    "data science intern",
    "business analyst intern",
    "business intelligence intern",
    "data analytics intern",
    "product analytics intern",
    "business analytics intern",
    "AI data intern",
    "fintech data intern",
    "operations analytics intern",
    "data engineer intern",
    "machine learning intern",
    "quantitative intern"
]

# Chrome 搜尋用的關鍵字：少而準，每個翻 2 頁，量跟人手動搜尋差不多
CHROME_KEYWORDS = [
    "data intern",
    "data analyst intern",
    "data science intern",
    "business analyst intern",
    "analytics intern",
    "business intelligence intern",
    "AI intern",
    "machine learning intern",
]

# 排除非目標職位 (嚴格剔除所有泛行銷、品牌、業務、電商、公關、社群、純軟體開發、HR、會計、法務)
EXCLUDE_TITLE_PATTERNS = [
    r"\bsoftware\b", r"\bsoftware engineer\b", r"\bbackend\b", r"\bfrontend\b",
    r"\bfull[\s-]?stack\b", r"\bhardware\b", r"\bfirmware\b", r"\bembedded\b",
    r"\bhr\b", r"\bhuman resources\b", r"\brecruiter\b", r"\btalent acquisition\b",
    r"\baccounting\b", r"\baudit\b", r"\blegal\b", r"\bprocurement\b", r"\bcivil\b",
    # 徹底剔除所有 Marketing 相關
    r"\bmarketing\b", r"\bbrand\b", r"\bsales\b", r"\be-?commerce\b", r"\bpr\b",
    r"\bpublic relations\b", r"\bcontent\b", r"\bsocial media\b", r"\bcopywriter\b",
    r"\bcommunications?\b", r"\bcommunity\b", r"\bevent\b", r"\bgraphic\b", r"\bcreative\b",
    r"\bmedia planning\b", r"\bseo\b", r"\bsem\b", r"\bcampaign\b"
]

EXCLUDE_COMPANIES = ["shopee", "spx express", "sea group", "garena"]

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
}


def ensure_ollama_running():
    """確保 Ollama 伺服器已在本地啟動"""
    try:
        urllib.request.urlopen("http://localhost:11434/api/tags", timeout=3)
    except Exception:
        print("[啟動 Ollama] 正在背景啟動 Ollama 服務...", file=sys.stderr)
        subprocess.Popen(["/opt/homebrew/bin/ollama", "serve"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(3)


def get_known_job_ids() -> set:
    """透過 jobs_tg.py 取得已經看過的 jobId"""
    try:
        res = subprocess.run([PYTHON_BIN, str(JOBS_TG_PY), "known"], capture_output=True, text=True, check=True)
        ids = {line.strip() for line in res.stdout.splitlines() if line.strip()}
        return ids
    except Exception as e:
        print(f"[警告] 讀取 jobs_tg.py known 失敗，嘗試直讀 state.json: {e}", file=sys.stderr)
        if STATE_FILE.exists():
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                return set(data.get("seen", {}).keys())
    return set()


def fetch_job_listings(keyword: str, start: int = 0) -> list:
    """抓取公開職缺清單 (強制要求 Easy Apply 一鍵應徵, 無須登入)"""
    encoded_kw = urllib.parse.quote(keyword)
    # 加上 f_AL=true 確保 100% 篩選具備 Easy Apply (一鍵應徵) 的職缺
    url = f"https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search?keywords={encoded_kw}&location=Singapore&f_JT=I&f_AL=true&sortBy=DD&start={start}"
    try:
        resp = requests.get(url, headers=HEADERS, timeout=15)
        if resp.status_code != 200:
            return []
        
        soup = BeautifulSoup(resp.text, "html.parser")
        items = []
        for li in soup.find_all("li"):
            urn = li.find("div", {"data-entity-urn": True})
            job_id = None
            if urn:
                m = re.search(r"urn:li:jobPosting:(\d+)", urn["data-entity-urn"])
                if m:
                    job_id = m.group(1)
            
            if not job_id:
                a_tag = li.find("a", href=True)
                if a_tag:
                    m = re.search(r"/view/.*?(\d{8,})", a_tag["href"])
                    if m:
                        job_id = m.group(1)

            title_el = li.find(class_=re.compile(r"base-search-card__title"))
            company_el = li.find(class_=re.compile(r"base-search-card__subtitle"))
            location_el = li.find(class_=re.compile(r"job-search-card__location"))
            
            title = title_el.get_text(strip=True) if title_el else ""
            company = company_el.get_text(strip=True) if company_el else ""
            location = location_el.get_text(strip=True) if location_el else "Singapore"

            if job_id and title:
                items.append({
                    "jobId": str(job_id),
                    "title": title,
                    "company": company,
                    "location": location,
                    "url": f"https://www.linkedin.com/jobs/view/{job_id}/"
                })
        return items
    except Exception as e:
        print(f"[抓取失敗] keyword='{keyword}', start={start}: {e}", file=sys.stderr)
        return []


def fetch_job_detail(job_id: str) -> dict:
    """抓取單一職缺公開詳細頁"""
    url = f"https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{job_id}"
    try:
        resp = requests.get(url, headers=HEADERS, timeout=15)
        if resp.status_code != 200:
            return {}
        
        soup = BeautifulSoup(resp.text, "html.parser")
        desc_el = soup.find(class_=re.compile(r"show-more-less-html__markup"))
        desc_text = desc_el.get_text(separator="\n", strip=True) if desc_el else ""
        
        is_easy = bool(re.search(r"Easy Apply|一鍵應徵", resp.text, re.IGNORECASE))
        
        return {
            "description": desc_text,
            "applyType": "easy" if is_easy else "external"
        }
    except Exception as e:
        print(f"[抓取詳細頁失敗] jobId={job_id}: {e}", file=sys.stderr)
        return {}


def is_locally_excluded(title: str, company: str, location: str) -> tuple[bool, str]:
    """本地規則快速篩選（0 Token 排除不符合者）"""
    loc_lower = location.lower()
    if "singapore" not in loc_lower and "sg" not in loc_lower:
        return True, "地點非新加坡"
    
    for comp in EXCLUDE_COMPANIES:
        if comp in company.lower():
            return True, f"排除公司 ({company})"
        
    for pat in EXCLUDE_TITLE_PATTERNS:
        if re.search(pat, title, re.IGNORECASE):
            return True, "職能不符 (排除 Marketing/業務/純軟體/非目標領域)"

    # 1. 強制驗證：必須為實習 (Intern / Trainee) 職位，非實習一律排除
    title_lower = title.lower()
    intern_keywords = ["intern", "internship", "trainee", "traineeship", "student", "fellow"]
    if not any(k in title_lower for k in intern_keywords):
        return True, "非實習職位 (職稱缺少 Intern / Internship / Trainee)"

    # 2. 強制排除正職/資深/管理職關鍵字
    senior_patterns = ["senior", "staff", "lead", "principal", "manager", "director", "head of", "scientist 1", "scientist 2", "scientist 3"]
    if any(sp in title_lower for sp in senior_patterns):
        return True, "非實習職位 (包含資深/正職頭銜)"

    # 3. 強制驗證：職稱必須包含核心數據關鍵字之一 (嚴格使用字界比對，避免 chain 誤判成 ai 或 air 誤判成 ai)
    mandatory_data_patterns = [
        r"\bdata\b", r"\banalytics?\b", r"\banalysts?\b", r"\bbi\b", 
        r"\bintelligence\b", r"\bmachine learning\b", r"\bml\b",
        r"\bscientists?\b", r"\bai\b", r"\bquantitative\b", r"\bquant\b"
    ]
    if not any(re.search(p, title, re.IGNORECASE) for p in mandatory_data_patterns):
        return True, "職能不符 (職稱未包含 Data/Analytics/Analyst/BI/AI/ML 等核心字)"
            
    return False, ""


def evaluate_with_local_llm(job_info: dict) -> dict:
    """使用本地 Ollama Qwen2.5-VL 7B 進行數據科學/分析契合度評估 (0 雲端 Token)"""
    prompt = f"""你是一名專業資料科學職涯顧問，正在為候選人評估新加坡的【數據分析 (Data Analytics) / 資料科學 (Data Science) / 商業分析 (BA) / BI】實習職缺。

【候選人背景】：
- NUS MSc Data Science for Sustainability 在學生（2026-08 入學，預計 2027-06 畢業），成大企管學士。
- 核心數據技能：Python (Pandas, PyTorch, Scikit-learn), SQL, ETL Pipeline, 購買意圖預測模型 (80% 準確率), 500萬筆發票大數據分析, 商業指標梳理, Tableau/BI。
- 專案經驗：Yotron 企業自動化 (50+ 企業客戶)、Campus Crews 全端產品 (Postgres, RLS)、成大資料分析社社長。
- 可實習時間：2027-01 至 2027-06 全職（可抵學分，Student Pass 不需要 Sponsorship）。
- 求職核心策略：全力主攻中小企業 (SMEs)、新創 (Startups) 或成長型企業的數據分析 (DA)、資料科學 (DS)、商業分析 (BA)、數據營運實習，避開大廠硬刷 LeetCode 演算法考試。

【待評估職缺】：
- 職稱：{job_info['title']}
- 公司：{job_info['company']}
- 地點：{job_info['location']}
- 職缺說明精簡 (JD)：
{job_info['description'][:1500]}

【評分標準】：
5分：新創/中小企業/一鍵應徵之 Data Analyst, Data Science, Business Analyst, BI, Analytics Intern。
4分：成長型中型企業或科技公司之 Data/BI/Analytics 實習。
3分：大公司偏商業端分析/數據營運實習（且無硬演算法考試）。
1~2分：純後端/純軟體工程/硬體/要求博士/需 LeetCode 刷題/非數據職缺/時間完全不合。

【硬性規則】使用者只投「工作內容會用到資料」的職位：JD 必須實際要求資料分析、SQL、Python、BI 儀表板（Tableau/Power BI/Looker）、統計、機器學習或數據報表其中之一。
只是職稱帶 Analyst、或只提到 Excel 整理行政表單、或是純行銷/人資/會計/零售/內容職缺，一律給 2 分以下。

請嚴格輸出符合以下格式的 JSON（不要輸出任何 Markdown 額外說明）：
{{
  "fit": 5,
  "start": "2027-01",
  "duration": "Jan–Jun 2027",
  "reason": "中文一句：對到候選人哪項數據技能或專案（如 Python/SQL/意圖模型/發票分析）、JD 哪個分析需求",
  "gaps": "中文一句：潛在落差或需補強點（無則寫無）"
}}
"""
    payload = {
        "model": OLLAMA_MODEL,
        "prompt": prompt,
        "format": "json",
        "stream": False,
        "options": {
            "temperature": 0.2
        }
    }
    
    try:
        req = urllib.request.Request(
            OLLAMA_API_URL,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"}
        )
        res = urllib.request.urlopen(req, timeout=45)
        raw_output = json.loads(res.read()).get("response", "{}")
        eval_data = json.loads(raw_output)
        return {
            "fit": int(eval_data.get("fit", 3)),
            "start": str(eval_data.get("start", "2027-01")),
            "duration": str(eval_data.get("duration", "Jan–Jun 2027")),
            "reason": str(eval_data.get("reason", "符合資料分析與數據科學實習方向")),
            "gaps": str(eval_data.get("gaps", "無明顯落差"))
        }
    except Exception as e:
        print(f"[Ollama 評估異常，採用默認評分] {e}", file=sys.stderr)
        return {
            "fit": 4,
            "start": "2027-01",
            "duration": "Jan–Jun 2027",
            "reason": "符合商業數據分析與資料科學實習方向",
            "gaps": "時間與技能待面試確認"
        }


def main():
    parser = argparse.ArgumentParser(description="LinkedIn 本地數據科學/分析職缺巡查 (0 Token)")
    parser.add_argument("--dry-run", action="store_true", help="僅測試，不寫入檔案與發送 Telegram")
    parser.add_argument("--limit", type=int, default=30, help="最多挑選的職缺數量 (預設 30)")
    parser.add_argument("--pages", type=int, default=2, help="Chrome 搜尋每個關鍵字翻幾頁 (預設 2)")
    parser.add_argument("--api-only", action="store_true", help="不用 Chrome，只用公開 API（舊做法）")
    args = parser.parse_args()

    ensure_ollama_running()

    print(f"[{datetime.datetime.now().strftime('%H:%M:%S')}] 開始本地數據職缺巡查流程...")
    
    known_ids = get_known_job_ids()
    print(f"已記錄看過的職缺數: {len(known_ids)}")

    discovered_jobs = {}
    filtered_list = []
    evaluated_jobs = []

    # 動態翻頁巡查：確保找到足夠候選並評估滿 args.limit (預設 20) 個合格職缺
    target_count = args.limit
    current_offset = 0
    max_offset = 200

    # 2026-12-01 起優先用已登入的專用 Chrome 搜尋（公開 API 一直回 429）；Chrome 不能用才退回公開 API
    use_api = args.api_only
    if not use_api:
        import chrome_search
        chrome_jobs, status = chrome_search.scan(CHROME_KEYWORDS, known_ids, pages=args.pages, days=14,
                                                 log=lambda m: print(m, flush=True))
        print(f"[Chrome 搜尋] 狀態 {status}，新職缺 {len(chrome_jobs)} 個")
        if status != "ok" and not chrome_jobs:
            print("[Chrome 搜尋] 不可用，退回公開 API")
            use_api = True
        for jid, c in chrome_jobs.items():
            if len(evaluated_jobs) >= target_count:
                break
            excluded, why = is_locally_excluded(c["title"], c["company"], c["location"])
            if excluded:
                filtered_list.append({"jobId": jid, "title": c["title"], "company": c["company"], "why": why})
                continue
            if len(c.get("description") or "") < 50:
                filtered_list.append({"jobId": jid, "title": c["title"], "company": c["company"], "why": "無法取得詳細 JD"})
                continue
            print(f"[{len(evaluated_jobs) + 1}/{target_count}] 評估: {c['company']} - {c['title']}...")
            eval_res = evaluate_with_local_llm(c)
            fit_score = eval_res["fit"]
            if fit_score >= 3:
                evaluated_jobs.append({
                    "jobId": jid, "title": c["title"], "company": c["company"], "location": c["location"],
                    "url": c["url"], "applyType": "easy", "start": eval_res["start"], "duration": eval_res["duration"],
                    "fit": fit_score, "reason": eval_res["reason"], "gaps": eval_res["gaps"],
                    "flags": ["本地端 Chrome 搜尋 (Easy Apply)"], "postedAgo": ""})
                print(f"  -> ✅ Fit {fit_score}")
            else:
                filtered_list.append({"jobId": jid, "title": c["title"], "company": c["company"], "why": f"契合度過低 ({fit_score}分)"})

    while use_api and len(evaluated_jobs) < target_count and current_offset <= max_offset:
        print(f"\n[搜尋輪次] 抓取 Easy Apply 職缺清單 (offset={current_offset})...")
        new_batch_jobs = []

        for kw in KEYWORDS:
            items = fetch_job_listings(kw, start=current_offset)
            for item in items:
                jid = item["jobId"]
                if jid in known_ids or jid in discovered_jobs:
                    continue

                excluded, why = is_locally_excluded(item["title"], item["company"], item["location"])
                if excluded:
                    filtered_list.append({
                        "jobId": jid,
                        "title": item["title"],
                        "company": item["company"],
                        "why": why
                    })
                    known_ids.add(jid)
                else:
                    discovered_jobs[jid] = item
                    new_batch_jobs.append(item)
            time.sleep(0.3)

        print(f"  -> 本輪新增 {len(new_batch_jobs)} 個待評估 Easy Apply 候選職缺 (總累積 {len(discovered_jobs)} 個)")

        # 逐一進行深度 JD 抓取與本地 LLM 評估
        for c in new_batch_jobs:
            if len(evaluated_jobs) >= target_count:
                break

            jid = c["jobId"]
            print(f"[{len(evaluated_jobs) + 1}/{target_count}] 抓取並評估 Easy Apply 職缺: {c['company']} - {c['title']}...")
            detail = fetch_job_detail(jid)
            time.sleep(0.5)

            desc = detail.get("description", "")
            if not desc or len(desc) < 50:
                filtered_list.append({
                    "jobId": jid, "title": c["title"], "company": c["company"], "why": "無法取得詳細 JD"
                })
                known_ids.add(jid)
                continue

            c["description"] = desc
            c["applyType"] = "easy"

            eval_res = evaluate_with_local_llm(c)
            fit_score = eval_res["fit"]

            if fit_score >= 3:
                evaluated_jobs.append({
                    "jobId": jid,
                    "title": c["title"],
                    "company": c["company"],
                    "location": c["location"],
                    "url": c["url"],
                    "applyType": "easy",
                    "start": eval_res["start"],
                    "duration": eval_res["duration"],
                    "fit": fit_score,
                    "reason": eval_res["reason"],
                    "gaps": eval_res["gaps"],
                    "flags": ["本地端 0-Token 數據巡查 (Easy Apply)"],
                    "postedAgo": ""
                })
                print(f"  -> ✅ 評定符合 (Fit {fit_score}分)！目前合格職缺累積: {len(evaluated_jobs)}/{target_count}")
            else:
                filtered_list.append({
                    "jobId": jid, "title": c["title"], "company": c["company"], "why": f"契合度過低 ({fit_score}分)"
                })
                known_ids.add(jid)

        current_offset += 10

    # 排序：優先契合度最高
    evaluated_jobs.sort(key=lambda x: x["fit"], reverse=True)
    final_jobs = evaluated_jobs[:target_count]

    print(f"\n==========================================")
    print(f"🎉 巡查完成！共挑選出 {len(final_jobs)} 個可直接投遞的 Easy Apply 數據分析/資料科學實習職缺！")
    print(f"==========================================")
    
    output_batch = {
        "jobs": final_jobs,
        "filtered": filtered_list
    }
    
    if args.dry_run:
        print("[DRY RUN] 預覽結果：")
        print(json.dumps(final_jobs[:3], indent=2, ensure_ascii=False))
        return

    with open(BATCH_INPUT_FILE, "w", encoding="utf-8") as f:
        json.dump(output_batch, f, indent=2, ensure_ascii=False)
    print(f"已儲存結果至 {BATCH_INPUT_FILE}")

    subprocess.run([PYTHON_BIN, str(JOBS_TG_PY), "add-batch", str(BATCH_INPUT_FILE)], check=True)
    
    if final_jobs:
        print("發送 Telegram 推播通知...")
        subprocess.run([PYTHON_BIN, str(JOBS_TG_PY), "post"], check=True)
    else:
        print("今日無新符合數據職缺，不發送 Telegram。")


if __name__ == "__main__":
    main()
