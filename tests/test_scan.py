#!/usr/bin/env python3
"""Offline tests for scan.py, local_fast_scan.py, and apply module safety."""

import asyncio
import importlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _write_temp_profile(
    base_dir: Path,
    *,
    keywords: list[str],
    locations: list[str],
    exclude_companies: list[str] | None = None,
    min_fit: int = 4,
    daily_limit: int = 20,
    prefer_external_ats: bool = True,
) -> Path:
    resume_path = base_dir / "cv.pdf"
    resume_path.write_bytes(b"%PDF-1.4 dummy\n")
    profile_data = {
        "identity": {
            "first_name": "Ada",
            "last_name": "Lovelace",
            "preferred_name": "Ada",
            "email": "ada@example.com",
            "phone": "+1 555 010 1234",
            "nationality": "United Kingdom",
            "linkedin_url": "https://www.linkedin.com/in/example-ada",
        },
        "location": {
            "city": locations[0] if locations else "Austin",
            "address": "100 Example Ave",
            "postal_code": "78701",
            "country": "United States",
        },
        "region": "_default",
        "work_authorization": {
            "status": "Work Visa",
            "needs_sponsorship": False,
            "can_work_without_sponsorship": True,
            "notice_period_days": 14,
        },
        "education": {
            "current_school": "Example Institute of Technology",
            "degree": "Master of Arts, Supply Chain Management",
            "enrolment": "2025-09",
            "expected_graduation": "2027-05",
            "previous_school": "Example College",
            "previous_degree": "BA Economics",
            "gpa": "3.9 / 4.0",
        },
        "availability": {
            "internship_start": "2027-02-01",
            "internship_end": "2027-07-31",
            "full_time_or_part_time": "Full-time",
            "days_per_week": 5,
            "credit_bearing": False,
        },
        "compensation": {
            "expected_monthly": "3200",
            "currency": "USD",
        },
        "documents": {
            "resume": str(resume_path),
            "transcript": "",
        },
        "search": {
            "keywords": keywords,
            "locations": locations,
            "exclude_companies": exclude_companies or [],
            "min_fit": min_fit,
            "daily_limit": daily_limit,
        },
        "channels": {
            "prefer_external_ats": prefer_external_ats,
        },
        "answering": {
            "providers": ["ollama", "rules_only"],
            "ollama_model": "qwen3:8b",
            "ollama_url": "http://127.0.0.1:59999/api/generate",
        },
    }
    profile_path = base_dir / "profile.yaml"
    profile_path.write_text(yaml.safe_dump(profile_data, sort_keys=False, allow_unicode=True), encoding="utf-8")
    return profile_path


def _configure_profile_env(monkeypatch, tmp_dir: Path, profile_path: Path):
    import applykit_profile

    monkeypatch.setenv("APPLYKIT_DIR", str(tmp_dir))
    monkeypatch.setenv("APPLYKIT_PROFILE", str(profile_path))
    monkeypatch.setattr(applykit_profile, "APPLYKIT_DIR", tmp_dir)
    monkeypatch.setattr(applykit_profile, "PROFILE_PATH", profile_path)
    monkeypatch.setattr(applykit_profile, "_cache", None)
    return applykit_profile


def test_cli_help_succeeds_without_profile():
    with tempfile.TemporaryDirectory() as td:
        env = os.environ.copy()
        env["APPLYKIT_DIR"] = td
        env["APPLYKIT_PROFILE"] = str(Path(td) / "missing_profile.yaml")

        for script in ("scan.py", "local_fast_scan.py", "playwright_direct_apply.py", "external_apply_agent.py"):
            res = subprocess.run(
                [sys.executable, str(REPO_ROOT / script), "--help"],
                cwd=str(REPO_ROOT),
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            assert res.returncode == 0, f"{script} --help failed: {res.stderr}"


def test_safe_import_apply_modules_without_errors():
    with tempfile.TemporaryDirectory() as td:
        env = os.environ.copy()
        env["APPLYKIT_DIR"] = td
        env["APPLYKIT_PROFILE"] = str(Path(td) / "missing_profile.yaml")
        code = (
            "import local_fast_scan, playwright_direct_apply, external_apply_agent, scan; "
            "assert local_fast_scan.JOBS_TG_PY.name == 'tracker.py'; "
            "assert playwright_direct_apply.JOBS_TG_PY.name == 'tracker.py'; "
            "assert external_apply_agent.EXTERNAL_QUEUE_FILE.name == 'external_queue.json'; "
            "assert external_apply_agent.STD_APPLY_PASSWORD == ''"
        )
        res = subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, f"safe import failed: {res.stderr}"


def test_reads_search_config_without_hardcoded_keywords_or_singapore(monkeypatch):
    with tempfile.TemporaryDirectory() as td:
        tmp_dir = Path(td)
        profile_path = _write_temp_profile(
            tmp_dir,
            keywords=["supply chain coordinator", "logistics planner"],
            locations=["Austin"],
            exclude_companies=["BlockedCorp"],
            min_fit=4,
            daily_limit=10,
            prefer_external_ats=True,
        )
        _configure_profile_env(monkeypatch, tmp_dir, profile_path)

        import local_fast_scan
        importlib.reload(local_fast_scan)
        monkeypatch.setattr(local_fast_scan.shutil, "which", lambda _name: None)

        sample_jobs = [
            {
                "jobId": "100001",
                "title": "Supply Chain Coordinator",
                "company": "Acme Logistics",
                "location": "Austin, TX",
                "url": "https://www.linkedin.com/jobs/view/100001/",
                "description": "Coordinate supply chain operations, inventory planning, and logistics planner schedules.",
                "applyType": "external",
                "externalUrl": "https://jobs.acme.example/100001",
            },
            {
                "jobId": "100002",
                "title": "Supply Chain Coordinator",
                "company": "BlockedCorp Global",
                "location": "Austin, TX",
                "url": "https://www.linkedin.com/jobs/view/100002/",
                "description": "Supply chain coordinator role.",
                "applyType": "easy",
            },
            {
                "jobId": "100003",
                "title": "Supply Chain Coordinator",
                "company": "RemoteOther",
                "location": "Berlin, Germany",
                "url": "https://www.linkedin.com/jobs/view/100003/",
                "description": "Supply chain coordinator role.",
                "applyType": "easy",
            },
            {
                "jobId": "100004",
                "title": "Data Science Intern",
                "company": "OldDefaultCo",
                "location": "Austin, TX",
                "url": "https://www.linkedin.com/jobs/view/100004/",
                "description": "Python and SQL modeling.",
                "applyType": "easy",
            },
        ]

        res = local_fast_scan.run_scan(
            dry_run=True,
            fetcher=lambda _cfg, _known: sample_jobs,
        )

        assert res["scoring_mode"] == "keywords"
        kept_ids = [j["jobId"] for j in res["jobs"]]
        assert kept_ids == ["100001"]
        assert res["jobs"][0]["fit"] == 5
        assert not (tmp_dir / "state.json").exists()
        assert not (tmp_dir / "batch-input.json").exists()


def test_dry_run_without_ollama_submits_zero_and_does_not_write_state(monkeypatch):
    with tempfile.TemporaryDirectory() as td:
        tmp_dir = Path(td)
        profile_path = _write_temp_profile(
            tmp_dir,
            keywords=["product designer"],
            locations=["Tokyo"],
            min_fit=4,
            daily_limit=10,
            prefer_external_ats=True,
        )
        _configure_profile_env(monkeypatch, tmp_dir, profile_path)

        import local_fast_scan
        import scan
        importlib.reload(local_fast_scan)
        importlib.reload(scan)
        monkeypatch.setattr(local_fast_scan.shutil, "which", lambda _name: None)

        ext_called = []
        easy_called = []

        sample_jobs = [
            {
                "jobId": "100010",
                "title": "Product Designer",
                "company": "DesignStudio",
                "location": "Tokyo, Japan",
                "url": "https://www.linkedin.com/jobs/view/100010/",
                "description": "Looking for a Product Designer to own design systems.",
                "channels": ["external", "easy"],
                "externalUrl": "https://boards.example.com/100010",
                "easyApply": True,
            }
        ]

        out = asyncio.run(
            scan.run_pipeline(
                dry_run=True,
                fetcher=lambda _cfg, _known: sample_jobs,
                external_executor=lambda *a: ext_called.append(a),
                easy_executor=lambda *a: easy_called.append(a),
            )
        )

        assert out["scan_result"]["scoring_mode"] == "keywords"
        assert len(out["plan"]["selected"]) == 1
        assert out["plan"]["selected"][0]["chosenChannel"] == "external"
        assert ext_called == []
        assert easy_called == []
        assert not (tmp_dir / "state.json").exists()
        assert not (tmp_dir / "batch-input.json").exists()


def test_dry_run_cli_offline_handles_unreachable_network_cleanly():
    with tempfile.TemporaryDirectory() as td:
        tmp_dir = Path(td)
        profile_path = _write_temp_profile(
            tmp_dir,
            keywords=["operations analyst"],
            locations=["Tokyo"],
            min_fit=4,
            daily_limit=5,
        )
        env = os.environ.copy()
        env["APPLYKIT_DIR"] = str(tmp_dir)
        env["APPLYKIT_PROFILE"] = str(profile_path)
        env["PATH"] = "/usr/bin:/bin"  # ensure no ollama on PATH
        # Force requests to fail immediately offline via sitecustomize/python -c wrapper
        code = (
            "import requests, scan; "
            "requests.get = lambda *a, **kw: (_ for _ in ()).throw(ConnectionError('offline')); "
            "raise SystemExit(scan.main(['--dry-run']))"
        )
        res = subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, res.stderr + res.stdout
        assert "DRY RUN" in res.stdout
        assert not (tmp_dir / "state.json").exists()


def test_scan_only_writes_state_json_and_does_not_apply(monkeypatch):
    with tempfile.TemporaryDirectory() as td:
        tmp_dir = Path(td)
        profile_path = _write_temp_profile(
            tmp_dir,
            keywords=["solutions architect"],
            locations=["Austin"],
            min_fit=4,
            daily_limit=10,
            prefer_external_ats=True,
        )
        _configure_profile_env(monkeypatch, tmp_dir, profile_path)

        import local_fast_scan
        import scan
        importlib.reload(local_fast_scan)
        importlib.reload(scan)
        monkeypatch.setattr(local_fast_scan.shutil, "which", lambda _name: None)
        # Ensure fallback state writer is tested cleanly even if tracker.py is added later
        monkeypatch.setattr(local_fast_scan, "JOBS_TG_PY", tmp_dir / "nonexistent_tracker.py")

        apply_invoked = []
        sample_jobs = [
            {
                "jobId": "100021",
                "title": "Solutions Architect",
                "company": "CloudCo",
                "location": "Austin",
                "url": "https://www.linkedin.com/jobs/view/100021/",
                "description": "Enterprise solutions architect designing cloud systems.",
                "applyType": "easy",
            },
            {
                "jobId": "100022",
                "title": "Office Assistant",
                "company": "PaperCo",
                "location": "Austin",
                "url": "https://www.linkedin.com/jobs/view/100022/",
                "description": "Manage reception desk.",
                "applyType": "easy",
            },
        ]

        out = asyncio.run(
            scan.run_pipeline(
                scan_only=True,
                fetcher=lambda _cfg, _known: sample_jobs,
                external_executor=lambda *a: apply_invoked.append(("ext", a)),
                easy_executor=lambda *a: apply_invoked.append(("easy", a)),
            )
        )

        assert out["mode"] == "scan-only"
        assert apply_invoked == []
        state_file = tmp_dir / "state.json"
        assert state_file.exists()
        state = json.loads(state_file.read_text(encoding="utf-8"))
        assert "100021" in state["jobs"]
        assert state["jobs"]["100021"]["status"] == "pending"
        assert "100022" not in state["jobs"]


def test_apply_only_filters_pending_and_respects_limit_override(monkeypatch):
    with tempfile.TemporaryDirectory() as td:
        tmp_dir = Path(td)
        profile_path = _write_temp_profile(
            tmp_dir,
            keywords=["analyst"],
            locations=["Austin"],
            min_fit=4,
            daily_limit=20,
            prefer_external_ats=True,
        )
        _configure_profile_env(monkeypatch, tmp_dir, profile_path)

        # Seed state.json with 7 pending (above min_fit), 1 pending (below min_fit), and 2 non-pending
        jobs_map = {}
        for i in range(1, 8):
            jid = f"20000{i}"
            jobs_map[jid] = {
                "jobId": jid,
                "title": f"Role {i}",
                "company": f"Company {i}",
                "url": f"https://www.linkedin.com/jobs/view/{jid}/",
                "applyType": "external" if i <= 4 else "easy",
                "fit": 5 if i % 2 == 0 else 4,
                "status": "pending",
            }
        jobs_map["200008"] = {
            "jobId": "200008",
            "title": "Low Fit Role",
            "company": "Co 8",
            "url": "https://www.linkedin.com/jobs/view/200008/",
            "applyType": "external",
            "fit": 2,
            "status": "pending",
        }
        jobs_map["200009"] = {
            "jobId": "200009",
            "title": "Already Applied Role",
            "company": "Co 9",
            "url": "https://www.linkedin.com/jobs/view/200009/",
            "applyType": "external",
            "fit": 5,
            "status": "applied",
        }
        jobs_map["200010"] = {
            "jobId": "200010",
            "title": "Closed Role",
            "company": "Co 10",
            "url": "https://www.linkedin.com/jobs/view/200010/",
            "applyType": "easy",
            "fit": 5,
            "status": "closed",
        }
        (tmp_dir / "state.json").write_text(
            json.dumps({"version": 2, "jobs": jobs_map}, indent=2),
            encoding="utf-8",
        )

        import scan
        importlib.reload(scan)

        dispatched = []

        async def fake_ext(jobs, limit, dry_run):
            dispatched.append(("external", [j["jobId"] for j in jobs], limit, dry_run))
            return len(jobs)

        async def fake_easy(jobs, limit, dry_run):
            dispatched.append(("easy", [j["jobId"] for j in jobs], limit, dry_run))
            return len(jobs)

        out = asyncio.run(
            scan.run_pipeline(
                apply_only=True,
                limit=5,
                dry_run=False,
                external_executor=fake_ext,
                easy_executor=fake_easy,
            )
        )

        assert out["plan"]["limit"] == 5
        selected_ids = [j["jobId"] for j in out["plan"]["selected"]]
        assert len(selected_ids) == 5
        assert "200008" not in selected_ids
        assert "200009" not in selected_ids
        assert "200010" not in selected_ids
        # All 4 external jobs (fit >= 4) + top 1 easy job (fit 5 = 200006)
        assert [d[0] for d in dispatched] == ["external", "easy"]
        assert dispatched[0][1] == ["200002", "200004", "200001", "200003"]
        assert dispatched[1][1] == ["200006"]


def test_prefer_external_ats_routing_and_ordering_for_dual_channel_jobs(monkeypatch):
    with tempfile.TemporaryDirectory() as td:
        tmp_dir = Path(td)
        dual_jobs = [
            {
                "jobId": "300001",
                "title": "Dual Channel Role",
                "company": "DualCorp",
                "fit": 5,
                "channels": ["easy", "external"],
                "externalUrl": "https://ats.dualcorp.example/apply",
                "easyApply": True,
            },
            {
                "jobId": "300001",
                "title": "Dual Channel Role",
                "company": "DualCorp",
                "fit": 5,
                "applyType": "easy",
            },
            {
                "jobId": "300002",
                "title": "Easy Only Role",
                "company": "EasyCorp",
                "fit": 5,
                "applyType": "easy",
            },
            {
                "jobId": "300003",
                "title": "External Only Role",
                "company": "ExtCorp",
                "fit": 5,
                "applyType": "external",
                "externalUrl": "https://ats.extcorp.example/apply",
            },
        ]

        # Case 1: prefer_external_ats = True
        p1 = _write_temp_profile(
            tmp_dir,
            keywords=["role"],
            locations=["Austin"],
            min_fit=4,
            daily_limit=10,
            prefer_external_ats=True,
        )
        _configure_profile_env(monkeypatch, tmp_dir, p1)
        import scan
        importlib.reload(scan)

        cfg_true = scan.applykit_profile.search_config()
        plan_true = scan.route_jobs(dual_jobs, cfg_true)
        assert plan_true["dispatch_order"] == ["external", "easy"]
        assert [j["jobId"] for j in plan_true["external"]] == ["300001", "300003"]
        assert [j["jobId"] for j in plan_true["easy"]] == ["300002"]
        assert [j["jobId"] for j in plan_true["selected"]] == ["300001", "300003", "300002"]

        # Case 2: prefer_external_ats = False
        p2 = _write_temp_profile(
            tmp_dir,
            keywords=["role"],
            locations=["Austin"],
            min_fit=4,
            daily_limit=10,
            prefer_external_ats=False,
        )
        _configure_profile_env(monkeypatch, tmp_dir, p2)
        importlib.reload(scan)

        cfg_false = scan.applykit_profile.search_config()
        plan_false = scan.route_jobs(dual_jobs, cfg_false)
        assert plan_false["dispatch_order"] == ["easy", "external"]
        assert [j["jobId"] for j in plan_false["easy"]] == ["300001", "300002"]
        assert [j["jobId"] for j in plan_false["external"]] == ["300003"]
        assert [j["jobId"] for j in plan_false["selected"]] == ["300001", "300002", "300003"]


def test_ask_user_guard_for_id_numbers(monkeypatch):
    with tempfile.TemporaryDirectory() as td:
        tmp_dir = Path(td)
        profile_path = _write_temp_profile(
            tmp_dir,
            keywords=["analyst"],
            locations=["Austin"],
        )
        _configure_profile_env(monkeypatch, tmp_dir, profile_path)

        import applykit_profile
        import external_apply_agent
        import playwright_direct_apply
        importlib.reload(external_apply_agent)
        importlib.reload(playwright_direct_apply)

        val, _ = external_apply_agent.match_fact_for_text_field("NRIC / FIN Number")
        assert val == applykit_profile.ASK_USER
        val2, _ = external_apply_agent.match_fact_for_text_field("Unique Identification Number")
        assert val2 == applykit_profile.ASK_USER

        city_val, _ = external_apply_agent.match_fact_for_text_field("City")
        assert city_val == "Austin"
        school_val, _ = external_apply_agent.match_fact_for_text_field("University / School")
        assert school_val == "Example Institute of Technology"
        assert playwright_direct_apply.resolve_option("Which university do you attend?", ["Other", "Example Institute of Technology"]) == "Example Institute of Technology"
        assert playwright_direct_apply.resolve_option("What is your nationality?", ["United Kingdom", "United States", "Other"]) == "United Kingdom"


def test_cli_apply_only_dry_run_end_to_end():
    with tempfile.TemporaryDirectory() as td:
        tmp_dir = Path(td)
        profile_path = _write_temp_profile(
            tmp_dir,
            keywords=["analyst"],
            locations=["Austin"],
            min_fit=4,
            daily_limit=10,
            prefer_external_ats=True,
        )
        state_path = tmp_dir / "state.json"
        initial_state = {
            "version": 2,
            "jobs": {
                "400001": {
                    "jobId": "400001",
                    "title": "Supply Analyst",
                    "company": "AlphaCo",
                    "applyType": "external",
                    "channels": ["external", "easy"],
                    "externalUrl": "https://ats.alphaco.example/1",
                    "fit": 5,
                    "status": "pending",
                },
                "400002": {
                    "jobId": "400002",
                    "title": "Done Job",
                    "company": "BetaCo",
                    "applyType": "easy",
                    "fit": 5,
                    "status": "applied",
                },
            },
        }
        state_path.write_text(json.dumps(initial_state, indent=2), encoding="utf-8")

        env = os.environ.copy()
        env["APPLYKIT_DIR"] = str(tmp_dir)
        env["APPLYKIT_PROFILE"] = str(profile_path)
        res = subprocess.run(
            [sys.executable, str(REPO_ROOT / "scan.py"), "--apply-only", "--dry-run", "--limit", "5"],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, res.stderr + res.stdout
        assert "AlphaCo - Supply Analyst" in res.stdout
        assert "BetaCo" not in res.stdout
        assert "[external]" in res.stdout
        assert "DRY RUN" in res.stdout
        # state.json must remain untouched
        assert json.loads(state_path.read_text(encoding="utf-8")) == initial_state


def test_scan_cli_rejects_hardcoded_search_flags():
    res = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scan.py"), "--keywords", "data"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode != 0


def test_apply_executors_dry_run_do_not_launch_browser(monkeypatch):
    with tempfile.TemporaryDirectory() as td:
        tmp_dir = Path(td)
        profile_path = _write_temp_profile(
            tmp_dir,
            keywords=["analyst"],
            locations=["Austin"],
            min_fit=4,
            daily_limit=5,
        )
        _configure_profile_env(monkeypatch, tmp_dir, profile_path)

        import external_apply_agent
        import playwright_direct_apply
        importlib.reload(external_apply_agent)
        importlib.reload(playwright_direct_apply)

        def fail_playwright():
            raise AssertionError("async_playwright should not be invoked in dry_run")

        monkeypatch.setattr(playwright_direct_apply, "async_playwright", fail_playwright)
        monkeypatch.setattr(external_apply_agent, "async_playwright", fail_playwright)

        easy_res = asyncio.run(
            playwright_direct_apply.run_apply(
                dry_run=True,
                jobs=[{"jobId": "500001", "company": "CoA", "title": "Analyst", "fit": 5, "applyType": "easy"}],
            )
        )
        ext_res = asyncio.run(
            external_apply_agent.run_external_batch(
                dry_run=True,
                jobs=[{"jobId": "500002", "company": "CoB", "title": "Analyst", "fit": 5, "applyType": "external"}],
            )
        )
        assert easy_res == 0
        assert ext_res == 0


def test_full_scan_and_apply_pipeline_deduplicates_and_orders(monkeypatch):
    with tempfile.TemporaryDirectory() as td:
        tmp_dir = Path(td)
        profile_path = _write_temp_profile(
            tmp_dir,
            keywords=["supply analyst"],
            locations=["Austin"],
            min_fit=4,
            daily_limit=10,
            prefer_external_ats=False,
        )
        _configure_profile_env(monkeypatch, tmp_dir, profile_path)

        import local_fast_scan
        import scan
        importlib.reload(local_fast_scan)
        importlib.reload(scan)
        monkeypatch.setattr(local_fast_scan.shutil, "which", lambda _name: None)
        monkeypatch.setattr(local_fast_scan, "JOBS_TG_PY", tmp_dir / "nonexistent_tracker.py")

        sample_jobs = [
            {
                "jobId": "600001",
                "title": "Supply Analyst",
                "company": "DualCo",
                "location": "Austin",
                "description": "Supply analyst role.",
                "channels": ["external", "easy"],
                "externalUrl": "https://ats.dualco.example/1",
                "easyApply": True,
            },
            {
                "jobId": "600002",
                "title": "Supply Analyst Lead",
                "company": "ExtOnlyCo",
                "location": "Austin",
                "description": "Supply analyst work.",
                "applyType": "external",
                "externalUrl": "https://ats.extonly.example/2",
            },
        ]

        dispatched = []

        async def fake_ext(jobs, limit, dry_run):
            dispatched.append(("external", [j["jobId"] for j in jobs]))
            return len(jobs)

        async def fake_easy(jobs, limit, dry_run):
            dispatched.append(("easy", [j["jobId"] for j in jobs]))
            return len(jobs)

        out = asyncio.run(
            scan.run_pipeline(
                dry_run=False,
                fetcher=lambda _cfg, _known: sample_jobs,
                external_executor=fake_ext,
                easy_executor=fake_easy,
            )
        )

        assert out["applied"] == {"easy": 1, "external": 1}
        # prefer_external_ats=False => easy runs first with dual-channel 600001, then external with 600002
        assert dispatched == [("easy", ["600001"]), ("external", ["600002"])]


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
