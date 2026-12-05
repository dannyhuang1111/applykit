#!/usr/bin/env python3
"""
applykit 單一執行入口 —— 串接職缺巡查、評分與雙通道投遞。

用法：
    python3 scan.py --dry-run          # 只巡查評分並列出會投什麼，不送出
    python3 scan.py                    # 巡查後投遞
    python3 scan.py --limit 5          # 覆寫 profile 的 daily_limit
    python3 scan.py --scan-only        # 只巡查，寫進 state，不投
    python3 scan.py --apply-only       # 只投 state 裡 pending 的
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any, Callable

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

import applykit_profile  # noqa: E402
from applykit_profile import ProfileError  # noqa: E402


def get_applykit_dir() -> Path:
    env_dir = os.environ.get("APPLYKIT_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    return applykit_profile.APPLYKIT_DIR


def get_state_file() -> Path:
    return get_applykit_dir() / "state.json"


def _detect_channels(job: dict[str, Any]) -> tuple[bool, bool]:
    """判斷單一職缺可用哪些投遞通道，回傳 (has_external, has_easy)。"""
    has_ext = False
    has_easy = False

    raw_channels = job.get("channels")
    if isinstance(raw_channels, dict):
        has_ext = bool(raw_channels.get("external"))
        has_easy = bool(raw_channels.get("easy"))
    elif isinstance(raw_channels, (list, tuple, set)):
        lowered = {str(c).strip().lower() for c in raw_channels}
        has_ext = "external" in lowered
        has_easy = "easy" in lowered

    apply_type = str(job.get("applyType") or job.get("apply_type") or "").strip().lower()
    if apply_type in ("both", "dual", "easy+external", "external+easy"):
        has_ext = True
        has_easy = True
    elif apply_type == "external":
        has_ext = True
    elif apply_type == "easy":
        has_easy = True

    if str(job.get("externalUrl") or job.get("external_url") or job.get("atsUrl") or "").strip():
        has_ext = True
    if bool(job.get("easyApply") or job.get("easy_apply")):
        has_easy = True

    url_low = str(job.get("url") or "").lower()
    if not has_ext and not has_easy:
        if url_low and "linkedin.com" not in url_low:
            has_ext = True
        else:
            has_easy = True

    return has_ext, has_easy


def resolve_job_channel(job: dict[str, Any], prefer_external_ats: bool = True) -> str:
    """決定單一職缺要派送到 'external' 或 'easy'。雙通道同時可用時依 prefer_external_ats 決定。"""
    has_ext, has_easy = _detect_channels(job)
    if has_ext and has_easy:
        return "external" if prefer_external_ats else "easy"
    if has_ext:
        return "external"
    if has_easy:
        return "easy"
    return "external" if prefer_external_ats else "easy"


def _merge_job_records(existing: dict[str, Any], incoming: dict[str, Any]) -> dict[str, Any]:
    """合併同一 jobId 的多筆來源資料，保留雙通道能力與較高評分。"""
    merged = dict(existing)
    ex_ext, ex_easy = _detect_channels(existing)
    in_ext, in_easy = _detect_channels(incoming)
    channels = []
    if ex_ext or in_ext:
        channels.append("external")
    if ex_easy or in_easy:
        channels.append("easy")

    for k, v in incoming.items():
        if k in ("channels", "fit"):
            continue
        if v not in (None, "", []):
            merged[k] = v

    merged["fit"] = max(int(existing.get("fit") or 0), int(incoming.get("fit") or 0))
    merged["channels"] = channels
    if ex_ext or in_ext:
        ext_url = incoming.get("externalUrl") or existing.get("externalUrl") or ""
        if ext_url:
            merged["externalUrl"] = ext_url
    if ex_easy or in_easy:
        merged["easyApply"] = True
    return merged


def _is_excluded_company(company: str, exclude_companies: list[str]) -> bool:
    comp_low = (company or "").lower()
    return any(str(ex).strip().lower() in comp_low for ex in exclude_companies if str(ex).strip())


def route_jobs(
    jobs: list[dict[str, Any]],
    cfg: dict[str, Any],
    limit: int | None = None,
) -> dict[str, Any]:
    """對職缺去重、過濾（exclude_companies / min_fit）、依 prefer_external_ats 路由與排序並截斷上限。"""
    prefer_ext = bool(cfg.get("prefer_external_ats", True))
    min_fit = int(cfg.get("min_fit") or 4)
    eff_limit = int(limit if limit is not None else (cfg.get("daily_limit") or 20))
    exclude_companies = list(cfg.get("exclude_companies") or [])

    preferred_channel = "external" if prefer_ext else "easy"
    secondary_channel = "easy" if prefer_ext else "external"
    dispatch_order = [preferred_channel, secondary_channel]

    if eff_limit <= 0:
        return {
            "selected": [],
            "external": [],
            "easy": [],
            "dispatch_order": dispatch_order,
            "prefer_external_ats": prefer_ext,
            "limit": eff_limit,
        }

    # 1. 依 jobId 去重並合併可用通道
    deduped: dict[str, dict[str, Any]] = {}
    order_keys: list[str] = []
    for idx, raw in enumerate(jobs):
        jid = str(raw.get("jobId") or raw.get("job_id") or "").strip()
        if not jid:
            jid = f"__noid_{idx}"
        rec = dict(raw)
        rec["jobId"] = jid
        if jid in deduped:
            deduped[jid] = _merge_job_records(deduped[jid], rec)
        else:
            deduped[jid] = rec
            order_keys.append(jid)

    # 2. 過濾排除公司與 min_fit 門檻，並為每筆決定唯一通道
    eligible: list[tuple[int, dict[str, Any]]] = []
    for idx, jid in enumerate(order_keys):
        job = deduped[jid]
        if _is_excluded_company(str(job.get("company") or ""), exclude_companies):
            continue
        fit_val = int(job.get("fit") or 0)
        if fit_val < min_fit:
            continue
        channel = resolve_job_channel(job, prefer_external_ats=prefer_ext)
        routed = dict(job)
        routed["chosenChannel"] = channel
        routed["applyType"] = channel
        eligible.append((idx, routed))

    # 3. 排序：偏好通道優先 -> fit 分數高優先 -> 原始順序
    eligible.sort(
        key=lambda item: (
            0 if item[1]["chosenChannel"] == preferred_channel else 1,
            -int(item[1].get("fit") or 0),
            item[0],
        )
    )

    selected = [item[1] for item in eligible[:eff_limit]]
    external_jobs = [j for j in selected if j["chosenChannel"] == "external"]
    easy_jobs = [j for j in selected if j["chosenChannel"] == "easy"]

    return {
        "selected": selected,
        "external": external_jobs,
        "easy": easy_jobs,
        "dispatch_order": dispatch_order,
        "prefer_external_ats": prefer_ext,
        "limit": eff_limit,
    }


def load_pending_jobs_from_state(state_file: Path | None = None) -> list[dict[str, Any]]:
    """從 state.json 讀取所有 status == 'pending' 的職缺。"""
    sf = state_file or get_state_file()
    if not sf.exists():
        return []
    try:
        data = json.loads(sf.read_text(encoding="utf-8"))
    except Exception as e:
        print(f"[警告] 讀取 {sf} 失敗: {e}", file=sys.stderr)
        return []

    jobs_map = data.get("jobs")
    if not isinstance(jobs_map, dict):
        return []

    pending: list[dict[str, Any]] = []
    for jid, rec in jobs_map.items():
        if not isinstance(rec, dict):
            continue
        if rec.get("status") != "pending":
            continue
        item = dict(rec)
        item.setdefault("jobId", str(jid))
        pending.append(item)
    return pending


def _print_plan(plan: dict[str, Any], dry_run: bool, mode_label: str) -> None:
    selected = plan["selected"]
    order_str = " -> ".join(plan["dispatch_order"])
    print(f"\n[{mode_label}] 通道偏好順序: {order_str} | 上限: {plan['limit']} | 預計處理: {len(selected)} 筆")
    if not selected:
        print("  （目前沒有符合門檻的待投遞職缺）")
    for idx, job in enumerate(selected, 1):
        ch = job["chosenChannel"]
        fit = job.get("fit", "-")
        reason = job.get("reason", "")
        print(f"  {idx}. [{ch}] {job.get('company', '')} - {job.get('title', '')} (fit={fit})")
        if reason:
            print(f"     理由: {reason}")
    if dry_run:
        print("\n[DRY RUN] 以上僅為模擬清單：未送出任何申請、未啟動投遞瀏覽器、未修改 state.json。")


async def _default_external_executor(jobs: list[dict[str, Any]], limit: int, dry_run: bool) -> int:
    if not jobs:
        return 0
    import external_apply_agent
    return await external_apply_agent.run_external_batch(jobs=jobs, limit=limit, dry_run=dry_run)


async def _default_easy_executor(jobs: list[dict[str, Any]], limit: int, dry_run: bool) -> int:
    if not jobs:
        return 0
    import playwright_direct_apply
    return await playwright_direct_apply.run_apply(jobs=jobs, limit=limit, dry_run=dry_run)


async def dispatch_apply(
    plan: dict[str, Any],
    dry_run: bool = False,
    external_executor: Callable[..., Any] | None = None,
    easy_executor: Callable[..., Any] | None = None,
) -> dict[str, int]:
    """依照 plan['dispatch_order'] 派送給對應投遞執行器；dry_run 時不啟動瀏覽器亦不送出。"""
    if dry_run:
        return {"external": 0, "easy": 0}

    ext_exec = external_executor or _default_external_executor
    easy_exec = easy_executor or _default_easy_executor
    results = {"external": 0, "easy": 0}

    for channel in plan["dispatch_order"]:
        ch_jobs = plan.get(channel) or []
        if not ch_jobs:
            continue
        executor = ext_exec if channel == "external" else easy_exec
        res = executor(ch_jobs, len(ch_jobs), dry_run)
        if asyncio.iscoroutine(res):
            res = await res
        results[channel] = int(res or 0)
    return results


async def run_pipeline(
    dry_run: bool = False,
    limit: int | None = None,
    scan_only: bool = False,
    apply_only: bool = False,
    fetcher=None,
    external_executor: Callable[..., Any] | None = None,
    easy_executor: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """執行 scan.py 主管線，供 CLI 與測試呼叫。"""
    if scan_only and apply_only:
        raise ValueError("--scan-only 與 --apply-only 不能同時使用")

    cfg = applykit_profile.search_config()
    eff_limit = int(limit if limit is not None else (cfg.get("daily_limit") or 20))
    state_file = get_state_file()
    batch_file = get_applykit_dir() / "batch-input.json"

    print(
        f"[設定] 關鍵字={len(cfg['keywords'])} 組 | 地點={cfg['locations']} | "
        f"min_fit={cfg['min_fit']} | 上限={eff_limit} | prefer_external_ats={cfg['prefer_external_ats']}"
    )

    scan_result = None
    if not apply_only:
        import local_fast_scan
        scan_result = local_fast_scan.run_scan(
            dry_run=dry_run,
            limit=eff_limit,
            fetcher=fetcher,
            cfg=cfg,
            notify=not dry_run,
            state_file=state_file,
            batch_file=batch_file,
        )
        candidate_jobs = list(scan_result.get("jobs") or [])
        if not dry_run and not scan_only:
            # 同時納入 state.json 內既有 pending 職缺（去重後由 route_jobs 決定順序）
            pending = load_pending_jobs_from_state(state_file=state_file)
            candidate_jobs = candidate_jobs + pending
    else:
        candidate_jobs = load_pending_jobs_from_state(state_file=state_file)
        print(f"[--apply-only] 從 {state_file} 讀取到 {len(candidate_jobs)} 筆 pending 職缺。")

    plan = route_jobs(candidate_jobs, cfg=cfg, limit=eff_limit)

    if scan_only:
        print(f"[--scan-only] 巡查完成（共 {len(candidate_jobs)} 筆符合門檻），已寫入狀態，不執行投遞。")
        return {
            "mode": "scan-only",
            "cfg": cfg,
            "scan_result": scan_result,
            "plan": plan,
            "applied": {"external": 0, "easy": 0},
        }

    mode_label = "DRY RUN" if dry_run else ("APPLY ONLY" if apply_only else "SCAN + APPLY")
    _print_plan(plan, dry_run=dry_run, mode_label=mode_label)

    applied = await dispatch_apply(
        plan,
        dry_run=dry_run,
        external_executor=external_executor,
        easy_executor=easy_executor,
    )
    return {
        "mode": mode_label,
        "cfg": cfg,
        "scan_result": scan_result,
        "plan": plan,
        "applied": applied,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="applykit 單一入口：依 ~/.applykit/profile.yaml 巡查職缺並派送雙通道投遞"
    )
    parser.add_argument("--dry-run", action="store_true", help="只巡查評分並列出會投什麼，不送出、不寫 state")
    parser.add_argument("--limit", type=int, default=None, help="覆寫 profile.yaml 的 search.daily_limit")
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--scan-only", action="store_true", help="只巡查並寫進 state.json，不投遞")
    mode_group.add_argument("--apply-only", action="store_true", help="不巡查，只投 state.json 裡 status=pending 的職缺")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.limit is not None and args.limit < 0:
        parser.error("--limit 不能為負數")

    try:
        asyncio.run(
            run_pipeline(
                dry_run=args.dry_run,
                limit=args.limit,
                scan_only=args.scan_only,
                apply_only=args.apply_only,
            )
        )
        return 0
    except ProfileError as e:
        print(f"[設定尚未就緒] {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\n已中斷。")
        return 130


if __name__ == "__main__":
    sys.exit(main())
