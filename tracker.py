#!/usr/bin/env python3
"""applykit 職缺投遞狀態機與追蹤工具。

所有狀態檔（state.json、鎖檔、清單與追蹤表）一律存放在
`applykit_profile.APPLYKIT_DIR`（預設 `~/.applykit/`，可用環境變數
`APPLYKIT_DIR` 覆蓋），不寫入程式碼目錄，也不依賴 Telegram 或個人雲端 vault。

用法：
  tracker.py check                         檢查資料目錄、狀態與 webhook 設定
  tracker.py lock                          等待佇列鎖結束後建立 run.lock
  tracker.py unlock                        刪除 run.lock
  tracker.py known                         列出已記錄的 jobId（一行一個）
  tracker.py add-batch <batch.json>        併入新一批職缺到 state.json，寫入清單
  tracker.py post [--quiet]                發送最新一輪摘要通知（有設定 webhook 才發，否則安靜結束）
  tracker.py show <編號|jobId>             印出單一職缺完整紀錄（JSON）
  tracker.py queue-ids [--pending-only]    列出待投遞／可重試佇列的 jobId
  tracker.py dupe-check <編號|jobId>       檢查公司層級去重（違規 exit 2）
  tracker.py claim <jobId> <owner>         多工投遞前認領職缺（已被認領或結案 exit 1）
  tracker.py mark <編號|jobId> <狀態> [說明]
      狀態：applied / applied_manually / already_applied / skipped /
            closed / needs_account / needs_user / failed（退回 pending）
  tracker.py set-answers <編號|jobId> --file <答案.json>
                                           寫入擬定答案並將狀態改為 needs_answers
  tracker.py track <編號|jobId> <階段> [說明] [--quiet]
      階段：已投遞 / 已讀 / 測驗 / 面試 / 錄取 / 未錄取 / 撤回
  tracker.py applied-list                  印出已投遞職缺清單（JSON）
  tracker.py tracker [--send]              重寫 tracker.md 並印出摘要（--send 選配通知）
  tracker.py accounts [--send]             列出需要建帳號的職缺（--send 選配通知）
  tracker.py say [文字 | --file F]         透過選配 webhook 傳送文字通知

編號為最新一輪的 1..N；前幾輪可用「<batch>#<num>」或直接使用 jobId。
"""

import fcntl
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

import applykit_profile  # noqa: E402

RETRY_DAYS = 14
EXPIRE_DAYS = 7
DAILY_APPLY_LIMIT = 20
FOLLOW_UP_DAYS = 14
LOCK_WAIT = 20 * 60
CLAIM_TTL = 30 * 60

STATUS_LABEL = {
    "pending": "待決定",
    "applied": "已投遞",
    "applied_manually": "手動已投遞",
    "already_applied": "之前已投遞",
    "skipped": "跳過",
    "closed": "已停止收件",
    "expired": f"{EXPIRE_DAYS} 天未決定已封存",
    "needs_account": "需要登入或建立帳號",
    "needs_answers": "有新題目待確認答案",
    "needs_user": "需要人工處理",
    "failed": "執行失敗，退回待處理",
    "filtered": "不符合條件",
}
TERMINAL = {"applied", "applied_manually", "already_applied", "skipped", "closed", "expired", "filtered"}
NEEDS = {"needs_account", "needs_answers", "needs_user"}
OPEN = {"pending"} | NEEDS
APPLIED = {"applied", "applied_manually", "already_applied"}
MARKABLE = set(STATUS_LABEL) - {"pending", "needs_answers", "filtered", "expired"}

# 投遞之後的追蹤階段，依進度排序
STAGES = ["已投遞", "已讀", "測驗", "面試", "錄取", "未錄取", "撤回"]
STAGE_DONE = {"錄取", "未錄取", "撤回"}
INTERVIEWED = {"面試", "錄取"}

# 公司層級去重：同一天同一家公司最多投遞筆數
SAME_DAY_CAP = 2
DUPE_OK = set()

# 公司名在不同職缺上常見的法人／地區／通用後綴，比對前先去除
_CO_DROP = {
    "the", "pte", "ltd", "limited", "inc", "llc", "plc", "group", "holdings",
    "company", "co", "corporation", "corp", "technologies", "technology",
    "international", "singapore", "sg", "asia", "apac", "global",
}


def data_dir() -> Path:
    """動態取得 applykit 資料目錄（支援運行中覆蓋 APPLYKIT_DIR 環境變數）。"""
    env = os.environ.get("APPLYKIT_DIR", "").strip()
    if env:
        return Path(env).expanduser()
    return applykit_profile.APPLYKIT_DIR


def state_path() -> Path:
    return data_dir() / "state.json"


def state_lock_path() -> Path:
    return data_dir() / "state.lock"


def run_lock_path() -> Path:
    return data_dir() / "run.lock"


def queue_lock_path() -> Path:
    return data_dir() / "queue.lock"


def list_dir() -> Path:
    return data_dir() / "lists"


def apply_log_path() -> Path:
    return data_dir() / "apply_log.md"


def tracker_path() -> Path:
    return data_dir() / "tracker.md"


def is_quiet() -> bool:
    return os.environ.get("JOBS_QUIET") == "1"


def now() -> datetime:
    return datetime.now().astimezone()


def now_iso() -> str:
    return now().isoformat(timespec="seconds")


def load_json(path: Path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def save_json(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def empty_state() -> dict:
    return {"version": 1, "lastRunAt": None, "latestBatch": None, "jobs": {}}


def read_state() -> dict:
    return load_json(state_path()) or empty_state()


def _sync_db_optional(job: dict):
    """選配同步到 SQLite db_manager；測試隔離或無 profile.yaml 時安全略過。"""
    if os.environ.get("APPLYKIT_DIR") and not os.environ.get("APPLYKIT_SYNC_DB"):
        return
    if not (BASE_DIR / "jobs.db").exists() or not applykit_profile.PROFILE_PATH.exists():
        return
    try:
        from db_manager import upsert_job
        upsert_job(job)
    except Exception:
        pass


def get_webhook_url() -> str:
    """讀取選配通知 webhook URL；未設定或 profile 尚未建立時回空字串。"""
    env_url = os.environ.get("APPLYKIT_WEBHOOK_URL", "").strip()
    if env_url:
        return env_url
    current_dir = data_dir()
    profile_override = os.environ.get("APPLYKIT_PROFILE", "").strip()
    if current_dir == applykit_profile.APPLYKIT_DIR and (
        not profile_override or Path(profile_override) == applykit_profile.PROFILE_PATH
    ):
        return applykit_profile.webhook_url()
    profile_file = Path(profile_override) if profile_override else (current_dir / "profile.yaml")
    if not profile_file.is_file():
        return ""
    try:
        import yaml
        data = yaml.safe_load(profile_file.read_text(encoding="utf-8")) or {}
        return str((data.get("notifications") or {}).get("webhook_url") or "").strip()
    except Exception:
        return ""


def send(text: str, *, event: str = "", quiet: bool = False) -> bool:
    """透過選配 webhook 發送通知；預設關閉，失敗只記 stderr 不中斷狀態機。"""
    if quiet or is_quiet():
        return False
    url = get_webhook_url()
    if not url:
        return False
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        print(f"[警告] webhook URL 格式無效，略過通知", file=sys.stderr)
        return False
    payload = {"text": text, "source": "applykit", "timestamp": now_iso()}
    if event:
        payload["event"] = event
    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json; charset=utf-8", "User-Agent": "applykit-tracker/1.0"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            resp.read()
        return True
    except Exception as e:
        print(f"[警告] webhook 發送失敗：{e}", file=sys.stderr)
        return False


@contextmanager
def locked_state():
    """讀改寫整段持有檔案鎖；中途出錯就不存檔。"""
    lock_p = state_lock_path()
    lock_p.parent.mkdir(parents=True, exist_ok=True)
    lock_p.touch(exist_ok=True)
    with open(lock_p, "r+", encoding="utf-8") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            state = read_state()
            yield state
            save_json(state_path(), state)
            try:
                write_tracker(state)
            except Exception as e:
                print(f"（略過）追蹤表未更新：{e}", file=sys.stderr)
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


# ── 職缺解析與紀錄 ──────────────────────────────────────────────────────────

def label(state: dict, job: dict) -> str:
    latest = (state.get("latestBatch") or {}).get("runId")
    b = job.get("batch") or "ext"
    n = job.get("num") or job.get("jobId") or "ext"
    return str(n) if b == latest else f"{b}#{n}"


def resolve(state: dict, key) -> dict:
    key = str(key).strip().lstrip("#")
    jobs = state["jobs"]
    if key in jobs:
        return jobs[key]
    latest = (state.get("latestBatch") or {}).get("runId")
    batch, _, num = key.rpartition("#")
    batch = batch or latest
    for job in jobs.values():
        if job.get("batch") == batch and str(job.get("num")) == num:
            return job
    raise SystemExit(f"找不到職缺 {key}")


def apply_kind(job: dict) -> str:
    if job.get("applyType") == "easy":
        return "一鍵應徵"
    return "外部網站" + (f"（{job['applyHost']}）" if job.get("applyHost") else "")


def unanswered(job: dict) -> bool:
    return any(
        "請你回覆" in str(qa.get("a", "")) or applykit_profile.ASK_USER in str(qa.get("a", ""))
        for qa in job.get("answers") or []
    )


def item_text(state: dict, job: dict) -> str:
    fit = max(0, min(5, int(job.get("fit") or 0)))
    meta = [job.get("location"), apply_kind(job), job.get("start"), job.get("duration")]
    lines = [
        f"【{label(state, job)}】{job.get('title', '')}｜{job.get('company', '')}",
        "｜".join(x for x in meta if x),
        f"契合度 {'★' * fit}{'☆' * (5 - fit)}：{job.get('reason', '')}",
    ]
    if job.get("gaps"):
        lines.append(f"缺口：{job['gaps']}")
    if job.get("flags"):
        lines.append("注意：" + "、".join(job["flags"]))
    if job.get("url"):
        lines.append(job["url"])
    status = job.get("status")
    if status == "needs_account":
        lines += ["", f"⚠️ {job.get('note') or '此網站需要登入或建立帳號'}",
                  "請在瀏覽器登入或建好帳號，下次投遞將自動重試。"]
    elif status == "needs_answers":
        lines += ["", "表單有待確認題目："]
        for n, qa in enumerate(job.get("answers") or [], 1):
            lines += [f"Q{n}. {qa.get('q', '')}", f"A{n}. {qa.get('a', '')}"]
    elif status == "needs_user":
        lines += ["", f"⚠️ {job.get('note') or '需要人工處理'}",
                  "若已自行完成投遞，請使用 mark <id> applied_manually 標記。"]
    elif status == "pending" and job.get("note"):
        lines += ["", f"上次未成功：{job['note']}"]
    return "\n".join(lines)


def list_file(state: dict, job=None):
    batch = state.get("latestBatch") or {}
    if job is not None and job.get("batch") != batch.get("runId"):
        return Path(job["listFile"]) if job.get("listFile") else None
    return Path(batch["listFile"]) if batch.get("listFile") else None


def append_list_log(path, line: str):
    if not path or not path.exists():
        return
    body = path.read_text(encoding="utf-8")
    if "## 處理紀錄" not in body:
        body = body.rstrip("\n") + "\n\n## 處理紀錄\n"
    body = body.rstrip("\n") + f"\n- {now().strftime('%m-%d %H:%M')} {line}\n"
    path.write_text(body, encoding="utf-8")


def append_apply_log(job: dict, status: str):
    log_p = apply_log_path()
    log_p.parent.mkdir(parents=True, exist_ok=True)
    clean = lambda s: str(s or "").replace("|", "／").replace("\n", " ")
    row = (
        f"| {now().strftime('%Y-%m-%d')} | {clean(job.get('company'))} | {clean(job.get('title'))} | "
        f"{clean(apply_kind(job))} | {STATUS_LABEL[status]} | {job.get('url', '')} |\n"
    )
    if not log_p.exists():
        log_p.write_text(
            "# 投遞紀錄\n\n| 日期 | 公司 | 職位 | 方式 | 狀態 | 連結 |\n|---|---|---|---|---|---|\n",
            encoding="utf-8",
        )
    with log_p.open("a", encoding="utf-8") as fh:
        fh.write(row)


# ── 投遞追蹤階段 ──────────────────────────────────────────────────────────

def set_stage(job: dict, stage: str, note=None) -> bool:
    """更新投遞後的階段；階段有變才記進 stageHistory。回傳是否變更。"""
    if stage not in STAGES:
        raise SystemExit(f"不認得的階段 {stage}，可用：{'、'.join(STAGES)}")
    changed = job.get("stage") != stage
    ts = now_iso()
    job["stage"], job["stageAt"] = stage, ts
    if note:
        job["stageNote"] = note
    if changed:
        job.setdefault("stageHistory", []).append({"stage": stage, "at": ts, "note": note or None})
    return changed


def _parse_dt(iso):
    if not iso:
        return None
    try:
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=now().tzinfo)
        return dt
    except Exception:
        return None


def days_since(iso):
    dt = _parse_dt(iso)
    return (now() - dt).days if dt else None


def next_step(job: dict) -> str:
    stage = job.get("stage") or "已投遞"
    note = f"：{job['stageNote']}" if job.get("stageNote") else ""
    if stage in STAGE_DONE:
        return "—"
    if stage in ("測驗", "面試"):
        return ("做線上測驗" if stage == "測驗" else "準備面試") + note
    quiet = days_since(job.get("stageAt") or job.get("appliedAt")) or 0
    return f"{quiet} 天沒消息，可以跟進" if quiet >= FOLLOW_UP_DAYS else "等回覆"


def tracked(state: dict):
    jobs = list(state["jobs"].values())
    applied = sorted(
        (j for j in jobs if j.get("status") in APPLIED),
        key=lambda j: j.get("appliedAt") or j.get("updatedAt") or "",
        reverse=True,
    )
    waiting = [j for j in jobs if j.get("status") in NEEDS]
    pending = [j for j in jobs if j.get("status") == "pending"]
    return applied, waiting, pending


def stage_counts(applied: list) -> str:
    counts = {s: 0 for s in STAGES}
    for j in applied:
        st = j.get("stage") or "已投遞"
        counts[st] = counts.get(st, 0) + 1
    return "、".join(f"{s} {n}" for s, n in counts.items() if n) or "無"


def write_tracker(state: dict):
    """將追蹤表整份重寫到 APPLYKIT_DIR/tracker.md。"""
    applied, waiting, pending = tracked(state)
    cell = lambda s: str(s or "").replace("|", "／").replace("\n", " ")
    lines = [
        "# 投遞追蹤",
        "",
        f"更新：{now().strftime('%Y-%m-%d %H:%M')}（tracker.py 自動產生，手改會被蓋掉；可用 tracker.py track 修改階段）",
        "",
        "## 總覽",
        "",
        f"- 已投遞 {len(applied)} 個：{stage_counts(applied)}",
        f"- 待處理 {len(waiting)} 個，待決定 {len(pending)} 個",
        "",
    ]
    if waiting:
        lines += ["## 待處理", "", "| 公司 | 職位 | 狀態 | 連結 |", "|---|---|---|---|"]
        for j in waiting:
            why = STATUS_LABEL[j["status"]] + (f"：{j['note']}" if j.get("note") else "")
            j_url = j.get("url") or (f"https://www.linkedin.com/jobs/view/{j['jobId']}/" if j.get("jobId") else "")
            lines.append(f"| {cell(j.get('company'))} | {cell(j.get('title'))} | {cell(why)} | {j_url} |")
        lines.append("")
    lines += [
        "## 已投遞",
        "",
        "| 投遞日 | 公司 | 職位 | 方式 | 階段 | 階段更新 | 下一步 | 連結 |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for j in applied:
        day = (j.get("appliedAt") or "")[:10] or "之前"
        j_url = j.get("url") or (f"https://www.linkedin.com/jobs/view/{j['jobId']}/" if j.get("jobId") else "")
        lines.append(
            f"| {day} | {cell(j.get('company'))} | {cell(j.get('title'))} | {cell(apply_kind(j))} | "
            f"{j.get('stage') or '已投遞'} | {(j.get('stageAt') or '')[:10]} | {cell(next_step(j))} | {j_url} |"
        )
    if not applied:
        lines.append("| — | 尚無紀錄 | | | | | | |")
    t_path = tracker_path()
    t_path.parent.mkdir(parents=True, exist_ok=True)
    t_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


# ── 公司層級去重 ──────────────────────────────────────────────────────────

def _co_tokens(name) -> list:
    words = re.findall(r"[0-9a-z]+|[\u4e00-\u9fff]+", (name or "").lower())
    kept = [w for w in words if w not in _CO_DROP]
    return kept or words


def _same_company(a, b) -> bool:
    ta, tb = _co_tokens(a), _co_tokens(b)
    if not ta or not tb:
        return False
    n = min(len(ta), len(tb))
    return ta[:n] == tb[:n]


def _reached_interview(job: dict) -> list:
    """這個職缺是否曾達面試或錄取（含 stageHistory）。"""
    stages = [h.get("stage") for h in job.get("stageHistory", [])] + [job.get("stage")]
    return [st for st in stages if st in INTERVIEWED]


def company_dupes(state: dict, job: dict, today=None) -> list:
    """不該再投這家公司的理由。回傳 [(jobId, 那筆紀錄, 原因), ...]，空串列代表可以投。"""
    me = job.get("company")
    if not me or (_co_tokens(me) and _co_tokens(me)[0] in DUPE_OK):
        return []
    today = today or now().date().isoformat()
    out, same_day = [], []
    for jid, other in state.get("jobs", {}).items():
        if jid == job.get("jobId") or not _same_company(me, other.get("company")):
            continue
        hit = _reached_interview(other)
        if hit:
            out.append((jid, other, hit[-1]))
            continue
        if other.get("status") not in APPLIED:
            continue
        when = (other.get("appliedAt") or "")[:10]
        if when and when < today:
            out.append((jid, other, "投過"))
        elif when == today:
            same_day.append((jid, other, "今天投過"))
    if len(same_day) >= SAME_DAY_CAP:
        out.extend(same_day)
    out.sort(key=lambda t: (t[2] not in INTERVIEWED, -(len(t[1].get("appliedAt") or ""))))
    return out


def dupe_note(dupes: list) -> str:
    bits = []
    for _, other, why in dupes[:3]:
        when = (other.get("stageAt") if why in INTERVIEWED else other.get("appliedAt")) or ""
        bits.append(f"{why}：{other.get('title')}（{when[:10]}）")
    return "、".join(bits)


# ── 清單與佇列 ────────────────────────────────────────────────────────────

def write_list_file(path: Path, run_id: str, jobs: list, filtered: list):
    path.parent.mkdir(parents=True, exist_ok=True)
    n_easy = sum(1 for j in jobs if j.get("applyType") == "easy")
    lines = [
        f"# LinkedIn 職缺清單 {now().strftime('%Y-%m-%d')}（批次 {run_id}）",
        "",
        f"共 {len(jobs)} 個（一鍵應徵 {n_easy}、外部網站 {len(jobs) - n_easy}）。"
        f"另外看過但不符合的 {len(filtered)} 個列在最後。",
        "",
    ]
    for job in jobs:
        fit = int(job.get("fit") or 0)
        meta = "｜".join(x for x in [job.get("location"), apply_kind(job), job.get("start"), job.get("duration")] if x)
        lines += [
            f"## {job['num']}. {job.get('title', '')}｜{job.get('company', '')}",
            f"- {meta}",
            f"- 契合度：{'★' * fit}{'☆' * (5 - fit)} — {job.get('reason', '')}",
        ]
        if job.get("gaps"):
            lines.append(f"- 缺口：{job['gaps']}")
        if job.get("flags"):
            lines.append(f"- 注意：{'、'.join(job['flags'])}")
        lines += [f"- 連結：{job.get('url', '')}", ""]
    if filtered:
        lines += ["## 看過但不符合", ""]
        lines += [f"- {f.get('title', '')}｜{f.get('company', '')} — {f.get('why', '')}" for f in filtered]
        lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")


def queue_ids(state: dict, limit=DAILY_APPLY_LIMIT) -> list:
    """回傳待投遞佇列 jobId（最新批次 pending 優先，加上近 RETRY_DAYS 天內待重試項目）。"""
    batch = state.get("latestBatch") or {}
    ids = [
        jid for jid in batch.get("order", [])
        if jid in state["jobs"] and state["jobs"][jid].get("status") == "pending"
    ]
    for job in sorted(state["jobs"].values(), key=lambda j: j.get("firstSeenAt") or ""):
        fresh = (days_since(job.get("firstSeenAt")) or 0) <= RETRY_DAYS
        if job["jobId"] not in ids and fresh and (
            job.get("status") in ("pending", "needs_account")
            or (job.get("status") == "needs_answers" and not unanswered(job))
        ):
            ids.append(job["jobId"])
    return ids[:limit] if limit else ids


# ── 核心子命令 ────────────────────────────────────────────────────────────

def cmd_check(_args):
    ddir = data_dir()
    sp = state_path()
    state = read_state()
    applied, waiting, pending = tracked(state)
    total = len(state.get("jobs", {}))
    wh_url = get_webhook_url()
    wh_desc = f"configured ({urllib.parse.urlparse(wh_url).netloc or 'invalid'})" if wh_url else "off"
    print(f"data_dir={ddir} exists={ddir.exists()}")
    print(f"state_file={sp} exists={sp.exists()} total={total} pending={len(pending)} needs={len(waiting)} applied={len(applied)}")
    print(f"webhook={wh_desc} locks: run_lock={run_lock_path().exists()} queue_lock={queue_lock_path().exists()}")


def cmd_known(_args):
    for jid in read_state()["jobs"]:
        print(jid)


def cmd_add_batch(args):
    if not args:
        raise SystemExit("用法：add-batch <batch.json>")
    data = json.loads(Path(args[0]).read_text(encoding="utf-8"))
    new_jobs, filtered = list(data.get("jobs") or []), list(data.get("filtered") or [])
    ldir = list_dir()
    ldir.mkdir(parents=True, exist_ok=True)
    with locked_state() as state:
        jobs = state["jobs"]
        stamp = now()
        expired = 0
        for job in jobs.values():
            if job.get("status") == "pending" and job.get("firstSeenAt"):
                seen_dt = _parse_dt(job["firstSeenAt"])
                if seen_dt and (stamp - seen_dt) > timedelta(days=EXPIRE_DAYS):
                    job["status"], job["updatedAt"] = "expired", now_iso()
                    expired += 1

        run_id = stamp.strftime("%m%d")
        if any(j.get("batch") == run_id for j in jobs.values()):
            run_id = stamp.strftime("%m%d-%H%M")
        if any(j.get("batch") == run_id for j in jobs.values()):
            seq = 2
            while any(j.get("batch") == f"{run_id}-{seq}" for j in jobs.values()):
                seq += 1
            run_id = f"{run_id}-{seq}"

        path = ldir / f"{stamp.strftime('%Y-%m-%d')}.md"
        if path.exists():
            path = ldir / f"{stamp.strftime('%Y-%m-%d-%H%M')}.md"
        if path.exists():
            seq = 2
            while (ldir / f"{stamp.strftime('%Y-%m-%d-%H%M')}-{seq}.md").exists():
                seq += 1
            path = ldir / f"{stamp.strftime('%Y-%m-%d-%H%M')}-{seq}.md"

        added = []
        for raw in sorted(new_jobs, key=lambda j: -int(j.get("fit") or 0)):
            jid = str(raw["jobId"])
            if jid in jobs:
                continue
            job = dict(
                raw,
                jobId=jid,
                num=len(added) + 1,
                batch=run_id,
                status="pending",
                version=1,
                firstSeenAt=now_iso(),
                updatedAt=now_iso(),
                listFile=str(path),
            )
            job.setdefault("url", f"https://www.linkedin.com/jobs/view/{jid}/")
            jobs[jid] = job
            added.append(job)

        new_filtered = []
        for raw in filtered:
            jid = str(raw.get("jobId") or "")
            if jid and jid not in jobs:
                new_filtered.append(raw)
                jobs[jid] = {
                    "jobId": jid,
                    "title": raw.get("title"),
                    "company": raw.get("company"),
                    "status": "filtered",
                    "why": raw.get("why"),
                    "batch": run_id,
                    "firstSeenAt": now_iso(),
                    "updatedAt": now_iso(),
                }

        state["lastRunAt"] = now_iso()
        if added:
            write_list_file(path, run_id, added, new_filtered)
            state["latestBatch"] = {
                "runId": run_id,
                "createdAt": now_iso(),
                "listFile": str(path),
                "order": [j["jobId"] for j in added],
            }
        for j in added:
            _sync_db_optional(j)
        for j in new_filtered:
            _sync_db_optional(jobs[str(j["jobId"])])
    print(
        f"批次 {run_id}：新增 {len(added)} 個、不符合 {len(new_filtered)} 個、過期收起 {expired} 個"
        + (f"；清單 {path}" if added else "；沒有新職缺，未建清單")
    )


def cmd_show(args):
    if not args:
        raise SystemExit("用法：show <編號|jobId>")
    state = read_state()
    job = resolve(state, args[0])
    print(json.dumps(dict(job, label=label(state, job)), ensure_ascii=False, indent=2))


def cmd_queue_ids(args):
    state = read_state()
    ids = queue_ids(state)
    if "--pending-only" in args:
        ids = [j for j in ids if state["jobs"][j].get("status") == "pending"]
    print(" ".join(ids))


def cmd_dupe_check(args):
    if not args:
        raise SystemExit("用法：dupe-check <編號|jobId>")
    state = read_state()
    job = resolve(state, args[0])
    dupes = company_dupes(state, job)
    if not dupes:
        print(f"可以投：{job.get('company')} 之前沒投過、也沒面試過")
        sys.exit(0)
    head = "面試過的公司" if dupes[0][2] in INTERVIEWED else "之前投過"
    print(f"不要投（{head}）：{job.get('company')} — {dupe_note(dupes)}")
    sys.exit(2)


def cmd_mark(args):
    if len(args) < 2:
        raise SystemExit("用法：mark <編號|jobId> <狀態> [說明]")
    key, status, note = args[0], args[1], " ".join(args[2:])
    if status not in MARKABLE:
        raise SystemExit(f"不能用 mark 設成 {status}（needs_answers 請用 set-answers）")
    with locked_state() as state:
        job = resolve(state, key)
        job["status"] = "pending" if status == "failed" else status
        job["updatedAt"] = now_iso()
        job.pop("claimedBy", None)
        job.pop("claimedAt", None)
        job["note"] = note or None
        if status in ("applied", "applied_manually"):
            job["appliedAt"] = now_iso()
        if status in ("applied", "applied_manually", "already_applied"):
            set_stage(job, "已投遞", note)
        text = STATUS_LABEL[status] + (f"（{note}）" if note else "")
        if status in ("applied", "applied_manually"):
            append_apply_log(job, status)
        elif status in NEEDS:
            send(item_text(state, job), event=f"status_{status}")
        append_list_log(list_file(state, job), f"{label(state, job)} {job.get('title', '')}｜{job.get('company', '')}：{text}")
        _sync_db_optional(job)
    print(f"{job.get('title', '')}｜{job.get('company', '')} → {text}")


def cmd_track(args):
    quiet = "--quiet" in args
    args = [a for a in args if a != "--quiet"]
    if len(args) < 2:
        raise SystemExit(f"用法：track <編號|jobId> <階段> [說明]；階段：{'、'.join(STAGES)}")
    key, stage, note = args[0], args[1], " ".join(args[2:]).strip()
    with locked_state() as state:
        job = resolve(state, key)
        if job.get("status") not in APPLIED:
            raise SystemExit(f"{job.get('company', '')}｜{job.get('title', '')} 還沒投遞（{STATUS_LABEL.get(job.get('status'), job.get('status'))}），不能追蹤")
        changed = set_stage(job, stage, note)
        _sync_db_optional(job)
        if changed and not quiet:
            note_line = f"\n{note}" if note else ""
            url_line = f"\n{job['url']}" if job.get("url") else ""
            send(f"📬 {job.get('company', '')}｜{job.get('title', '')}：{stage}{note_line}{url_line}", event="stage_changed")
    print(f"{job.get('company', '')}｜{job.get('title', '')} → {stage}" + ("" if changed else "（沒變）"))


def cmd_applied_list(_args):
    applied, _, _ = tracked(read_state())
    keep = ("jobId", "company", "title", "url", "applyType", "applyHost", "appliedAt", "stage", "stageAt", "stageNote")
    print(json.dumps([{k: j.get(k) for k in keep} for j in applied], ensure_ascii=False, indent=1))


# ── 相容子命令（鎖定、認領、問答、摘要與通知）───────────────────────────────

def lock_fresh(path: Path, max_age: float) -> bool:
    return path.exists() and time.time() - path.stat().st_mtime < max_age


def cmd_lock(_args):
    rlock = run_lock_path()
    qlock = queue_lock_path()
    if lock_fresh(rlock, 2 * 3600):
        raise SystemExit("另一輪職缺巡查還在跑（run.lock 不到 2 小時），這輪不跑")
    deadline = time.time() + LOCK_WAIT
    waited = False
    while lock_fresh(qlock, 30 * 60) and time.time() < deadline:
        if not waited:
            print("佇列鎖（queue.lock）仍有效，等待其結束…", flush=True)
            waited = True
        time.sleep(15)
    rlock.parent.mkdir(parents=True, exist_ok=True)
    rlock.write_text(now_iso(), encoding="utf-8")
    print("已建立 run.lock")


def cmd_unlock(_args):
    run_lock_path().unlink(missing_ok=True)
    print("已刪除 run.lock")


def claim(key, owner: str, ttl: int = CLAIM_TTL):
    """多隻投遞 agent 共用：開工前先認領，避免同一個職缺被重覆投遞。回傳 (ok, 原因)。"""
    with locked_state() as state:
        job = resolve(state, key)
        status = job.get("status")
        if status not in OPEN:
            return False, STATUS_LABEL.get(status, status)
        if owner.startswith("local") and status != "pending":
            return False, STATUS_LABEL.get(status, status)
        by, at = job.get("claimedBy"), job.get("claimedAt")
        at_dt = _parse_dt(at)
        if by and by != owner and at_dt and (now() - at_dt).total_seconds() < ttl:
            return False, f"{by} 正在處理"
        job["claimedBy"], job["claimedAt"] = owner, now_iso()
        return True, "ok"


def cmd_claim(args):
    if len(args) < 2:
        raise SystemExit("用法：claim <jobId> <owner>")
    ok, why = claim(args[0], args[1])
    print("claimed" if ok else f"skip：{why}")
    sys.exit(0 if ok else 1)


def cmd_set_answers(args):
    if len(args) != 3 or args[1] != "--file":
        raise SystemExit("用法：set-answers <編號|jobId> --file <答案.json>")
    answers = json.loads(Path(args[2]).read_text(encoding="utf-8"))
    if not isinstance(answers, list) or not all(isinstance(x, dict) and x.get("q") for x in answers):
        raise SystemExit('答案檔要是 [{"q": "...", "a": "..."}, ...]')
    with locked_state() as state:
        job = resolve(state, args[0])
        if job.get("status") in TERMINAL:
            raise SystemExit(f"這個職缺已經是 {STATUS_LABEL[job['status']]}，不能再改")
        job["answers"] = answers
        job["version"] = job.get("version", 1) + 1
        job["status"], job["updatedAt"], job["note"] = "needs_answers", now_iso(), None
        send(item_text(state, job), event="needs_answers")
        append_list_log(
            list_file(state, job),
            f"{label(state, job)} {job.get('title', '')}：擬了 {len(answers)} 題答案待確認（第 {job['version']} 版）",
        )
    print(f"{job.get('title', '')}｜{job.get('company', '')}：{len(answers)} 題答案已儲存待確認")


def tracker_summary(state: dict) -> str:
    applied, waiting, pending = tracked(state)
    lines = [f"投遞追蹤：已投 {len(applied)} 個（{stage_counts(applied)}）"]
    act = [j for j in applied if next_step(j) not in ("等回覆", "—")]
    if act:
        lines += ["", "需要動作的："] + [
            f"・{j.get('company', '')}｜{(j.get('title') or '')[:40]}：{next_step(j)}" for j in act
        ]
    if waiting:
        lines += ["", f"投到一半待處理的 {len(waiting)} 個："]
        lines += [
            f"・{label(state, j)} {j.get('company', '')}｜{(j.get('title') or '')[:40]}：{STATUS_LABEL[j['status']]}"
            for j in waiting
        ]
    if pending:
        lines += ["", f"尚未決定 {len(pending)} 個"]
    lines += ["", f"完整表格：{tracker_path()}"]
    return "\n".join(lines)


def cmd_tracker(args):
    with locked_state() as state:
        summary = tracker_summary(state)
    if "--send" in args:
        send(summary, event="tracker_summary")
    print(summary)


def accounts_text(state: dict) -> str:
    """需要建立帳號的職缺，依「公司＋招募網站」分組。"""
    groups = {}
    for job in state["jobs"].values():
        if job.get("status") != "needs_account":
            continue
        m = re.search(r"[a-z0-9.-]+\.[a-z]{2,}(/[^\s，。、）)]*)?", job.get("note") or "", re.I)
        host = m.group(0).split("/")[0].lower() if m else "網站不明"
        link = f"https://{m.group(0)}" if m else (job.get("url") or "")
        group = groups.setdefault((job.get("company", ""), host), {"link": link, "jobs": []})
        if "linkedin.com" in group["link"] and "linkedin.com" not in link:
            group["link"] = link
        group["jobs"].append(job)
    if not groups:
        return "目前沒有需要建帳號的職缺。"
    lines = [f"需要建帳號的有 {len(groups)} 處（同一家公司建一次即可）："]
    for (company, host), group in sorted(groups.items(), key=lambda kv: -len(kv[1]["jobs"])):
        lines += ["", f"■ {company}｜{host}（{len(group['jobs'])} 個職缺）", f"  {group['link']}"]
        lines += [f"  ・{label(state, j)} {(j.get('title') or '')[:55]}" for j in group["jobs"]]
    lines += ["", "在瀏覽器建好帳號並保持登入後，下一次整批投遞會自動補投這些職缺。"]
    return "\n".join(l for l in lines if l != "")


def cmd_accounts(args):
    text = accounts_text(read_state())
    if "--send" in args:
        send(text, event="accounts")
    print(text)


def cmd_say(args):
    quiet = "--quiet" in args
    args = [a for a in args if a != "--quiet"]
    if args[:1] == ["--file"]:
        if len(args) < 2:
            raise SystemExit("用法：say --file <檔案>")
        text = Path(args[1]).read_text(encoding="utf-8")
    elif args:
        text = " ".join(args)
    else:
        text = sys.stdin.read()
    text = text.strip()
    if text:
        send(text, event="say", quiet=quiet)


def cmd_post(args):
    """把最新一輪合成摘要送到選配 webhook；未設定或靜音時安靜結束。"""
    if "--quiet" in args or is_quiet() or not get_webhook_url():
        return
    with locked_state() as state:
        batch = state.get("latestBatch")
        if not batch:
            raise SystemExit("還沒有任何一輪清單")
        if batch.get("postedAt"):
            print("這一輪已經發送過了，不重發")
            return
        jobs = [
            state["jobs"][jid] for jid in batch.get("order", [])
            if jid in state["jobs"] and state["jobs"][jid].get("status") == "pending"
        ]
        if not jobs:
            print("這一輪沒有待投的職缺，不發")
            return
        retry = [jid for jid in queue_ids(state) if state["jobs"][jid].get("batch") != batch["runId"]]
        n_easy = sum(1 for j in jobs if j.get("applyType") == "easy")
        lines = [
            f"LinkedIn 職缺 {now().strftime('%m/%d')}：{len(jobs)} 個新職缺（一鍵應徵 {n_easy}、外部網站 {len(jobs) - n_easy}）",
            "",
        ]
        for j in jobs:
            fit = int(j.get("fit") or 0)
            lines.append(f"{j.get('num')}. {j.get('company', '')}｜{(j.get('title') or '')[:48]}｜{'★' * fit}")
        if retry:
            lines += ["", f"另外 {len(retry)} 個之前卡在登入的會一起重試。"]
        if batch.get("listFile"):
            lines += ["", f"清單存檔：{Path(batch['listFile']).name}"]
        sent = send("\n".join(lines), event="batch_post")
        if sent:
            batch["postedAt"] = now_iso()
    if sent:
        print(f"已通知 {len(jobs)} 個（批次 {batch['runId']}），連同重試共 {len(jobs) + len(retry)} 個")


COMMANDS = {
    "check": cmd_check,
    "lock": cmd_lock,
    "unlock": cmd_unlock,
    "known": cmd_known,
    "add-batch": cmd_add_batch,
    "post": cmd_post,
    "show": cmd_show,
    "queue-ids": cmd_queue_ids,
    "dupe-check": cmd_dupe_check,
    "claim": cmd_claim,
    "mark": cmd_mark,
    "set-answers": cmd_set_answers,
    "track": cmd_track,
    "applied-list": cmd_applied_list,
    "tracker": cmd_tracker,
    "accounts": cmd_accounts,
    "say": cmd_say,
}


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] in ("-h", "--help"):
        print(__doc__)
        sys.exit(0)
    if len(sys.argv) < 2 or sys.argv[1] not in COMMANDS:
        print(__doc__)
        sys.exit(2)
    COMMANDS[sys.argv[1]](sys.argv[2:])
