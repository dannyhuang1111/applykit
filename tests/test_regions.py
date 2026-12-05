"""地區規則載入與 answer_facts 離線單元測試。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import answer_facts  # noqa: E402
import regions  # noqa: E402
from applykit_profile import ASK_USER  # noqa: E402


def _write_profile(directory: Path, data: dict) -> Path:
    path = directory / "profile.yaml"
    path.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return path


def _base_profile(**overrides) -> dict:
    data = {
        "identity": {
            "first_name": "Ada",
            "last_name": "Lovelace",
            "preferred_name": "Ada",
            "email": "ada@example.com",
            "phone": "+65 6123 4567",
            "nationality": "Taiwanese",
            "linkedin_url": "https://www.linkedin.com/in/ada-example",
        },
        "location": {
            "city": "Singapore",
            "address": "1 Example Road",
            "postal_code": "119077",
            "country": "Singapore",
        },
        "education": {
            "current_school": "Nanyang Technological University",
            "degree": "Bachelor of Computing",
            "enrolment": "2024-08",
            "expected_graduation": "2028-05",
            "previous_school": "Example High School",
            "previous_degree": "Diploma in Science",
            "gpa": "3.9/4.0",
        },
        "work_authorization": {
            "status": "Student Pass",
            "needs_sponsorship": False,
            "can_work_without_sponsorship": True,
            "notice_period_days": 0,
        },
        "availability": {
            "internship_start": "2027-05-01",
            "internship_end": "2027-10-31",
            "full_time_or_part_time": "Full-time",
            "days_per_week": 5,
            "credit_bearing": True,
        },
        "compensation": {
            "expected_monthly": 1500,
            "currency": "SGD",
        },
        "documents": {
            "resume": "/tmp/resume.pdf",
            "transcript": "/tmp/transcript.pdf",
        },
    }
    for k, v in overrides.items():
        if isinstance(v, dict) and isinstance(data.get(k), dict):
            data[k] = {**data[k], **v}
        else:
            data[k] = v
    return data


def test_region_loader_and_path_traversal(monkeypatch):
    with tempfile.TemporaryDirectory() as tmp:
        missing = Path(tmp) / "missing_profile.yaml"
        monkeypatch.setenv("APPLYKIT_PROFILE", str(missing))

        default_from_missing = regions.load_region()
        assert default_from_missing["is_default"] is True
        assert default_from_missing["effective_region"] == "_default"
        assert default_from_missing["default_phone_code"] is None

        sg = regions.load_region("SG")
        assert sg["is_default"] is False
        assert sg["effective_region"] == "sg"
        assert sg["default_phone_code"] == "+65"
        assert "sc_pr" in sg["region_specific_patterns"]

        for bad in ("../../etc/passwd", "../sg", "sg.yaml", "unknown_country", "mars", ""):
            res = regions.load_region(bad)
            assert res["is_default"] is True
            assert res["effective_region"] == "_default"


def test_sg_student_pass_and_dynamic_profile(monkeypatch):
    with tempfile.TemporaryDirectory() as tmp:
        prof = _write_profile(Path(tmp), _base_profile(region="sg"))
        monkeypatch.setenv("APPLYKIT_PROFILE", str(prof))

        # Sponsorship 與公民/PR/Student Pass 判斷
        assert answer_facts.rule_option("Do you require visa sponsorship?", ["Yes", "No"]) == "No"
        assert answer_facts.rule_text("Do you require visa sponsorship?")[0] == "No"
        assert answer_facts.rule_option("Are you a Singapore Citizen or Permanent Resident?", ["Yes", "No"]) == "No"
        assert answer_facts.rule_text("Are you a Singapore Citizen or PR?")[0] == "No"
        assert answer_facts.rule_option("Do you hold a valid Student Pass?", ["Yes", "No"]) == "Yes"
        assert answer_facts.rule_option("Do you hold an Employment Pass?", ["Yes", "No"]) == "No"
        assert (
            answer_facts.rule_option(
                "Current Work Pass / Residency Status",
                ["Singapore Citizen", "Singapore PR", "Student Pass", "Employment Pass", "Others"],
            )
            == "Student Pass"
        )

        # 電話國碼 +65
        assert (
            answer_facts.rule_option("Phone Country Code", ["United States (+1)", "Singapore (+65)", "Japan (+81)"])
            == "Singapore (+65)"
        )
        assert answer_facts.rule_text("Country calling code")[0] == "+65"

        # 學校匹配優先比對使用者 profile 的學校（NTU，而非寫死 NUS）
        assert (
            answer_facts.rule_option("University", ["NUS", "NTU", "SMU", "Other"])
            == "NTU"
        )
        assert (
            answer_facts.rule_option("University", ["NUS", "SMU", "Other"])
            == "Other"
        )

        # 學歷與預計畢業年份來自 profile，不寫死 Master / 2027
        assert (
            answer_facts.rule_option("Education Level", ["Diploma", "Undergraduate", "Postgraduate"])
            == "Undergraduate"
        )
        assert answer_facts.rule_text("Diploma / Undergraduate / Postgraduate")[0] == "Undergraduate"
        assert answer_facts.rule_option("Are you currently pursuing a Bachelor's degree?", ["Yes", "No"]) == "Yes"
        assert answer_facts.rule_option("Are you currently pursuing a Master's degree?", ["Yes", "No"]) == "No"
        assert answer_facts.rule_option("Expected Graduation Year", ["2026", "2027", "2028"]) == "2028"
        assert answer_facts.rule_text("Expected Graduation Year")[0] == "2028"

        # SGD 薪資區間與數字
        assert (
            answer_facts.rule_option(
                "Expected Monthly Allowance (SGD)",
                ["Below SGD 1,200", "SGD 1,200 - 1,600", "SGD 1,601 and above"],
            )
            == "SGD 1,200 - 1,600"
        )
        assert answer_facts.rule_text("Expected Monthly Allowance (SGD)")[0] == "1500"

        # NRIC / FIN 永遠回 ASK_USER；as per NRIC/FIN 回全名
        assert answer_facts.rule_text("NRIC / FIN Number")[0] == ASK_USER
        assert answer_facts.rule_text("Unique Identification Number")[0] == ASK_USER
        assert answer_facts.rule_option("ID Type", ["NRIC", "FIN", "Passport"]) == ASK_USER
        assert answer_facts.rule_text("Full Name (as per NRIC/FIN)")[0] == "Ada Lovelace"

        # 可實習期間依 profile 動態計算（2027-05-01 ~ 2027-10-31），非寫死 2027-01-11
        assert answer_facts.availability_answer("Are you available from May to Oct 2027?") == "Yes"
        assert answer_facts.availability_answer("Are you available from Jan to Jun 2027?") == "No"

        # 呼叫端顯式傳入 region="_default" 覆蓋 profile 的 sg 時，地區專屬題仍回 ASK_USER
        assert (
            answer_facts.rule_option(
                "Are you a Singapore Citizen or Permanent Resident?",
                ["Yes", "No"],
                region="_default",
            )
            == ASK_USER
        )
        assert answer_facts.rule_text("Are you a Singapore Citizen or PR?", region="_default")[0] == ASK_USER


def test_sg_employment_pass_and_citizen_variants(monkeypatch):
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        # Case A: Employment Pass + needs sponsorship
        ep_prof = _write_profile(
            tmp_dir,
            _base_profile(
                region="sg",
                identity={"phone": ""},
                education={"current_school": "Singapore Institute of Technology", "degree": "Master of Science"},
                work_authorization={
                    "status": "Employment Pass",
                    "needs_sponsorship": True,
                    "can_work_without_sponsorship": False,
                },
            ),
        )
        monkeypatch.setenv("APPLYKIT_PROFILE", str(ep_prof))

        assert answer_facts.rule_option("Do you require visa sponsorship?", ["Yes", "No"]) == "Yes"
        assert answer_facts.rule_option("Do you hold a Student Pass?", ["Yes", "No"]) == "No"
        assert answer_facts.rule_option("Do you hold an Employment Pass?", ["Yes", "No"]) == "Yes"
        assert (
            answer_facts.rule_option(
                "Work Pass Type",
                ["Singapore Citizen", "Student Pass", "Employment Pass", "S Pass"],
            )
            == "Employment Pass"
        )
        # 未填電話時在 sg 仍可用地區預設 +65
        assert answer_facts.rule_text("Phone country code")[0] == "+65"
        # SIT 不可誤配進 University，應命中 SIT
        assert answer_facts.rule_option("School", ["University", "SIT", "NUS", "Other"]) == "SIT"

        # Case B: Singapore Citizen
        sc_prof = _write_profile(
            tmp_dir,
            _base_profile(
                region="sg",
                work_authorization={
                    "status": "Singapore Citizen",
                    "needs_sponsorship": False,
                    "can_work_without_sponsorship": True,
                },
            ),
        )
        monkeypatch.setenv("APPLYKIT_PROFILE", str(sc_prof))

        assert answer_facts.rule_option("Are you a Singapore Citizen or Permanent Resident?", ["Yes", "No"]) == "Yes"
        assert answer_facts.rule_option("Are you a Singapore Citizen?", ["Yes", "No"]) == "Yes"
        assert answer_facts.rule_option("Are you a Permanent Resident?", ["Yes", "No"]) == "No"
        assert (
            answer_facts.rule_option(
                "Citizenship Status",
                ["Singapore Citizen", "Permanent Resident", "Student Pass", "Others"],
            )
            == "Singapore Citizen"
        )

        # Case C: Permanent Resident & LTVP
        pr_prof = _write_profile(
            tmp_dir,
            _base_profile(
                region="sg",
                work_authorization={
                    "status": "Permanent Resident",
                    "needs_sponsorship": False,
                    "can_work_without_sponsorship": True,
                },
            ),
        )
        monkeypatch.setenv("APPLYKIT_PROFILE", str(pr_prof))
        assert answer_facts.rule_option("Are you a Singapore Citizen or Permanent Resident?", ["Yes", "No"]) == "Yes"
        assert answer_facts.rule_option("Are you a Singapore Citizen?", ["Yes", "No"]) == "No"
        assert answer_facts.rule_option("Are you a Permanent Resident?", ["Yes", "No"]) == "Yes"

        ltvp_prof = _write_profile(
            tmp_dir,
            _base_profile(
                region="sg",
                work_authorization={
                    "status": "LTVP",
                    "needs_sponsorship": False,
                    "can_work_without_sponsorship": True,
                },
            ),
        )
        monkeypatch.setenv("APPLYKIT_PROFILE", str(ltvp_prof))
        assert answer_facts.rule_option("Are you a Singapore Citizen or PR?", ["Yes", "No"]) == "No"
        assert (
            answer_facts.rule_option(
                "Work Pass Type",
                ["Singapore Citizen", "Student Pass", "Long-Term Visit Pass", "Employment Pass"],
            )
            == "Long-Term Visit Pass"
        )


@pytest.mark.parametrize("region_setting", [None, "unknown_country", "mars"])
def test_default_and_unknown_region_behavior(monkeypatch, region_setting):
    with tempfile.TemporaryDirectory() as tmp:
        extra = {"region": region_setting} if region_setting is not None else {}
        prof = _write_profile(
            Path(tmp),
            _base_profile(
                identity={
                    "first_name": "Taro",
                    "last_name": "Yamada",
                    "preferred_name": "Taro",
                    "email": "you@example.com",
                    "phone": "+81 3 5550 0100",
                    "nationality": "Japanese",
                },
                location={
                    "city": "Tokyo",
                    "address": "2-1 Example Street",
                    "postal_code": "100-0001",
                    "country": "Japan",
                },
                education={
                    "current_school": "University of Tokyo",
                    "degree": "Master of Engineering",
                    "expected_graduation": "2027-03",
                    "previous_school": "Kyoto University",
                    "previous_degree": "Bachelor of Engineering",
                },
                availability={"full_time_or_part_time": "Part-time"},
                compensation={"expected_monthly": 250000, "currency": "JPY"},
                **extra,
            ),
        )
        monkeypatch.setenv("APPLYKIT_PROFILE", str(prof))

        # 通用題正常作答
        assert (
            answer_facts.rule_option(
                "I acknowledge and consent to the Privacy Policy",
                ["I consent", "No"],
            )
            == "I consent"
        )
        assert answer_facts.rule_option("Do you have any relatives or friends working here?", ["Yes", "No"]) == "No"
        assert answer_facts.rule_option("Employment Type", ["Full-time", "Part-time"]) == "Part-time"
        assert (
            answer_facts.rule_option("Country Code", ["Singapore (+65)", "United States (+1)", "Japan (+81)"])
            == "Japan (+81)"
        )
        assert answer_facts.rule_text("Phone Country Code")[0] == "+81"
        assert (
            answer_facts.rule_option("School", ["National University of Singapore", "University of Tokyo", "Other"])
            == "University of Tokyo"
        )
        assert answer_facts.rule_text("First name")[0] == "Taro"
        assert answer_facts.rule_text("Last name")[0] == "Yamada"
        assert answer_facts.rule_text("Street Address")[0] == "2-1 Example Street"

        # 地區專屬題目在 _default / 未知地區必須全部回 ASK_USER，不可猜答案
        region_opts = [
            ("Are you a Singapore Citizen or Permanent Resident?", ["Yes", "No"]),
            ("Do you hold a valid Student Pass?", ["Yes", "No"]),
            ("Work Pass Type", ["Singapore Citizen", "PR", "Employment Pass", "S Pass", "LTVP"]),
            ("Are you eligible for MOM Training Employment Pass?", ["Yes", "No"]),
            ("Do you require CPF contribution?", ["Yes", "No"]),
            ("Have you completed National Service (NS)?", ["Completed", "Exempted", "Not Applicable"]),
            ("Highest Qualification", ["GCE O-Level", "GCE A-Level", "ITE", "Polytechnic Diploma"]),
            ("Expected Monthly Salary (SGD)", ["Below SGD 1,200", "SGD 1,200 - 1,800", "Above SGD 1,800"]),
            ("NRIC / FIN", ["NRIC", "FIN", "Passport"]),
        ]
        for q, opts in region_opts:
            assert answer_facts.rule_option(q, opts) == ASK_USER, f"Expected ASK_USER for option question: {q}"

        region_texts = [
            "Are you a Singapore Citizen or PR?",
            "Student Pass Number / Status",
            "MOM Employment Pass / S Pass / LTVP status",
            "CPF Account Number",
            "National Service (NS) Status",
            "Polytechnic / GCE A-Level Grade",
            "Expected Monthly Salary (SGD)",
            "NRIC / FIN Number",
        ]
        for q in region_texts:
            val, _ = answer_facts.rule_text(q)
            assert val == ASK_USER, f"Expected ASK_USER for text question: {q}"


def test_default_us_phone_and_empty_phone_asks_user(monkeypatch):
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        us_prof = _write_profile(
            tmp_dir,
            _base_profile(
                identity={"phone": "+1 555 0100"},
                location={"country": "United States", "city": "Boston", "address": "10 Main St", "postal_code": "02139"},
            ),
        )
        monkeypatch.setenv("APPLYKIT_PROFILE", str(us_prof))
        assert answer_facts.rule_text("Phone country code")[0] == "+1"
        assert (
            answer_facts.rule_option("Country code", ["Canada (+1)", "United States (+1)", "Singapore (+65)"])
            == "United States (+1)"
        )

        no_phone_prof = _write_profile(tmp_dir, _base_profile(identity={"phone": ""}))
        monkeypatch.setenv("APPLYKIT_PROFILE", str(no_phone_prof))
        assert answer_facts.rule_text("Phone country code")[0] == ASK_USER
        assert answer_facts.rule_option("Country code", ["Singapore (+65)", "United States (+1)"]) == ASK_USER


def test_no_profile_import_and_safe_prompts(monkeypatch):
    with tempfile.TemporaryDirectory() as tmp:
        missing = Path(tmp) / "does_not_exist.yaml"
        env = dict(os.environ, APPLYKIT_PROFILE=str(missing), APPLYKIT_DIR=tmp)
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "import answer_facts; "
                "assert answer_facts.availability_window() is None; "
                "assert answer_facts.available_months() is None; "
                "fb = answer_facts.facts_block(); "
                "sp = answer_facts.short_prompt('Why us?'); "
                "op = answer_facts.open_prompt('Why us?', {'company': 'Acme', 'title': 'Intern'}); "
                "assert '+65' not in fb and 'Not a Singapore citizen or PR' not in fb; "
                "assert '2027-01-11' not in fb; "
                "assert 'Yotron' not in op and 'Campus Crews' not in op",
            ],
            cwd=str(ROOT),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr

        # 也驗證在目前 pytest 行程中切換至不存在的 profile 與 APPLYKIT_DIR/state.json
        monkeypatch.setenv("APPLYKIT_PROFILE", str(missing))
        monkeypatch.setenv("APPLYKIT_DIR", tmp)
        state_file = Path(tmp) / "state.json"
        state_file.write_text(
            json.dumps({"jobs": {"job-123": {"duration": "Jan to Jun 2028", "start": "2028-01"}}}),
            encoding="utf-8",
        )
        answer_facts.set_job_context({"jobId": "job-123", "company": "Acme", "title": "Intern"})
        assert answer_facts._job.get("duration") == "Jan to Jun 2028"

        assert answer_facts.availability_window() is None
        assert answer_facts.available_months() is None
        assert answer_facts.availability_answer("Can you start immediately?") is None
        assert answer_facts.rule_option("Are you available immediately?", ["Yes", "No"]) is None
        assert answer_facts.facts_block()
        assert answer_facts.short_prompt("Expected salary")
        assert answer_facts.open_prompt("Why this role?", {"company": "Acme", "title": "Intern"})
