#!/usr/bin/env python3
"""
職缺本地極速巡查與評分模組。

特性：
1. 0 雲端 Token 消耗：抓取、解析、去重與初篩全部在本地完成。
2. 所有搜尋條件（keywords / locations / exclude_companies / min_fit / daily_limit）
   一律從 applykit_profile.search_config() 讀取，不在原始碼保留個人或地區寫死設定。
3. 深度評估優先嘗試本地 Ollama；本機未安裝或無法連線時安全降級為關鍵字評分，
   絕不強制啟動背景服務。
4. 寫入 APPLYKIT_DIR / batch-input.json，並呼叫 tracker.py（未合併時安全回退寫入 state.json）。

用法：
    python3 local_fast_scan.py [--dry-run] [--limit 20]
"""

import argparse
import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path

import requests
from bs4 import BeautifulSoup

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from applykit_profile import (  # noqa: E402
    APPLYKIT_DIR,
    ASK_USER,  # noqa: F401
    ProfileError,
    answering_config,
    facts,
    facts_block,
    search_config,
)

STATE_FILE = APPLYKIT_DIR / "state.json"
BATCH_INPUT_FILE = APPLYKIT_DIR / "batch-input.json"
JOBS_TG_PY = BASE_DIR / "tracker.py"
PYTHON_BIN = sys.executable
OLLAMA_API_URL = "http://localhost:11434/api/generate"
OLLAMA_MODEL = "qwen3:8b"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
    )
}


def _safe_facts() -> dict:
    """安全延遲讀取個人事實表；profile.yaml 尚未建立時回傳空字典。"""
    try:
        return facts()
    except ProfileError:
        return {}


def _safe_facts_block() -> str:
    """安全延遲讀取給 LLM 的精簡事實表；profile.yaml 尚未建立時回傳空字串。"""
    try:
        return facts_block()
    except ProfileError:
        return ""


def _safe_search_config() -> dict:
    """安全延遲讀取搜尋設定；profile.yaml 尚未建立時回傳空搜尋預設結構。"""
    try:
        return search_config()
    except ProfileError:
        return {
            "keywords": [],
            "locations": [],
            "exclude_companies": [],
            "min_fit": 4,
            "daily_limit": 20,
            "prefer_external_ats": True,
        }


def _safe_answering_config() -> dict:
    """安全延遲讀取 Ollama / answering 設定。"""
    try:
        return answering_config()
    except ProfileError:
        return {
            "providers": ["ollama", "rules_only"],
            "ollama_model": OLLAMA_MODEL,
            "ollama_url": OLLAMA_API_URL,
        }


def _ollama_tags_url(generate_url: str | None = None) -> str:
    url = (generate_url or OLLAMA_API_URL).strip()
    if "/api/generate" in url:
        return url.replace("/api/generate", "/api/tags")
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme and parsed.netloc:
        return f"{parsed.scheme}://{parsed.netloc}/api/tags"
    return "http://localhost:11434/api/tags"


def ensure_ollama_running(dry_run: bool = False, ollama_url: str | None = None) -> bool:
    """檢查本機 Ollama 服務是否可用；絕不強制執行 /opt/homebrew/bin/ollama serve。"""
    if shutil.which("ollama") is None:
        return False
    tags_url = _ollama_tags_url(ollama_url)
    try:
        with urllib.request.urlopen(tags_url, timeout=2):
            return True
    except Exception:
        return False


def get_known_job_ids(state_file: Path | None = None) -> set[str]:
    """透過 tracker.py 取得已看過的 jobId；tracker.py 尚未存在或失敗時改讀 state.json。"""
    if JOBS_TG_PY.exists():
        try:
            res = subprocess.run(
                [PYTHON_BIN, str(JOBS_TG_PY), "known"],
                capture_output=True,
                text=True,
                check=True,
            )
            ids = {line.strip() for line in res.stdout.splitlines() if line.strip()}
            return ids
        except Exception as e:
            print(f"[警告] 讀取 {JOBS_TG_PY.name} known 失敗，嘗試直讀 state.json: {e}", file=sys.stderr)

    sf = state_file or STATE_FILE
    if sf.exists():
        try:
            data = json.loads(sf.read_text(encoding="utf-8"))
            seen_ids = set(str(k) for k in (data.get("seen") or {}).keys())
            job_ids = set(str(k) for k in (data.get("jobs") or {}).keys())
            return seen_ids | job_ids
        except Exception as e:
            print(f"[警告] 直讀 {sf} 失敗: {e}", file=sys.stderr)
    return set()


def fetch_job_listings(
    keyword: str,
    location: str = "",
    start: int = 0,
    easy_only: bool = False,
) -> list[dict]:
    """抓取 LinkedIn 公開職缺清單（依使用者設定之關鍵字與地點查詢，無須登入）。"""
    params = {
        "keywords": keyword,
        "sortBy": "DD",
        "start": start,
    }
    if location:
        params["location"] = location
    if easy_only:
        params["f_AL"] = "true"
    url = f"https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search?{urllib.parse.urlencode(params)}"
    try:
        resp = requests.get(url, headers=HEADERS, timeout=15)
        if resp.status_code != 200:
            if resp.status_code == 429:
                print(f"[抓取受限 429] keyword='{keyword}' location='{location}'", file=sys.stderr)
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
            loc = location_el.get_text(strip=True) if location_el else location

            if job_id and title:
                items.append({
                    "jobId": str(job_id),
                    "title": title,
                    "company": company,
                    "location": loc,
                    "url": f"https://www.linkedin.com/jobs/view/{job_id}/",
                })
        return items
    except Exception as e:
        print(f"[抓取失敗] keyword='{keyword}', location='{location}', start={start}: {e}", file=sys.stderr)
        return []


def fetch_job_detail(job_id: str) -> dict:
    """抓取單一職缺公開詳細頁。"""
    url = f"https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{job_id}"
    try:
        resp = requests.get(url, headers=HEADERS, timeout=15)
        if resp.status_code != 200:
            return {}

        soup = BeautifulSoup(resp.text, "html.parser")
        desc_el = soup.find(class_=re.compile(r"show-more-less-html__markup"))
        desc_text = desc_el.get_text(separator="\n", strip=True) if desc_el else ""

        is_easy = bool(re.search(r"Easy Apply|一鍵應徵", resp.text, re.IGNORECASE))
        external_url = ""
        ext_link = soup.find("a", href=re.compile(r"/safety/go/|applyUrl", re.I))
        if ext_link and ext_link.get("href"):
            href = ext_link["href"]
            if "/safety/go/" in href:
                parsed = urllib.parse.urlparse(href)
                external_url = urllib.parse.parse_qs(parsed.query).get("url", [""])[0]
            elif "linkedin.com" not in href:
                external_url = href

        channels = []
        if external_url or not is_easy:
            channels.append("external")
        if is_easy:
            channels.append("easy")

        return {
            "description": desc_text,
            "applyType": "external" if (external_url or not is_easy) else "easy",
            "externalUrl": external_url,
            "easyApply": is_easy,
            "channels": channels,
        }
    except Exception as e:
        print(f"[抓取詳細頁失敗] jobId={job_id}: {e}", file=sys.stderr)
        return {}


def _location_matches(job_location: str, configured_locations: list[str]) -> bool:
    locs = [str(l).strip().lower() for l in configured_locations if str(l).strip()]
    if not locs or not job_location:
        return True
    loc_low = job_location.lower()
    if any(l in loc_low for l in locs):
        return True
    if "singapore" in locs and re.search(r"\bsg\b", loc_low):
        return True
    return False


def is_locally_excluded(
    title: str,
    company: str,
    location: str,
    cfg: dict | None = None,
) -> tuple[bool, str]:
    """依使用者設定的 exclude_companies 與 locations 執行本地快速篩選。"""
    cfg = cfg if cfg is not None else _safe_search_config()

    if not (title or "").strip():
        return True, "缺少職稱"

    comp_low = (company or "").lower()
    for comp in cfg.get("exclude_companies") or []:
        c_low = str(comp).strip().lower()
        if c_low and c_low in comp_low:
            return True, f"排除公司 ({company})"

    locations = cfg.get("locations") or []
    if locations and location and not _location_matches(location, locations):
        return True, f"地點不符合設定 ({location})"

    return False, ""


def _term_in_text(text_lower: str, term_lower: str) -> bool:
    if not term_lower or not text_lower:
        return False
    if " " in term_lower:
        return term_lower in text_lower
    if len(term_lower) <= 3 and term_lower.isalnum():
        return bool(re.search(rf"\b{re.escape(term_lower)}\b", text_lower))
    return bool(re.search(rf"\b{re.escape(term_lower)}\b", text_lower)) or (term_lower in text_lower)


def _tokenize_keyword(kw: str) -> list[str]:
    tokens = re.findall(r"[a-z0-9+#.-]+|[\u4e00-\u9fff]{2,}", kw.lower())
    return [t for t in tokens if len(t) >= 2] or ([kw.lower().strip()] if kw.strip() else [])


def score_job_with_keywords(job_info: dict, cfg: dict | None = None) -> dict:
    """無 Ollama 或 Ollama 連線失敗時的關鍵字降級評分（1~5 分）。"""
    cfg = cfg if cfg is not None else _safe_search_config()
    f = _safe_facts()
    start = f.get("最早可開始", "")
    duration = f.get("可實習期間", "")

    title = str(job_info.get("title") or "")
    company = str(job_info.get("company") or "")
    location = str(job_info.get("location") or "")
    desc = str(job_info.get("description") or "")

    title_low = title.lower()
    desc_low = desc.lower()
    comp_low = company.lower()

    for ex in cfg.get("exclude_companies") or []:
        ex_s = str(ex).strip().lower()
        if ex_s and ex_s in comp_low:
            return {
                "fit": 1,
                "start": start,
                "duration": duration,
                "reason": f"關鍵字評分降級：命中排除公司 ({company})",
                "gaps": "公司在 exclude_companies 清單內",
                "scoring_method": "keywords",
            }

    keywords = [str(k).strip() for k in (cfg.get("keywords") or []) if str(k).strip()]
    if not keywords:
        return {
            "fit": 3,
            "start": start,
            "duration": duration,
            "reason": "關鍵字評分降級：尚未設定 search.keywords，給予基準分 3",
            "gaps": "未設定搜尋關鍵字與本地 LLM 語意評分",
            "scoring_method": "keywords",
        }

    any_phrase_title = False
    any_phrase_desc = False
    best_title_cov = 0.0
    best_desc_cov = 0.0
    matched_title_terms: list[str] = []
    matched_desc_terms: list[str] = []

    for kw in keywords:
        kw_low = kw.lower()
        if _term_in_text(title_low, kw_low):
            any_phrase_title = True
            if kw not in matched_title_terms:
                matched_title_terms.append(kw)
        if _term_in_text(desc_low, kw_low):
            any_phrase_desc = True
            if kw not in matched_desc_terms:
                matched_desc_terms.append(kw)

        tokens = _tokenize_keyword(kw)
        if not tokens:
            continue
        t_hits = [t for t in tokens if _term_in_text(title_low, t)]
        d_hits = [t for t in tokens if _term_in_text(desc_low, t)]
        best_title_cov = max(best_title_cov, len(t_hits) / len(tokens))
        best_desc_cov = max(best_desc_cov, len(d_hits) / len(tokens))
        for t in t_hits:
            if t not in matched_title_terms:
                matched_title_terms.append(t)
        for t in d_hits:
            if t not in matched_desc_terms:
                matched_desc_terms.append(t)

    if any_phrase_title and (any_phrase_desc or best_desc_cov >= 0.5):
        fit = 5
    elif any_phrase_title:
        fit = 4
    elif best_title_cov >= 0.8 and best_desc_cov >= 0.6:
        fit = 5
    elif best_title_cov >= 0.5 and (best_desc_cov >= 0.3 or any_phrase_desc or not desc_low.strip()):
        fit = 4
    elif any_phrase_desc or best_title_cov > 0 or best_desc_cov >= 0.5:
        fit = 3
    elif best_desc_cov > 0:
        fit = 2
    else:
        fit = 1

    locations = cfg.get("locations") or []
    loc_mismatch = bool(locations and location and not _location_matches(location, locations))
    if loc_mismatch:
        fit = max(1, fit - 1)

    fit = max(1, min(5, int(fit)))
    title_str = ", ".join(matched_title_terms[:5]) or "無"
    desc_str = ", ".join(matched_desc_terms[:5]) or "無"
    reason = f"關鍵字評分降級（無 Ollama）：標題命中 [{title_str}]、JD 命中 [{desc_str}]"
    gaps = "地點與設定不完全相符；未使用本地 LLM 語意評分" if loc_mismatch else "未使用本地 LLM 語意評分（關鍵字降級）"

    return {
        "fit": fit,
        "start": start,
        "duration": duration,
        "reason": reason,
        "gaps": gaps,
        "scoring_method": "keywords",
    }


def evaluate_with_local_llm(
    job_info: dict,
    cfg: dict | None = None,
    ollama_available: bool | None = None,
) -> dict:
    """依 applykit_profile 的個人事實與搜尋設定評估契合度；無 Ollama 時降級關鍵字評分。"""
    cfg = cfg if cfg is not None else _safe_search_config()
    ans_cfg = _safe_answering_config()
    ollama_url = ans_cfg.get("ollama_url") or OLLAMA_API_URL
    ollama_model = ans_cfg.get("ollama_model") or OLLAMA_MODEL

    if ollama_available is None:
        ollama_available = ensure_ollama_running(ollama_url=ollama_url)
    if not ollama_available:
        return score_job_with_keywords(job_info, cfg)

    f = _safe_facts()
    facts_str = _safe_facts_block() or "（尚未建立詳細個人背景，僅依搜尋條件評估）"
    kw_str = ", ".join(cfg.get("keywords") or []) or "（未指定）"
    loc_str = ", ".join(cfg.get("locations") or []) or "（未限定）"
    excl_str = ", ".join(cfg.get("exclude_companies") or []) or "（無）"
    default_start = f.get("最早可開始", "")
    default_duration = f.get("可實習期間", "")

    prompt = f"""你是一名專業職涯顧問，請根據候選人背景與搜尋條件，評估以下職缺契合度（1~5 分）。

【候選人背景】：
{facts_str}

【搜尋偏好】：
- 目標關鍵字：{kw_str}
- 目標地點：{loc_str}
- 排除公司：{excl_str}

【待評估職缺】：
- 職稱：{job_info.get('title', '')}
- 公司：{job_info.get('company', '')}
- 地點：{job_info.get('location', '')}
- 職缺說明精簡 (JD)：
{str(job_info.get('description') or '')[:1500]}

【評分標準】：
5分：與候選人背景、目標關鍵字及目標地點高度符合。
4分：核心條件與目標職能相符，值得投遞。
3分：部分條件相符，可視情況投遞。
1~2分：職能不符、資格明顯落差、地點不符或屬於排除對象。

請嚴格輸出符合以下格式的 JSON（不要輸出任何 Markdown 額外說明）：
{{
  "fit": 4,
  "start": "{default_start}",
  "duration": "{default_duration}",
  "reason": "中文一句：說明命中的背景技能或目標職缺條件",
  "gaps": "中文一句：潛在落差或需留意處（無則寫無）"
}}
"""
    payload = {
        "model": ollama_model,
        "prompt": prompt,
        "format": "json",
        "stream": False,
        "options": {"temperature": 0.2},
    }

    try:
        req = urllib.request.Request(
            ollama_url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=45) as res:
            raw_output = json.loads(res.read()).get("response", "{}")
        eval_data = json.loads(raw_output)
        fit_val = max(1, min(5, int(eval_data.get("fit", 3))))
        return {
            "fit": fit_val,
            "start": str(eval_data.get("start") or default_start),
            "duration": str(eval_data.get("duration") or default_duration),
            "reason": str(eval_data.get("reason") or "符合設定的搜尋方向"),
            "gaps": str(eval_data.get("gaps") or "無明顯落差"),
            "scoring_method": "ollama",
        }
    except Exception as e:
        print(f"[Ollama 評估異常，改採關鍵字評分降級] {e}", file=sys.stderr)
        return score_job_with_keywords(job_info, cfg)


def _atomic_write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def _write_batch_to_state_fallback(output_batch: dict, state_file: Path) -> None:
    """tracker.py 不存在或無法執行時的原子性 state.json 相容寫入。"""
    now_iso = datetime.datetime.now().isoformat()
    state_data = {
        "version": 2,
        "lastRunAt": None,
        "latestBatch": None,
        "jobs": {},
        "seen": {},
        "tgIndex": {},
    }
    if state_file.exists():
        try:
            loaded = json.loads(state_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                state_data.update(loaded)
        except Exception:
            pass
    state_data.setdefault("jobs", {})
    state_data.setdefault("seen", {})

    for job in output_batch.get("jobs") or []:
        jid = str(job.get("jobId") or "")
        if not jid:
            continue
        existing = state_data["jobs"].get(jid)
        if isinstance(existing, dict):
            merged = dict(existing)
            for k, v in job.items():
                if k == "status" and existing.get("status") not in (None, "", "pending"):
                    continue
                if v not in (None, "", []):
                    merged[k] = v
            merged.setdefault("status", "pending")
            merged["updatedAt"] = now_iso
            state_data["jobs"][jid] = merged
        else:
            rec = dict(job)
            rec["jobId"] = jid
            rec.setdefault("status", "pending")
            rec.setdefault("firstSeenAt", now_iso)
            rec["updatedAt"] = now_iso
            state_data["jobs"][jid] = rec
        state_data["seen"][jid] = {"status": state_data["jobs"][jid]["status"], "at": now_iso}

    for filt in output_batch.get("filtered") or []:
        jid = str(filt.get("jobId") or "")
        if jid and jid not in state_data["jobs"]:
            state_data["seen"][jid] = {"status": "filtered", "why": filt.get("why", ""), "at": now_iso}

    state_data["lastRunAt"] = now_iso
    state_data["latestBatch"] = now_iso
    _atomic_write_json(state_file, state_data)


def save_batch_to_tracker(
    output_batch: dict,
    batch_file: Path | None = None,
    state_file: Path | None = None,
    tracker_py: Path | None = None,
    notify: bool = True,
) -> None:
    """將巡查批次寫入 batch-input.json 並交給 tracker.py（或回退寫入 state.json）。"""
    bf = batch_file or BATCH_INPUT_FILE
    sf = state_file or STATE_FILE
    tp = tracker_py or JOBS_TG_PY

    _atomic_write_json(bf, output_batch)
    print(f"已儲存結果至 {bf}")

    if tp.exists():
        try:
            subprocess.run([PYTHON_BIN, str(tp), "add-batch", str(bf)], check=True)
            if notify and output_batch.get("jobs"):
                subprocess.run([PYTHON_BIN, str(tp), "post"], check=False)
            return
        except Exception as e:
            print(f"[警告] 呼叫 {tp.name} 失敗，改以相容模式寫入 {sf}: {e}", file=sys.stderr)

    _write_batch_to_state_fallback(output_batch, sf)
    print(f"已以原子寫入更新狀態檔 {sf}")


def _normalize_job_channels(job: dict) -> dict:
    """正規化單一職缺的通道欄位（applyType / externalUrl / easyApply / channels）。"""
    out = dict(job)
    raw_channels = out.get("channels")
    channels: list[str] = []
    if isinstance(raw_channels, dict):
        for ch in ("external", "easy"):
            if raw_channels.get(ch):
                channels.append(ch)
    elif isinstance(raw_channels, (list, tuple, set)):
        for ch in raw_channels:
            c = str(ch).strip().lower()
            if c in ("external", "easy") and c not in channels:
                channels.append(c)

    apply_type = str(out.get("applyType") or out.get("apply_type") or "").strip().lower()
    ext_url = str(out.get("externalUrl") or out.get("external_url") or out.get("atsUrl") or "").strip()
    is_easy = bool(out.get("easyApply") or out.get("easy_apply"))

    if apply_type in ("both", "dual", "easy+external", "external+easy"):
        for ch in ("external", "easy"):
            if ch not in channels:
                channels.append(ch)
    elif apply_type == "external" and "external" not in channels:
        channels.append("external")
    elif apply_type == "easy" and "easy" not in channels:
        channels.append("easy")

    if ext_url and "external" not in channels:
        channels.append("external")
    if is_easy and "easy" not in channels:
        channels.append("easy")

    if not channels:
        url_low = str(out.get("url") or "").lower()
        if url_low and "linkedin.com" not in url_low:
            channels.append("external")
        else:
            channels.append("easy")

    if not apply_type or apply_type in ("both", "dual", "easy+external", "external+easy"):
        apply_type = channels[0]

    out["channels"] = channels
    out["applyType"] = apply_type
    if ext_url:
        out["externalUrl"] = ext_url
    return out


def _merge_candidate(existing: dict, incoming: dict) -> dict:
    merged = dict(existing)
    for k, v in incoming.items():
        if k == "channels":
            continue
        if v not in (None, "", []):
            merged[k] = v
    chs = list(existing.get("channels") or [])
    for ch in incoming.get("channels") or []:
        if ch not in chs:
            chs.append(ch)
    merged["channels"] = chs
    return merged


def run_scan(
    dry_run: bool = False,
    limit: int | None = None,
    pages: int = 2,
    api_only: bool = False,
    fetcher=None,
    cfg: dict | None = None,
    known_ids: set[str] | None = None,
    ollama_available: bool | None = None,
    notify: bool = True,
    state_file: Path | None = None,
    batch_file: Path | None = None,
) -> dict:
    """執行一次巡查與評分流程；可被 scan.py 與離線測試直接呼叫。"""
    cfg = cfg if cfg is not None else _safe_search_config()
    ans_cfg = _safe_answering_config()
    target_count = int(limit if limit is not None else (cfg.get("daily_limit") or 20))
    min_fit = int(cfg.get("min_fit") or 4)
    keywords = [str(k).strip() for k in (cfg.get("keywords") or []) if str(k).strip()]
    locations = [str(l).strip() for l in (cfg.get("locations") or []) if str(l).strip()]

    if ollama_available is None:
        ollama_available = ensure_ollama_running(
            dry_run=dry_run,
            ollama_url=ans_cfg.get("ollama_url"),
        )

    print(
        f"[{datetime.datetime.now().strftime('%H:%M:%S')}] "
        f"開始巡查流程（評分模式：{'Ollama' if ollama_available else '關鍵字降級'}）..."
    )

    known = set(known_ids) if known_ids is not None else get_known_job_ids(state_file=state_file)
    print(f"已記錄看過的職缺數: {len(known)}")

    if not keywords and fetcher is None:
        print("[提示] profile.yaml 尚未設定 search.keywords，無法執行搜尋；請先執行 setup.py。")
        return {
            "jobs": [],
            "filtered": [],
            "all_evaluated": [],
            "scoring_mode": "ollama" if ollama_available else "keywords",
            "source": "none",
            "config": cfg,
        }

    discovered: dict[str, dict] = {}
    filtered_list: list[dict] = []
    evaluated_jobs: list[dict] = []
    source_used = "fetcher" if fetcher is not None else ("api" if api_only else "chrome")

    raw_candidates: list[dict] = []

    if fetcher is not None:
        fetched = fetcher(cfg, known)
        if isinstance(fetched, dict):
            for jid, item in fetched.items():
                entry = dict(item)
                entry.setdefault("jobId", str(jid))
                raw_candidates.append(entry)
        elif isinstance(fetched, list):
            raw_candidates.extend(dict(item) for item in fetched)
    else:
        use_api = api_only
        if not use_api:
            try:
                import chrome_search
                if dry_run and not chrome_search.chrome_ready():
                    print("[Chrome 搜尋] 專用 Chrome 未開啟，--dry-run 不自動啟動瀏覽器，改試公開 API")
                    use_api = True
                else:
                    chrome_jobs, status = chrome_search.scan(
                        keywords,
                        known,
                        pages=pages,
                        days=14,
                        log=lambda m: print(m, flush=True),
                    )
                    print(f"[Chrome 搜尋] 狀態 {status}，新職缺 {len(chrome_jobs)} 個")
                    if status != "ok" and not chrome_jobs:
                        print("[Chrome 搜尋] 不可用，改試公開 API")
                        use_api = True
                    else:
                        for jid, c in chrome_jobs.items():
                            entry = dict(c)
                            entry.setdefault("jobId", str(jid))
                            raw_candidates.append(entry)
            except Exception as e:
                print(f"[Chrome 搜尋] 無法連線 ({e})，改試公開 API")
                use_api = True

        if use_api:
            source_used = "api"
            search_locs = locations or [""]
            max_offset = max(0, (pages - 1) * 25)
            current_offset = 0
            while len(discovered) < max(target_count * 2, 20) and current_offset <= max_offset:
                print(f"\n[搜尋輪次] 抓取公開職缺清單 (offset={current_offset})...")
                for kw in keywords:
                    for loc in search_locs:
                        items = fetch_job_listings(kw, location=loc, start=current_offset)
                        for item in items:
                            jid = str(item["jobId"])
                            if jid in known:
                                continue
                            norm = _normalize_job_channels(item)
                            if jid in discovered:
                                discovered[jid] = _merge_candidate(discovered[jid], norm)
                            else:
                                discovered[jid] = norm
                        time.sleep(0.3)
                if not discovered:
                    break
                current_offset += 25

            for jid, item in discovered.items():
                detail = fetch_job_detail(jid)
                time.sleep(0.3)
                if detail:
                    item.update(detail)
                    item = _normalize_job_channels(item)
                raw_candidates.append(item)

    # 合併去重（同 jobId 若多次出現可保留多通道資訊）
    deduped_candidates: dict[str, dict] = {}
    for raw in raw_candidates:
        jid = str(raw.get("jobId") or raw.get("job_id") or "").strip()
        if not jid or jid in known:
            continue
        raw["jobId"] = jid
        norm = _normalize_job_channels(raw)
        if jid in deduped_candidates:
            deduped_candidates[jid] = _merge_candidate(deduped_candidates[jid], norm)
        else:
            deduped_candidates[jid] = norm

    for jid, c in deduped_candidates.items():
        excluded, why = is_locally_excluded(
            c.get("title", ""),
            c.get("company", ""),
            c.get("location", ""),
            cfg=cfg,
        )
        if excluded:
            filtered_list.append({
                "jobId": jid,
                "title": c.get("title", ""),
                "company": c.get("company", ""),
                "why": why,
            })
            continue

        desc = str(c.get("description") or "")
        if fetcher is None and not desc.strip():
            filtered_list.append({
                "jobId": jid,
                "title": c.get("title", ""),
                "company": c.get("company", ""),
                "why": "無法取得詳細 JD",
            })
            continue

        eval_res = evaluate_with_local_llm(c, cfg=cfg, ollama_available=ollama_available)
        fit_score = int(eval_res["fit"])
        if fit_score >= min_fit:
            job_entry = {
                "jobId": jid,
                "title": c.get("title", ""),
                "company": c.get("company", ""),
                "location": c.get("location", ""),
                "url": c.get("url") or f"https://www.linkedin.com/jobs/view/{jid}/",
                "applyType": c.get("applyType", "easy"),
                "channels": c.get("channels", [c.get("applyType", "easy")]),
                "start": eval_res.get("start", ""),
                "duration": eval_res.get("duration", ""),
                "fit": fit_score,
                "reason": eval_res.get("reason", ""),
                "gaps": eval_res.get("gaps", ""),
                "scoringMethod": eval_res.get("scoring_method", "keywords"),
                "flags": [f"本地巡查 ({eval_res.get('scoring_method', 'keywords')})"],
                "postedAgo": c.get("postedAgo", ""),
            }
            if c.get("externalUrl"):
                job_entry["externalUrl"] = c["externalUrl"]
            if c.get("easyApply") is not None:
                job_entry["easyApply"] = c["easyApply"]
            evaluated_jobs.append(job_entry)
            print(f"  -> ✅ Fit {fit_score}: {c.get('company', '')} - {c.get('title', '')}")
        else:
            filtered_list.append({
                "jobId": jid,
                "title": c.get("title", ""),
                "company": c.get("company", ""),
                "why": f"契合度低於門檻 ({fit_score} < {min_fit})",
            })

    prefer_ext = bool(cfg.get("prefer_external_ats", True))

    def _sort_key(j: dict) -> tuple:
        chs = j.get("channels") or [j.get("applyType", "easy")]
        has_ext = "external" in chs
        has_easy = "easy" in chs
        pref_rank = (0 if has_ext else 1) if prefer_ext else (0 if has_easy else 1)
        return (-int(j.get("fit") or 0), pref_rank)

    evaluated_jobs.sort(key=_sort_key)
    final_jobs = evaluated_jobs[:target_count] if target_count >= 0 else evaluated_jobs

    print("\n==========================================")
    print(f"巡查完成！共篩選出 {len(final_jobs)} 個符合條件（fit >= {min_fit}）的職缺。")
    print("==========================================")

    output_batch = {
        "jobs": final_jobs,
        "filtered": filtered_list,
    }

    if dry_run:
        print("[DRY RUN] 不寫入 batch-input.json / state.json，不通知，不送出。")
        if final_jobs:
            print(json.dumps(final_jobs[:5], indent=2, ensure_ascii=False))
    else:
        save_batch_to_tracker(
            output_batch,
            batch_file=batch_file,
            state_file=state_file,
            notify=notify,
        )

    return {
        "jobs": final_jobs,
        "filtered": filtered_list,
        "all_evaluated": evaluated_jobs,
        "scoring_mode": "ollama" if ollama_available else "keywords",
        "source": source_used,
        "config": cfg,
    }


def main():
    parser = argparse.ArgumentParser(description="LinkedIn 本地職缺巡查與評分 (0 雲端 Token)")
    parser.add_argument("--dry-run", action="store_true", help="僅測試，不寫入檔案與發送通知")
    parser.add_argument("--limit", type=int, default=None, help="最多挑選的職缺數量（預設讀 profile daily_limit）")
    parser.add_argument("--pages", type=int, default=2, help="Chrome 搜尋每個關鍵字翻幾頁 (預設 2)")
    parser.add_argument("--api-only", action="store_true", help="不用 Chrome，只用公開 API")
    args = parser.parse_args()

    run_scan(
        dry_run=args.dry_run,
        limit=args.limit,
        pages=args.pages,
        api_only=args.api_only,
    )


if __name__ == "__main__":
    main()
