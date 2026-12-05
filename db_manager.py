#!/opt/anaconda3/bin/python3
"""
求職投遞 SQLite 資料庫管理模組 (Database Manager)。

特性：
1. 取代高併發/大型 state.json 檔案讀寫衝突，提供 ACID 交易保證。
2. 毫秒級索引查詢 (status, apply_type, stage, fit)。
3. 保留 raw_json 確保 100% 原始欄位零遺漏。
4. 雙軌相容機制：支援從 state.json 遷移，並支援隨時原子性同步回 state.json。
"""

import json
import sqlite3
import datetime
from pathlib import Path
from typing import Optional, List, Dict, Any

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
DB_PATH = BASE_DIR / "jobs.db"
STATE_FILE = BASE_DIR / "state.json"


def get_db_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(str(DB_PATH), timeout=30.0)
    conn.row_factory = sqlite3.Row
    # 啟用 WAL 模式 (Write-Ahead Logging)，支援多進程高併發讀寫不鎖死
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    return conn


def init_db():
    """初始化 SQLite 資料庫資料表與索引"""
    with get_db_connection() as conn:
        cursor = conn.cursor()
        
        # 1. 核心職缺表
        cursor.execute("""
        CREATE TABLE IF NOT EXISTS jobs (
            job_id TEXT PRIMARY KEY,
            title TEXT,
            company TEXT,
            location TEXT,
            url TEXT,
            apply_type TEXT,
            fit INTEGER DEFAULT 0,
            status TEXT DEFAULT 'pending',
            batch TEXT,
            posted_ago TEXT,
            first_seen_at TEXT,
            updated_at TEXT,
            applied_at TEXT,
            stage TEXT,
            stage_at TEXT,
            stage_note TEXT,
            note TEXT,
            raw_json TEXT
        );
        """)

        # 2. 索引：極速篩選未投遞、外部職缺、階段狀態
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_jobs_apply_type ON jobs(apply_type);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_jobs_stage ON jobs(stage);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_jobs_fit ON jobs(fit);")

        # 3. 欄位填寫與問答紀錄表 (QA Records)
        cursor.execute("""
        CREATE TABLE IF NOT EXISTS qa_records (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id TEXT,
            field_name TEXT,
            field_type TEXT,
            value TEXT,
            reason TEXT,
            created_at TEXT,
            FOREIGN KEY(job_id) REFERENCES jobs(job_id)
        );
        """)
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_qa_job_id ON qa_records(job_id);")

        # 4. 全域元數據 (Metadata / TG Index / Latest Batch)
        cursor.execute("""
        CREATE TABLE IF NOT EXISTS meta_state (
            key TEXT PRIMARY KEY,
            value TEXT
        );
        """)
        conn.commit()


def upsert_job(job_data: Dict[str, Any], conn: Optional[sqlite3.Connection] = None) -> bool:
    """新增或更新單筆職缺資料"""
    jid = str(job_data.get("jobId") or job_data.get("job_id") or "")
    if not jid:
        return False

    close_conn = False
    if conn is None:
        conn = get_db_connection()
        close_conn = True

    try:
        now_iso = datetime.datetime.now().isoformat()
        raw_json_str = json.dumps(job_data, ensure_ascii=False)

        cursor = conn.cursor()
        cursor.execute("""
        INSERT INTO jobs (
            job_id, title, company, location, url, apply_type, fit, status,
            batch, posted_ago, first_seen_at, updated_at, applied_at,
            stage, stage_at, stage_note, note, raw_json, apply_duration_sec
        ) VALUES (
            ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
        )
        ON CONFLICT(job_id) DO UPDATE SET
            title=excluded.title,
            company=excluded.company,
            location=excluded.location,
            url=excluded.url,
            apply_type=excluded.apply_type,
            fit=COALESCE(excluded.fit, jobs.fit),
            status=COALESCE(excluded.status, jobs.status),
            batch=COALESCE(excluded.batch, jobs.batch),
            updated_at=excluded.updated_at,
            applied_at=COALESCE(excluded.applied_at, jobs.applied_at),
            stage=COALESCE(excluded.stage, jobs.stage),
            stage_at=COALESCE(excluded.stage_at, jobs.stage_at),
            stage_note=COALESCE(excluded.stage_note, jobs.stage_note),
            note=COALESCE(excluded.note, jobs.note),
            raw_json=excluded.raw_json,
            apply_duration_sec=COALESCE(excluded.apply_duration_sec, jobs.apply_duration_sec);
        """, (
            jid,
            job_data.get("title", ""),
            job_data.get("company", ""),
            job_data.get("location", ""),
            job_data.get("url", f"https://www.linkedin.com/jobs/view/{jid}/"),
            job_data.get("applyType") or job_data.get("apply_type") or "unknown",
            int(job_data.get("fit") or 0),
            job_data.get("status", "pending"),
            str(job_data.get("batch") or ""),
            job_data.get("postedAgo") or job_data.get("posted_ago") or "",
            job_data.get("firstSeenAt") or job_data.get("first_seen_at") or now_iso,
            job_data.get("updatedAt") or job_data.get("updated_at") or now_iso,
            job_data.get("appliedAt") or job_data.get("applied_at"),
            job_data.get("stage"),
            job_data.get("stageAt") or job_data.get("stage_at"),
            job_data.get("stageNote") or job_data.get("stage_note"),
            job_data.get("note"),
            raw_json_str,
            job_data.get("apply_duration_sec") or job_data.get("applyDurationSec")
        ))
        conn.commit()
        return True
    finally:
        if close_conn:
            conn.close()


def update_job_duration(job_id: str, duration_sec: float, status: str = "applied", note: str = ""):
    """更新職缺投遞耗時 (秒) 與狀態到 SQLite jobs.db"""
    with get_db_connection() as conn:
        now_iso = datetime.datetime.now().isoformat()
        conn.execute("""
            UPDATE jobs
            SET apply_duration_sec = ?,
                status = ?,
                applied_at = COALESCE(applied_at, ?),
                updated_at = ?,
                note = CASE WHEN ? != '' THEN ? ELSE note END
            WHERE job_id = ?
        """, (duration_sec, status, now_iso, now_iso, note, note, str(job_id)))
        conn.commit()


def has_applied_to_company(company_name: str) -> bool:
    """查詢該公司是否曾在歷史記錄中成功投遞過 (status = 'applied')"""
    if not company_name:
        return False
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT 1 FROM jobs WHERE company LIKE ? AND status = 'applied' LIMIT 1", (f"%{company_name.strip()}%",))
        row = cursor.fetchone()
        conn.close()
        return row is not None
    except Exception:
        return False


def get_job(job_id: str) -> Optional[Dict[str, Any]]:
    """根據 jobId 取得完整職缺資料"""
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT raw_json FROM jobs WHERE job_id = ?", (str(job_id),))
        row = cursor.fetchone()
        if row and row["raw_json"]:
            return json.loads(row["raw_json"])
    return None


def query_jobs(
    status: Optional[str] = None,
    apply_type: Optional[str] = None,
    min_fit: Optional[int] = None,
    limit: Optional[int] = None
) -> List[Dict[str, Any]]:
    """以 SQL 索引條件極速檢索職缺"""
    with get_db_connection() as conn:
        cursor = conn.cursor()
        conditions = []
        params = []

        if status is not None:
            conditions.append("status = ?")
            params.append(status)
        if apply_type is not None:
            conditions.append("apply_type = ?")
            params.append(apply_type)
        if min_fit is not None:
            conditions.append("fit >= ?")
            params.append(min_fit)

        where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        limit_clause = f"LIMIT {int(limit)}" if limit is not None else ""

        query = f"SELECT raw_json FROM jobs {where_clause} ORDER BY updated_at DESC {limit_clause};"
        cursor.execute(query, params)
        rows = cursor.fetchall()

        results = []
        for r in rows:
            if r["raw_json"]:
                try:
                    results.append(json.loads(r["raw_json"]))
                except Exception:
                    pass
        return results


def mark_job_status_db(job_id: str, status: str, note: Optional[str] = None, stage: Optional[str] = None) -> bool:
    """以原子事務更新職缺狀態"""
    jid = str(job_id)
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT raw_json FROM jobs WHERE job_id = ?", (jid,))
        row = cursor.fetchone()
        if not row:
            return False

        job_data = json.loads(row["raw_json"])
        now_iso = datetime.datetime.now().isoformat()

        job_data["status"] = status
        job_data["updatedAt"] = now_iso
        if note is not None:
            job_data["note"] = note
        if stage is not None:
            job_data["stage"] = stage
            job_data["stageAt"] = now_iso
            if "stageHistory" not in job_data or not isinstance(job_data["stageHistory"], list):
                job_data["stageHistory"] = []
            job_data["stageHistory"].append({"stage": stage, "at": now_iso, "note": note or ""})
        if status == "applied" and not job_data.get("appliedAt"):
            job_data["appliedAt"] = now_iso

        upsert_job(job_data, conn=conn)
        return True


def migrate_from_state_json(state_path: Optional[Path] = None) -> int:
    """將現有 state.json 完整匯入 SQLite"""
    p = state_path or STATE_FILE
    if not p.exists():
        print(f"❌ 找不到狀態檔: {p}")
        return 0

    init_db()
    with open(p, "r", encoding="utf-8") as f:
        data = json.load(f)

    jobs = data.get("jobs", {})
    count = 0
    with get_db_connection() as conn:
        for jid, job in jobs.items():
            if not job.get("jobId"):
                job["jobId"] = jid
            upsert_job(job, conn=conn)
            count += 1

        # 儲存 metadata
        cursor = conn.cursor()
        for k in ["version", "lastRunAt", "latestBatch", "tgIndex"]:
            if k in data:
                cursor.execute(
                    "INSERT OR REPLACE INTO meta_state (key, value) VALUES (?, ?);",
                    (k, json.dumps(data[k], ensure_ascii=False))
                )
        conn.commit()

    print(f"🎉 成功從 {p.name} 遷移 {count} 筆職缺至 SQLite ({DB_PATH.name})！")
    return count


def sync_to_state_json(output_path: Optional[Path] = None) -> bool:
    """將 SQLite 資料庫以原子性寫入同步回 state.json (雙向防護)"""
    out_p = output_path or STATE_FILE
    tmp_p = out_p.with_suffix(".tmp")

    state_data = {
        "version": 2,
        "lastRunAt": None,
        "latestBatch": None,
        "jobs": {},
        "tgIndex": {}
    }

    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT key, value FROM meta_state;")
        for row in cursor.fetchall():
            k = row["key"]
            try:
                state_data[k] = json.loads(row["value"])
            except Exception:
                state_data[k] = row["value"]

        cursor.execute("SELECT raw_json FROM jobs;")
        for row in cursor.fetchall():
            if row["raw_json"]:
                try:
                    j = json.loads(row["raw_json"])
                    jid = str(j.get("jobId") or "")
                    if jid:
                        state_data["jobs"][jid] = j
                except Exception:
                    pass

    try:
        with open(tmp_p, "w", encoding="utf-8") as f:
            json.dump(state_data, f, ensure_ascii=False, indent=2)
        tmp_p.replace(out_p)
        return True
    except Exception as e:
        print(f"❌ 同步回 state.json 失敗: {e}")
        if tmp_p.exists():
            tmp_p.unlink()
        return False


if __name__ == "__main__":
    init_db()
    count = migrate_from_state_json()
    print(f"目前 SQLite 職缺總數: {len(query_jobs())}")
