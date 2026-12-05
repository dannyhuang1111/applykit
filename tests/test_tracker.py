"""tracker.py 與 local_mail_tracker.py 的離線隔離測試。

所有測試一律使用 tempfile.TemporaryDirectory() 與 APPLYKIT_DIR 環境變數，
絕不讀寫真實 ~/.applykit 或 repo 目錄，也不發送任何外部網路請求。
"""

import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TRACKER_PY = ROOT / "tracker.py"
MAIL_TRACKER_PY = ROOT / "local_mail_tracker.py"

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import tracker  # noqa: E402


class _WebhookRecorder:
    """本機臨時 HTTP 伺服器，用來驗證可選 webhook 的真實 POST JSON 呼叫。"""

    def __init__(self, status_code=200):
        self.requests = []
        self.status_code = status_code
        recorder = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length).decode("utf-8", "replace")
                recorder.requests.append({
                    "path": self.path,
                    "content_type": self.headers.get("Content-Type", ""),
                    "body": json.loads(raw) if raw else {},
                })
                self.send_response(recorder.status_code)
                self.end_headers()
                self.wfile.write(b"ok")

            def log_message(self, format, *args):
                return

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_port}/hook"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc, tb):
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2)


class TrackerTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.applykit_dir = Path(self.tmp.name) / "applykit_data"
        self.applykit_dir.mkdir(parents=True, exist_ok=True)
        self.work_dir = Path(self.tmp.name) / "work"
        self.work_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        self.tmp.cleanup()

    def run_cli(self, *args, extra_env=None, check=False):
        env = os.environ.copy()
        env["APPLYKIT_DIR"] = str(self.applykit_dir)
        env["APPLYKIT_PROFILE"] = str(self.applykit_dir / "profile.yaml")
        env.pop("APPLYKIT_WEBHOOK_URL", None)
        env.pop("JOBS_QUIET", None)
        if extra_env:
            env.update(extra_env)
        proc = subprocess.run(
            [sys.executable, str(TRACKER_PY), *args],
            capture_output=True,
            text=True,
            env=env,
        )
        if check and proc.returncode != 0:
            self.fail(f"指令失敗 {args}: rc={proc.returncode}\nstdout={proc.stdout}\nstderr={proc.stderr}")
        return proc

    def read_state(self):
        return json.loads((self.applykit_dir / "state.json").read_text(encoding="utf-8"))

    def write_state(self, state):
        (self.applykit_dir / "state.json").write_text(
            json.dumps(state, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    def write_batch(self, jobs, filtered=None, name="batch.json"):
        p = self.work_dir / name
        p.write_text(
            json.dumps({"jobs": jobs, "filtered": filtered or []}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return p

    def test_empty_state_check_without_profile(self):
        non_existent = Path(self.tmp.name) / "fresh_dir"
        proc = self.run_cli("check", extra_env={"APPLYKIT_DIR": str(non_existent)})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("total=0", proc.stdout)
        self.assertIn("webhook=off", proc.stdout)
        self.assertFalse((ROOT / "state.json").exists())

    def test_add_batch_known_show_and_files_in_applykit_dir(self):
        batch = self.write_batch(
            jobs=[
                {
                    "jobId": "1001",
                    "title": "Data Analyst Intern",
                    "company": "Alpha Corp",
                    "location": "Singapore",
                    "applyType": "easy",
                    "fit": 5,
                    "reason": "Strong SQL and Python match",
                },
                {
                    "jobId": "1002",
                    "title": "ML Intern",
                    "company": "Beta Tech",
                    "applyType": "external",
                    "applyHost": "greenhouse.io",
                    "fit": 4,
                },
            ],
            filtered=[
                {
                    "jobId": "1003",
                    "title": "Senior Architect",
                    "company": "Gamma Ltd",
                    "why": "Not internship",
                }
            ],
        )
        proc = self.run_cli("add-batch", str(batch), check=True)
        self.assertIn("新增 2 個", proc.stdout)
        self.assertIn("不符合 1 個", proc.stdout)

        state = self.read_state()
        self.assertNotIn("tgIndex", state)
        self.assertNotIn("tgMessageIds", state["jobs"]["1001"])
        self.assertEqual(state["jobs"]["1001"]["status"], "pending")
        self.assertEqual(state["jobs"]["1003"]["status"], "filtered")
        self.assertTrue((self.applykit_dir / "tracker.md").is_file())
        self.assertTrue(list((self.applykit_dir / "lists").glob("*.md")))

        known = self.run_cli("known", check=True).stdout.splitlines()
        self.assertEqual(set(known), {"1001", "1002", "1003"})

        show_by_num = json.loads(self.run_cli("show", "1", check=True).stdout)
        self.assertEqual(show_by_num["jobId"], "1001")
        show_by_id = json.loads(self.run_cli("show", "1002", check=True).stdout)
        self.assertEqual(show_by_id["company"], "Beta Tech")

    def test_add_batch_expires_old_pending_jobs(self):
        old_iso = (datetime.now().astimezone() - timedelta(days=9)).isoformat(timespec="seconds")
        self.write_state({
            "version": 1,
            "lastRunAt": None,
            "latestBatch": None,
            "jobs": {
                "1099": {
                    "jobId": "1099",
                    "title": "Old Pending Role",
                    "company": "Legacy Co",
                    "status": "pending",
                    "firstSeenAt": old_iso,
                    "updatedAt": old_iso,
                }
            },
        })
        batch = self.write_batch([{"jobId": "1100", "title": "Fresh Role", "company": "New Co", "fit": 5}])
        proc = self.run_cli("add-batch", str(batch), check=True)
        self.assertIn("過期收起 1 個", proc.stdout)
        self.assertEqual(self.read_state()["jobs"]["1099"]["status"], "expired")

    def test_queue_ids_and_pending_only(self):
        batch = self.write_batch([
            {"jobId": "2001", "title": "Role A", "company": "Comp A", "fit": 5},
            {"jobId": "2002", "title": "Role B", "company": "Comp B", "fit": 4},
            {"jobId": "2003", "title": "Role C", "company": "Comp C", "fit": 3},
        ])
        self.run_cli("add-batch", str(batch), check=True)
        self.run_cli("mark", "2002", "needs_account", "login required on workday.com", check=True)

        ans_file = self.work_dir / "ans.json"
        ans_file.write_text(json.dumps([{"q": "Start date?", "a": "May 2027"}]), encoding="utf-8")
        self.run_cli("set-answers", "2003", "--file", str(ans_file), check=True)

        all_ids = self.run_cli("queue-ids", check=True).stdout.strip().split()
        self.assertEqual(all_ids, ["2001", "2002", "2003"])

        pending_only = self.run_cli("queue-ids", "--pending-only", check=True).stdout.strip().split()
        self.assertEqual(pending_only, ["2001"])

        # 有未回答標記時，不應出現在 queue-ids
        unanswered_file = self.work_dir / "ans_unanswered.json"
        unanswered_file.write_text(json.dumps([{"q": "ID?", "a": "請你回覆"}]), encoding="utf-8")
        self.run_cli("set-answers", "2003", "--file", str(unanswered_file), check=True)
        all_ids_after = self.run_cli("queue-ids", check=True).stdout.strip().split()
        self.assertEqual(all_ids_after, ["2001", "2002"])

    def test_mark_statuses_and_failed_returns_to_pending(self):
        batch = self.write_batch([
            {"jobId": "3001", "title": "R1", "company": "C1", "fit": 5},
            {"jobId": "3002", "title": "R2", "company": "C2", "fit": 5},
            {"jobId": "3003", "title": "R3", "company": "C3", "fit": 5},
            {"jobId": "3004", "title": "R4", "company": "C4", "fit": 5},
            {"jobId": "3005", "title": "R5", "company": "C5", "fit": 5},
            {"jobId": "3006", "title": "R6", "company": "C6", "fit": 5},
            {"jobId": "3007", "title": "R7", "company": "C7", "fit": 5},
        ])
        self.run_cli("add-batch", str(batch), check=True)

        self.run_cli("mark", "3001", "applied", "easy apply", check=True)
        self.run_cli("mark", "3002", "applied_manually", "submitted on site", check=True)
        self.run_cli("mark", "3003", "already_applied", check=True)
        self.run_cli("mark", "3004", "skipped", "not relevant", check=True)
        self.run_cli("mark", "3005", "closed", "no longer accepting", check=True)
        self.run_cli("mark", "3006", "needs_user", "captcha", check=True)

        self.assertEqual(self.run_cli("claim", "3007", "local-1").returncode, 0)
        self.run_cli("mark", "3007", "failed", "timeout", check=True)

        state = self.read_state()
        self.assertEqual(state["jobs"]["3001"]["status"], "applied")
        self.assertEqual(state["jobs"]["3001"]["stage"], "已投遞")
        self.assertEqual(state["jobs"]["3002"]["status"], "applied_manually")
        self.assertEqual(state["jobs"]["3003"]["status"], "already_applied")
        self.assertEqual(state["jobs"]["3004"]["status"], "skipped")
        self.assertEqual(state["jobs"]["3005"]["status"], "closed")
        self.assertEqual(state["jobs"]["3006"]["status"], "needs_user")
        self.assertEqual(state["jobs"]["3007"]["status"], "pending")
        self.assertEqual(state["jobs"]["3007"]["note"], "timeout")
        self.assertNotIn("claimedBy", state["jobs"]["3007"])

        apply_log = (self.applykit_dir / "apply_log.md").read_text(encoding="utf-8")
        self.assertIn("C1", apply_log)
        self.assertIn("C2", apply_log)

    def test_track_stage_history_applied_list_and_quiet(self):
        batch = self.write_batch([
            {"jobId": "4001", "title": "Data Science Intern", "company": "Orion Labs", "fit": 5}
        ])
        self.run_cli("add-batch", str(batch), check=True)
        self.run_cli("mark", "4001", "applied", check=True)

        with _WebhookRecorder() as srv:
            env = {"APPLYKIT_WEBHOOK_URL": srv.url}
            self.run_cli("track", "4001", "已讀", "viewed", extra_env=env, check=True)
            self.run_cli("track", "4001", "已讀", "same stage again", extra_env=env, check=True)
            self.run_cli("track", "4001", "測驗", "coding test", "--quiet", extra_env=env, check=True)
            self.run_cli("track", "4001", "面試", "round 1", extra_env=env, check=True)

            # 只有「已讀」與「面試」兩次變更發送 webhook（重複階段與 --quiet 不發）
            self.assertEqual(len(srv.requests), 2)
            self.assertIn("已讀", srv.requests[0]["body"]["text"])
            self.assertIn("面試", srv.requests[1]["body"]["text"])

        state = self.read_state()
        history = [h["stage"] for h in state["jobs"]["4001"]["stageHistory"]]
        self.assertEqual(history, ["已投遞", "已讀", "測驗", "面試"])

        applied = json.loads(self.run_cli("applied-list", check=True).stdout)
        self.assertEqual(len(applied), 1)
        self.assertEqual(applied[0]["jobId"], "4001")
        self.assertEqual(applied[0]["stage"], "面試")

    def test_claim_ownership_and_status_guards(self):
        batch = self.write_batch([
            {"jobId": "5001", "title": "Analyst", "company": "Delta", "fit": 5},
            {"jobId": "5002", "title": "Engineer", "company": "Epsilon", "fit": 5},
        ])
        self.run_cli("add-batch", str(batch), check=True)

        self.assertEqual(self.run_cli("claim", "5001", "local-a").returncode, 0)
        # 同一 owner 可重入
        self.assertEqual(self.run_cli("claim", "5001", "local-a").returncode, 0)
        # 不同 owner 在 TTL 內會被阻擋
        p_other = self.run_cli("claim", "5001", "local-b")
        self.assertEqual(p_other.returncode, 1)
        self.assertIn("local-a", p_other.stdout)

        # local* 不得認領 needs_account；非 local* 可以
        self.run_cli("mark", "5002", "needs_account", "login", check=True)
        self.assertEqual(self.run_cli("claim", "5002", "local-a").returncode, 1)
        self.assertEqual(self.run_cli("claim", "5002", "queue-worker").returncode, 0)

    def test_dupe_check_company_matching_and_rules(self):
        today = datetime.now().astimezone().date().isoformat()
        yesterday = (datetime.now().astimezone().date() - timedelta(days=1)).isoformat()

        # 1. EY vs KeyReply 不應誤判（詞級前綴，非子字串）
        self.assertFalse(tracker._same_company("EY", "KeyReply"))
        # 2. Micron vs Micron Technology 應命中
        self.assertTrue(tracker._same_company("Micron", "Micron Technology"))
        self.assertTrue(tracker._same_company("PwC", "PwC Singapore Pte Ltd"))

        self.write_state({
            "version": 1,
            "lastRunAt": None,
            "latestBatch": None,
            "jobs": {
                "6001": {"jobId": "6001", "company": "KeyReply", "title": "AI Intern", "status": "applied", "appliedAt": f"{yesterday}T10:00:00+08:00"},
                "6002": {"jobId": "6002", "company": "EY", "title": "Data Intern", "status": "pending"},
                "6003": {"jobId": "6003", "company": "Micron Technology", "title": "DS Intern", "status": "applied", "appliedAt": f"{yesterday}T10:00:00+08:00"},
                "6004": {"jobId": "6004", "company": "Micron", "title": "DA Intern", "status": "pending"},
                "6005": {
                    "jobId": "6005",
                    "company": "Interviewed Co",
                    "title": "Past Role",
                    "status": "applied",
                    "appliedAt": f"{today}T09:00:00+08:00",
                    "stage": "未錄取",
                    "stageHistory": [{"stage": "已投遞", "at": f"{today}T09:00:00+08:00"}, {"stage": "面試", "at": f"{today}T10:00:00+08:00"}, {"stage": "未錄取", "at": f"{today}T11:00:00+08:00"}],
                },
                "6006": {"jobId": "6006", "company": "Interviewed Co", "title": "New Role", "status": "pending"},
                "6007": {"jobId": "6007", "company": "SameDay Co", "title": "Role 1", "status": "applied", "appliedAt": f"{today}T09:00:00+08:00"},
                "6008": {"jobId": "6008", "company": "SameDay Co", "title": "Role 2", "status": "pending"},
                "6009": {"jobId": "6009", "company": "CapCo", "title": "Cap 1", "status": "applied", "appliedAt": f"{today}T09:00:00+08:00"},
                "6010": {"jobId": "6010", "company": "CapCo", "title": "Cap 2", "status": "applied", "appliedAt": f"{today}T10:00:00+08:00"},
                "6011": {"jobId": "6011", "company": "CapCo", "title": "Cap 3", "status": "pending"},
                "6012": {
                    "jobId": "6012",
                    "company": "OfferCo",
                    "title": "Offered Role",
                    "status": "applied",
                    "appliedAt": f"{today}T09:00:00+08:00",
                    "stage": "錄取",
                    "stageHistory": [{"stage": "錄取", "at": f"{today}T12:00:00+08:00"}],
                },
                "6013": {"jobId": "6013", "company": "OfferCo", "title": "Another Role", "status": "pending"},
            },
        })

        # EY vs KeyReply -> 可投 (exit 0)
        self.assertEqual(self.run_cli("dupe-check", "6002").returncode, 0)
        # Micron vs Micron Technology（昨天投過）-> 阻擋 (exit 2)
        p_micron = self.run_cli("dupe-check", "6004")
        self.assertEqual(p_micron.returncode, 2)
        # 面試過／錄取過的公司（含 stageHistory 曾達面試或錄取）即使今天也永不再投 (exit 2)
        p_interview = self.run_cli("dupe-check", "6006")
        self.assertEqual(p_interview.returncode, 2)
        self.assertIn("面試過的公司", p_interview.stdout)
        p_offer = self.run_cli("dupe-check", "6013")
        self.assertEqual(p_offer.returncode, 2)
        self.assertIn("面試過的公司", p_offer.stdout)
        # 同日僅投過 1 筆 (< SAME_DAY_CAP=2) 不誤擋 (exit 0)
        self.assertEqual(self.run_cli("dupe-check", "6008").returncode, 0)
        # 同日已達 SAME_DAY_CAP=2 阻擋 (exit 2)
        self.assertEqual(self.run_cli("dupe-check", "6011").returncode, 2)

    def test_webhook_disabled_by_default_optional_trigger_and_failure_resilience(self):
        batch = self.write_batch([
            {"jobId": "7001", "title": "Analytics Intern", "company": "Zeta", "fit": 5}
        ])
        self.run_cli("add-batch", str(batch), check=True)

        # 未設定 webhook 時，post / say / tracker --send 都必須安靜成功
        p_post = self.run_cli("post", check=True)
        self.assertEqual(p_post.stdout.strip(), "")
        self.run_cli("say", "hello without webhook", check=True)
        self.run_cli("tracker", "--send", check=True)

        # 透過 profile.yaml 設定 webhook 時會觸發 POST JSON（走 applykit_profile.webhook_url()）
        with _WebhookRecorder() as srv:
            (self.applykit_dir / "profile.yaml").write_text(
                "\n".join([
                    "identity:",
                    '  first_name: "Test"',
                    '  last_name: "User"',
                    '  email: "you@example.com"',
                    "work_authorization:",
                    '  status: "Citizen"',
                    "education:",
                    '  current_school: "Example Univ"',
                    "documents:",
                    '  resume: "resume.pdf"',
                    "notifications:",
                    f'  webhook_url: "{srv.url}"',
                    "",
                ]),
                encoding="utf-8",
            )
            self.run_cli("post", check=True)
            self.run_cli("say", "ping from test", check=True)
            self.assertEqual(len(srv.requests), 2)
            self.assertIn("Zeta", srv.requests[0]["body"]["text"])
            self.assertEqual(srv.requests[1]["body"]["text"], "ping from test")
            # 同一批次已發送過就不會重複發送
            p_repost = self.run_cli("post", check=True)
            self.assertIn("已經發送過了", p_repost.stdout)
            self.assertEqual(len(srv.requests), 2)

        # webhook 回傳 HTTP 500 失敗時，只記 stderr，絕不中斷狀態機更新
        self.run_cli("mark", "7001", "applied", check=True)
        with _WebhookRecorder(status_code=500) as bad_srv:
            p_track = self.run_cli("track", "7001", "測驗", extra_env={"APPLYKIT_WEBHOOK_URL": bad_srv.url})
            self.assertEqual(p_track.returncode, 0, p_track.stderr)
            self.assertIn("webhook", p_track.stderr)
            self.assertEqual(self.read_state()["jobs"]["7001"]["stage"], "測驗")

    def test_lock_unlock_and_accounts(self):
        self.run_cli("lock", check=True)
        self.assertTrue((self.applykit_dir / "run.lock").is_file())
        self.assertNotEqual(self.run_cli("lock").returncode, 0)
        self.run_cli("unlock", check=True)
        self.assertFalse((self.applykit_dir / "run.lock").exists())

        batch = self.write_batch([{"jobId": "7101", "title": "Ops Intern", "company": "Acme", "fit": 4}])
        self.run_cli("add-batch", str(batch), check=True)
        self.run_cli("mark", "7101", "needs_account", "acme.wd3.myworkdayjobs.com", check=True)
        acc = self.run_cli("accounts", check=True).stdout
        self.assertIn("Acme", acc)
        self.assertIn("acme.wd3.myworkdayjobs.com", acc)

    def test_local_mail_tracker_points_to_tracker_py_and_runs_offline(self):
        import local_mail_tracker

        self.assertEqual(local_mail_tracker.JOBS_TG_PY, ROOT / "tracker.py")
        self.assertFalse(hasattr(local_mail_tracker, "JOB_APPLY_DIR"))

        # 無 profile.yaml 時 import 與 --help 均能成功
        env = os.environ.copy()
        env["APPLYKIT_DIR"] = str(self.applykit_dir)
        env["APPLYKIT_PROFILE"] = str(self.applykit_dir / "missing_profile.yaml")
        import_proc = subprocess.run(
            [sys.executable, "-c", "import local_mail_tracker; assert local_mail_tracker._F == {}"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            env=env,
        )
        self.assertEqual(import_proc.returncode, 0, import_proc.stderr)
        help_proc = subprocess.run(
            [sys.executable, str(MAIL_TRACKER_PY), "--help"],
            capture_output=True,
            text=True,
            env=env,
        )
        self.assertEqual(help_proc.returncode, 0, help_proc.stderr)

        # 驗證 local_mail_tracker 透過 tracker.py 讀取 applied-list 並推進階段
        batch = self.write_batch([{"jobId": "7201", "title": "Data Intern", "company": "Nova", "fit": 5}])
        self.run_cli("add-batch", str(batch), check=True)
        self.run_cli("mark", "7201", "applied", check=True)

        old_dir = os.environ.get("APPLYKIT_DIR")
        old_prof = os.environ.get("APPLYKIT_PROFILE")
        try:
            os.environ["APPLYKIT_DIR"] = str(self.applykit_dir)
            os.environ["APPLYKIT_PROFILE"] = str(self.applykit_dir / "missing_profile.yaml")
            applied = local_mail_tracker.get_applied_jobs()
            self.assertEqual(len(applied), 1)
            self.assertEqual(applied[0]["jobId"], "7201")
            local_mail_tracker.sync_stage_to_tracker(applied[0], "求職申請/面試", "Interview invite from Nova")
        finally:
            if old_dir is None:
                os.environ.pop("APPLYKIT_DIR", None)
            else:
                os.environ["APPLYKIT_DIR"] = old_dir
            if old_prof is None:
                os.environ.pop("APPLYKIT_PROFILE", None)
            else:
                os.environ["APPLYKIT_PROFILE"] = old_prof

        self.assertEqual(self.read_state()["jobs"]["7201"]["stage"], "面試")


if __name__ == "__main__":
    unittest.main()
