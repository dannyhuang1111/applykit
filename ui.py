#!/usr/bin/env python3
"""applykit ui —— 本機網頁介面，給不想開終端機的人。

    python3 ui.py              起服務並印出網址
    python3 ui.py --port 8899  指定埠口
    python3 ui.py --no-open    不要自動開瀏覽器

只綁 127.0.0.1，網址帶一次性 token。這台電腦以外連不進來。

**這個介面不會送出任何申請。** 審核頁只跑 scan.py 的 --dry-run，
真正投遞仍然只能由你在終端機拿掉 --dry-run。理由是 README 要你
「先用 --dry-run 跑幾天，看它挑的東西你認不認得」——如果網頁上有一顆
送出鈕，那個判斷期就被繞過了，而被繞過的代價是替你送出錯的申請。
"""
import argparse
import asyncio
import contextlib
import io
import json
import os
import secrets
import sys
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import profile_schema as S  # noqa: E402

HOST = "127.0.0.1"
TOKEN = secrets.token_urlsafe(16)
INDEX = HERE / "ui_index.html"


def _profile_paths():
    """每次呼叫都重讀環境變數，測試才能換目錄。"""
    cfg = Path(os.environ.get("APPLYKIT_DIR") or (Path.home() / ".applykit"))
    prof = Path(os.environ.get("APPLYKIT_PROFILE") or (cfg / "profile.yaml"))
    return cfg, prof


def load_profile():
    import yaml
    _, prof_path = _profile_paths()
    if prof_path.exists():
        return yaml.safe_load(prof_path.read_text(encoding="utf-8")) or {}
    example = HERE / "profile.example.yaml"
    if example.exists():
        return yaml.safe_load(example.read_text(encoding="utf-8")) or {}
    return {}


# ---------- 各頁要的資料 ----------

def api_schema():
    """欄位定義加現值。跟 setup.py 讀的是同一張表。"""
    prof = load_profile()
    _, prof_path = _profile_paths()
    sections = []
    for sec in S.SECTIONS:
        d = sec.to_json()
        for f in d["fields"]:
            field = S.field_by_path(f["path"])
            f["value"] = S.read_value(prof, field)
        sections.append(d)
    return {"sections": sections, "profilePath": str(prof_path),
            "exists": prof_path.exists()}


def api_save(values):
    """驗證後寫回 profile.yaml。有錯就全部不寫，回傳每個欄位的錯誤訊息。"""
    import setup as setup_mod
    errors = S.validate_all(values)
    # 證件號碼不該出現在任何欄位裡
    for path, val in values.items():
        if isinstance(val, str) and S.ID_PATTERN.search(val):
            errors[path] = ("看起來像證件號碼。這個工具不收——遇到要求證件號的表單，"
                            "它會停在那一頁讓你本人輸入。")
    if errors:
        return {"ok": False, "errors": errors}
    prof = load_profile()
    for f in S.FIELDS:
        if f.path in values:
            S.write_value(prof, f, values[f.path])
    try:
        path = setup_mod.save(prof)
    except Exception as e:
        return {"ok": False, "errors": {"_": str(e)}}
    return {"ok": True, "profilePath": str(path)}


def api_doctor():
    """跑 doctor.py 拿它原本的輸出。它的格式已經寫得適合給人看，不另造一套。"""
    import subprocess
    r = subprocess.run([sys.executable, str(HERE / "doctor.py")],
                       capture_output=True, text=True, timeout=180)
    out = r.stdout or ""
    fails = [ln.strip() for ln in out.splitlines() if "❌" in ln]
    warns = [ln.strip() for ln in out.splitlines() if "⚠️" in ln]
    return {"output": out, "stderr": r.stderr or "", "exitCode": r.returncode,
            "failCount": len(fails), "warnCount": len(warns)}


def api_dryrun(limit):
    """跑 scan.py 的 dry-run。這裡永遠帶 dry_run=True，沒有另一條路徑。"""
    import scan
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            result = asyncio.run(scan.run_pipeline(dry_run=True, limit=limit))
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}", "log": buf.getvalue()}
    plan = result.get("plan") or {}
    jobs = []
    for j in plan.get("selected") or []:
        jobs.append({
            "company": j.get("company") or "",
            "title": j.get("title") or "",
            "channel": j.get("chosenChannel") or "",
            "fit": j.get("fit"),
            "reason": j.get("reason") or "",
            "gaps": j.get("gaps") or "",
            "url": j.get("url") or j.get("jobUrl") or "",
            "scoringMethod": j.get("scoringMethod") or "",
        })
    cfg = result.get("cfg") or {}
    return {"ok": True, "mode": result.get("mode"), "jobs": jobs,
            "dispatchOrder": plan.get("dispatch_order") or [],
            "limit": plan.get("limit"),
            "cfg": {"keywords": cfg.get("keywords") or [],
                    "locations": cfg.get("locations") or [],
                    "minFit": cfg.get("min_fit"),
                    "preferExternalAts": cfg.get("prefer_external_ats")},
            "log": buf.getvalue()}


def api_tracker():
    """讀投遞狀態，按階段分組。"""
    try:
        import tracker
    except Exception as e:
        return {"ok": False, "error": str(e), "stages": [], "counts": {}}
    try:
        state = tracker.read_state()
    except Exception as e:
        return {"ok": False, "error": str(e), "stages": [], "counts": {}}
    jobs = state.get("jobs") or {}
    if isinstance(jobs, list):
        jobs = {str(i): j for i, j in enumerate(jobs)}
    by_stage = {s: [] for s in tracker.STAGES}
    untracked = []
    for jid, j in jobs.items():
        if j.get("status") not in tracker.APPLIED:
            continue
        stage = j.get("stage") or "已投遞"
        row = {"id": str(jid), "company": j.get("company") or "",
               "title": j.get("title") or "",
               "appliedAt": (j.get("appliedAt") or "")[:10],
               "note": j.get("stageNote") or "",
               "channel": j.get("applyKind") or j.get("chosenChannel") or ""}
        if stage in by_stage:
            by_stage[stage].append(row)
        else:
            untracked.append(row)
    stages = [{"stage": s, "jobs": sorted(by_stage[s], key=lambda r: r["appliedAt"],
                                          reverse=True)} for s in tracker.STAGES]
    counts = {s["stage"]: len(s["jobs"]) for s in stages}
    total = sum(counts.values())
    return {"ok": True, "stages": stages, "counts": counts, "total": total,
            "untracked": untracked}


# ---------- HTTP ----------

class Handler(BaseHTTPRequestHandler):
    server_version = "applykit-ui"

    def log_message(self, fmt, *args):
        # 預設會把每個請求印到 stderr，含 query string。token 不要進 log。
        pass

    def _authed(self, parsed):
        qs = parse_qs(parsed.query)
        given = (qs.get("token") or [""])[0] or self.headers.get("X-Applykit-Token", "")
        return secrets.compare_digest(given, TOKEN)

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        raw = body if isinstance(body, bytes) else str(body).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(raw)

    def _json(self, code, obj):
        self._send(code, json.dumps(obj, ensure_ascii=False))

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/":
            if not self._authed(parsed):
                return self._send(403, "請用終端機印出的那條帶 token 的網址開啟。",
                                  "text/plain; charset=utf-8")
            html = INDEX.read_text(encoding="utf-8").replace("__TOKEN__", TOKEN)
            return self._send(200, html, "text/html; charset=utf-8")
        if not self._authed(parsed):
            return self._json(403, {"error": "token 不對"})
        if parsed.path == "/api/schema":
            return self._json(200, api_schema())
        if parsed.path == "/api/doctor":
            return self._json(200, api_doctor())
        if parsed.path == "/api/tracker":
            return self._json(200, api_tracker())
        if parsed.path == "/api/dryrun":
            qs = parse_qs(parsed.query)
            raw = (qs.get("limit") or ["5"])[0]
            limit = int(raw) if str(raw).isdigit() else 5
            return self._json(200, api_dryrun(max(1, min(limit, 50))))
        return self._json(404, {"error": "沒有這個路徑"})

    def do_POST(self):
        parsed = urlparse(self.path)
        if not self._authed(parsed):
            return self._json(403, {"error": "token 不對"})
        length = int(self.headers.get("Content-Length") or 0)
        try:
            payload = json.loads(self.rfile.read(length) or b"{}")
        except Exception:
            return self._json(400, {"error": "不是合法的 JSON"})
        if parsed.path == "/api/save":
            return self._json(200, api_save(payload.get("values") or {}))
        return self._json(404, {"error": "沒有這個路徑"})


def make_server(port=0):
    return ThreadingHTTPServer((HOST, port), Handler)


def main(argv=None):
    ap = argparse.ArgumentParser(description="applykit 本機網頁介面")
    ap.add_argument("--port", type=int, default=8787)
    ap.add_argument("--no-open", action="store_true", help="不要自動開瀏覽器")
    args = ap.parse_args(argv)

    try:
        httpd = make_server(args.port)
    except OSError as e:
        print(f"埠口 {args.port} 起不來：{e}\n換一個：python3 ui.py --port 8899")
        return 1
    port = httpd.server_address[1]
    url = f"http://{HOST}:{port}/?token={TOKEN}"

    print()
    print("  applykit 介面已啟動")
    print("  ──────────────────────────────────────────")
    print(f"  {url}")
    print()
    print("  只有這台電腦連得進來，網址裡的 token 每次啟動都不一樣。")
    print("  這個介面不會送出任何申請：審核頁只跑 dry-run。")
    print("  Ctrl-C 關閉。")
    print()

    if not args.no_open:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n  關了。")
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
