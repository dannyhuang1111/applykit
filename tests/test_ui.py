"""ui.py 與 profile_schema.py 的離線測試。

一律不連網、不開瀏覽器、不碰使用者真正的 ~/.applykit。
每個測試自己有一個暫存的 APPLYKIT_DIR。
"""
import importlib
import json
import os
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import profile_schema as S  # noqa: E402


# ---------- profile_schema ----------

def test_schema_has_no_id_field():
    """證件號碼永遠不該是個欄位。這條壞掉代表邊界被拆了。"""
    for f in S.FIELDS:
        assert "證件" not in f.label
        assert f.key.lower() not in ("nric", "fin", "passport", "passport_no", "id_number")


def test_required_fields_cover_what_scan_needs():
    """scan 要關鍵字與地區才跑得動，所以它們必須是必填。"""
    required = {f.path for f in S.FIELDS if f.required}
    assert "search.keywords" in required
    assert "search.locations" in required
    assert "documents.resume" in required


def test_validators():
    assert S.v_email("a@b.co") is None
    assert S.v_email("nope") is not None
    assert S.v_phone("+65 80000000") is None  # pii-gate: allow 測試用假號碼
    assert S.v_phone("80000000") is not None  # pii-gate: allow 測試用假號碼
    assert S.v_ym("2026-07") is None
    assert S.v_ym("2026-7") is not None
    assert S.v_ymd("2026-07-01") is None
    assert S.v_daily_limit("20") is None
    assert S.v_daily_limit("0") is not None
    assert S.v_daily_limit("51") is not None


def test_bool_roundtrip_writes_paired_field():
    prof = {}
    f = S.field_by_path("work_authorization.needs_sponsorship")
    S.write_value(prof, f, "no")
    assert prof["work_authorization"]["needs_sponsorship"] is False
    assert prof["work_authorization"]["can_work_without_sponsorship"] is True
    assert S.read_value(prof, f) == "no"


def test_false_bool_is_not_treated_as_missing():
    """doctor 以前把 False 當成缺值。這條守住那個回歸。"""
    prof = {"availability": {"credit_bearing": False}}
    f = S.field_by_path("availability.credit_bearing")
    assert S.read_value(prof, f) == "no"
    assert f.validate(S.read_value(prof, f)) is None


def test_csv_roundtrip():
    prof = {}
    f = S.field_by_path("search.keywords")
    S.write_value(prof, f, "a, b ,c")
    assert prof["search"]["keywords"] == ["a", "b", "c"]
    assert S.read_value(prof, f) == "a, b, c"


def test_scan_for_id():
    assert S.scan_for_id("name: S1234567A") == "S1234567A"  # pii-gate: allow 這行在測閘門自己
    assert S.scan_for_id("name: Ada Lovelace") is None


def test_apply_defaults():
    prof = S.apply_defaults({})
    assert prof["search"]["min_fit"] == 4
    assert prof["channels"]["prefer_external_ats"] is True


# ---------- ui.py ----------

@pytest.fixture
def ui(tmp_path, monkeypatch):
    """每個測試一個乾淨的 APPLYKIT_DIR 與一台只給自己用的伺服器。"""
    monkeypatch.setenv("APPLYKIT_DIR", str(tmp_path))
    monkeypatch.setenv("APPLYKIT_PROFILE", str(tmp_path / "profile.yaml"))
    mod = importlib.import_module("ui")
    importlib.reload(mod)
    httpd = mod.make_server(0)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    port = httpd.server_address[1]
    base = f"http://127.0.0.1:{port}"
    try:
        yield mod, base, tmp_path
    finally:
        httpd.shutdown()
        httpd.server_close()


def get(base, path, token, expect=200):
    sep = "&" if "?" in path else "?"
    url = f"{base}{path}{sep}token={token}"
    try:
        with urllib.request.urlopen(url, timeout=30) as r:
            return r.status, json.loads(r.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as e:
        return e.code, None
    except json.JSONDecodeError:
        return 200, None


def post(base, path, token, payload):
    req = urllib.request.Request(
        f"{base}{path}?token={token}",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, None


def test_binds_loopback_only(ui):
    mod, _, _ = ui
    assert mod.HOST == "127.0.0.1"


def test_wrong_token_is_refused(ui):
    mod, base, _ = ui
    for path in ("/api/schema", "/api/tracker", "/"):
        code, _ = get(base, path, "not-the-token")
        assert code == 403, path


def test_right_token_serves_schema(ui):
    mod, base, _ = ui
    code, d = get(base, "/api/schema", mod.TOKEN)
    assert code == 200
    paths = [f["path"] for s in d["sections"] for f in s["fields"]]
    assert "identity.email" in paths
    assert not [p for p in paths if "nric" in p.lower() or "passport" in p.lower()]


def test_index_does_not_leak_placeholder(ui):
    mod, base, _ = ui
    with urllib.request.urlopen(f"{base}/?token={mod.TOKEN}", timeout=30) as r:
        html = r.read().decode("utf-8")
    assert "__TOKEN__" not in html
    assert mod.TOKEN in html


def _full_values():
    return {
        "identity.first_name": "Ada", "identity.last_name": "Lovelace",
        "identity.preferred_name": "", "identity.email": "ada@example.com",
        "identity.phone": "+65 80000000",  # pii-gate: allow 測試用假號碼
        "identity.nationality": "British",
        "identity.linkedin_url": "",
        "location.city": "Singapore", "location.address": "1 Example Road",
        "location.postal_code": "100000", "location.country": "Singapore",
        "work_authorization.status": "Student Pass",
        "work_authorization.needs_sponsorship": "no",
        "experience.summary": "Analyst with coursework in statistics and machine learning.",
        "experience.projects": "", "experience.skills": "Python, SQL",
        "education.current_school": "Example University",
        "education.degree": "MSc Data Science", "education.enrolment": "",
        "education.expected_graduation": "2026-07",
        "education.previous_school": "", "education.previous_degree": "",
        "education.gpa": "",
        "availability.internship_start": "2026-01-05",
        "availability.internship_end": "2026-06-30",
        "availability.full_time_or_part_time": "Full-time",
        "availability.credit_bearing": "no",
        "documents.transcript": "",
        "search.keywords": "data analyst intern",
        "search.locations": "Singapore",
        "search.exclude_companies": "", "search.daily_limit": "20",
    }


def test_save_writes_profile_with_600(ui, tmp_path):
    mod, base, d = ui
    cv = d / "resume.pdf"
    cv.write_bytes(b"%PDF-1.4\n")
    vals = _full_values()
    vals["documents.resume"] = str(cv)
    code, res = post(base, "/api/save", mod.TOKEN, {"values": vals})
    assert code == 200 and res["ok"], res
    prof_path = d / "profile.yaml"
    assert prof_path.exists()
    assert oct(prof_path.stat().st_mode)[-3:] == "600"
    prof = yaml.safe_load(prof_path.read_text(encoding="utf-8"))
    assert prof["identity"]["email"] == "ada@example.com"
    assert prof["work_authorization"]["needs_sponsorship"] is False
    assert prof["work_authorization"]["can_work_without_sponsorship"] is True
    assert prof["search"]["keywords"] == ["data analyst intern"]


def test_save_rejects_id_number_and_writes_nothing(ui, tmp_path):
    """有人把證件號填進任何欄位，整份都不寫。"""
    mod, base, d = ui
    cv = d / "resume.pdf"
    cv.write_bytes(b"%PDF-1.4\n")
    vals = _full_values()
    vals["documents.resume"] = str(cv)
    vals["identity.preferred_name"] = "S1234567A"  # pii-gate: allow 刻意觸發擋下
    code, res = post(base, "/api/save", mod.TOKEN, {"values": vals})
    assert code == 200
    assert res["ok"] is False
    assert "證件號" in res["errors"]["identity.preferred_name"]
    assert not (d / "profile.yaml").exists()


def test_save_rejects_bad_email_and_writes_nothing(ui, tmp_path):
    mod, base, d = ui
    cv = d / "resume.pdf"
    cv.write_bytes(b"%PDF-1.4\n")
    vals = _full_values()
    vals["documents.resume"] = str(cv)
    vals["identity.email"] = "notanemail"
    code, res = post(base, "/api/save", mod.TOKEN, {"values": vals})
    assert res["ok"] is False
    assert res["errors"]["identity.email"] == "信箱格式不對"
    assert not (d / "profile.yaml").exists()


def test_no_submit_route_exists(ui):
    """這個介面不可以成為送出申請的途徑。只有 save 是會寫東西的 POST。"""
    mod, base, _ = ui
    for path in ("/api/apply", "/api/submit", "/api/scan"):
        code, _ = post(base, path, mod.TOKEN, {})
        assert code == 404, f"{path} 不該存在"


def test_dryrun_never_starts_an_executor(ui, monkeypatch):
    """api_dryrun 永遠帶 dry_run=True，所以投遞執行器一次都不會被呼叫。"""
    mod, _, _ = ui
    import scan

    called = []

    async def boom(*a, **kw):
        called.append(a)
        raise AssertionError("dry-run 不該啟動投遞執行器")

    monkeypatch.setattr(scan, "_default_external_executor", boom)
    monkeypatch.setattr(scan, "_default_easy_executor", boom)

    def fake_run_pipeline(**kwargs):
        assert kwargs.get("dry_run") is True, "api_dryrun 沒有帶 dry_run=True"
        raise RuntimeError("stop here")

    monkeypatch.setattr(scan, "run_pipeline", lambda **kw: fake_run_pipeline(**kw))
    res = mod.api_dryrun(3)
    assert res["ok"] is False
    assert not called


def test_tracker_handles_empty_state(ui):
    mod, base, _ = ui
    code, d = get(base, "/api/tracker", mod.TOKEN)
    assert code == 200
    assert d["ok"] is True
    assert d["total"] == 0
    stages = [s["stage"] for s in d["stages"]]
    assert "面試" in stages and "未錄取" in stages


def test_unknown_path_404(ui):
    mod, base, _ = ui
    code, _ = get(base, "/api/nope", mod.TOKEN)
    assert code == 404
