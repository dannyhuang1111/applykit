"""多地區規則包（tw / us / uk / eu）與 list_regions() / profile_schema 離線測試。"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import answer_facts  # noqa: E402
import applykit_profile  # noqa: E402
import profile_schema  # noqa: E402
import regions  # noqa: E402
from answerers.rules_only import RulesOnlyAnswerer  # noqa: E402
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
            "phone": "+1 555 0100",
            "nationality": "Example",
            "linkedin_url": "https://www.linkedin.com/in/ada-example",
        },
        "location": {
            "city": "Example City",
            "address": "1 Example Road",
            "postal_code": "10000",
            "country": "Example Country",
        },
        "education": {
            "current_school": "Example University",
            "degree": "Bachelor of Science",
            "enrolment": "2024-09",
            "expected_graduation": "2028-06",
            "previous_school": "Example High School",
            "previous_degree": "Diploma",
            "gpa": "3.8/4.0",
        },
        "work_authorization": {
            "status": "Citizen",
            "needs_sponsorship": False,
            "can_work_without_sponsorship": True,
            "notice_period_days": 0,
        },
        "availability": {
            "internship_start": "2027-06-01",
            "internship_end": "2027-09-30",
            "full_time_or_part_time": "Full-time",
            "days_per_week": 5,
            "credit_bearing": False,
        },
        "compensation": {
            "expected_monthly": 3000,
            "currency": "USD",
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


@pytest.fixture(autouse=True)
def _reset_profile_cache():
    applykit_profile._cache = None
    yield
    applykit_profile._cache = None


# ---------------------------------------------------------------------------
# 1. list_regions() 與 YAML 載入 / _deep_merge 測試
# ---------------------------------------------------------------------------


def test_list_regions_includes_all_packs_and_reads_yaml_metadata():
    listed = regions.list_regions()
    codes = [r["code"] for r in listed]
    assert codes == sorted(codes)
    assert "_default" not in codes
    for expected in ("eu", "sg", "tw", "uk", "us"):
        assert expected in codes

    for entry in listed:
        assert entry["is_default"] is False
        assert entry["name"]
        raw = yaml.safe_load((regions.REGIONS_DIR / f"{entry['code']}.yaml").read_text(encoding="utf-8"))
        assert entry["code"] == raw["code"]
        assert entry["name"] == raw["name"]

    listed_with_default = regions.list_regions(include_default=True)
    codes_all = [r["code"] for r in listed_with_default]
    assert "_default" in codes_all
    default_entry = next(r for r in listed_with_default if r["code"] == "_default")
    assert default_entry["is_default"] is True


@pytest.mark.parametrize(
    "code,phone_code,currency,date_fmt",
    [
        ("tw", "+886", "TWD", "YYYY-MM-DD"),
        ("us", "+1", "USD", "MM/DD/YYYY"),
        ("uk", "+44", "GBP", "DD/MM/YYYY"),
        ("eu", None, "EUR", "DD/MM/YYYY"),
    ],
)
def test_load_new_regions_preserves_default_keys_and_overrides(code, phone_code, currency, date_fmt):
    default_cfg = regions.load_region("_default")
    reg = regions.load_region(code.upper())

    assert reg["is_default"] is False
    assert reg["requested_region"] == code
    assert reg["effective_region"] == code
    assert reg["default_phone_code"] == phone_code
    assert reg["salary"]["currency"] == currency

    # _deep_merge 保留 _default.yaml 的基礎鍵值
    assert set(default_cfg["salary"]["keywords"]).issubset(set(reg["salary"]["keywords"]))
    for lvl in ("diploma", "undergraduate", "postgraduate", "phd"):
        assert set(default_cfg["education"]["level_aliases"][lvl]).issubset(
            set(reg["education"]["level_aliases"][lvl])
        )
    assert set(default_cfg["region_specific_patterns"].keys()).issubset(
        set(reg["region_specific_patterns"].keys())
    )

    # date_format 與 address_format 存在且格式合理
    assert reg["date_format"] == date_fmt
    addr_fmt = reg["address_format"]
    assert isinstance(addr_fmt, dict)
    assert isinstance(addr_fmt.get("fields"), list) and len(addr_fmt["fields"]) >= 3


# ---------------------------------------------------------------------------
# 2. 各國地區規則與 answer_facts 測試
# ---------------------------------------------------------------------------


def test_tw_profile_answer_facts(monkeypatch, tmp_path):
    # 台灣國民 + 未填電話（退回 +886）+ 台大碩士 + TWD 月薪
    citizen_prof = _write_profile(
        tmp_path,
        _base_profile(
            region="tw",
            identity={"phone": "", "nationality": "Taiwanese"},
            location={"city": "Taipei", "address": "No. 1 Example Rd", "postal_code": "10617", "country": "Taiwan"},
            education={"current_school": "National Taiwan University", "degree": "碩士 (Master of Science)"},
            work_authorization={
                "status": "台灣國民",
                "needs_sponsorship": False,
                "can_work_without_sponsorship": True,
            },
            compensation={"expected_monthly": 50000, "currency": "TWD"},
        ),
    )
    monkeypatch.setenv("APPLYKIT_PROFILE", str(citizen_prof))

    assert answer_facts.rule_text("Phone country code")[0] == "+886"
    assert (
        answer_facts.rule_option("Country Code", ["United States (+1)", "Taiwan (+886)", "Singapore (+65)"])
        == "Taiwan (+886)"
    )
    assert answer_facts.rule_option("Do you require visa sponsorship?", ["Yes", "No"]) == "No"
    assert answer_facts.rule_option("Are you a Taiwan Citizen or Permanent Resident?", ["Yes", "No"]) == "Yes"
    assert answer_facts.rule_option("Are you a Taiwan Citizen?", ["Yes", "No"]) == "Yes"
    assert answer_facts.rule_option("Are you a Permanent Resident?", ["Yes", "No"]) == "No"
    assert answer_facts.rule_option("University", ["NTHU", "NYCU", "NTU", "Other"]) == "NTU"
    assert answer_facts.rule_option("學校", ["清華大學", "陽明交通大學", "臺灣大學", "Other"]) == "臺灣大學"
    assert answer_facts.rule_option("Education Level", ["Diploma", "Undergraduate", "Postgraduate"]) == "Postgraduate"
    assert (
        answer_facts.rule_option(
            "Expected Monthly Salary (TWD)",
            ["Below NT$ 30,000", "NT$ 30,000 - NT$ 45,000", "NT$ 45,000 - NT$ 65,000"],
        )
        == "NT$ 45,000 - NT$ 65,000"
    )
    assert answer_facts.rule_text("Expected Monthly Salary (TWD)")[0] == "50000"

    # 永久居留證 (APRC) 不可誤判為一般 ARC
    aprc_prof = _write_profile(
        tmp_path,
        _base_profile(
            region="tw",
            identity={"phone": "+886 2 5550 0100"},
            work_authorization={
                "status": "永久居留證",
                "needs_sponsorship": False,
                "can_work_without_sponsorship": True,
            },
        ),
    )
    monkeypatch.setenv("APPLYKIT_PROFILE", str(aprc_prof))
    assert answer_facts.rule_option("Are you a Taiwan Citizen or Permanent Resident?", ["Yes", "No"]) == "Yes"
    assert answer_facts.rule_option("Are you a Taiwan Citizen?", ["Yes", "No"]) == "No"
    assert answer_facts.rule_option("Are you a Permanent Resident?", ["Yes", "No"]) == "Yes"
    assert (
        answer_facts.rule_option(
            "Immigration Status",
            ["Taiwan Citizen", "APRC (永久居留證)", "Employment Gold Card", "ARC / Work Permit"],
        )
        == "APRC (永久居留證)"
    )

    # 就業金卡與外僑居留證 / 工作許可
    gold_prof = _write_profile(
        tmp_path,
        _base_profile(
            region="tw",
            work_authorization={
                "status": "就業金卡",
                "needs_sponsorship": False,
                "can_work_without_sponsorship": True,
            },
        ),
    )
    monkeypatch.setenv("APPLYKIT_PROFILE", str(gold_prof))
    assert answer_facts.rule_option("Are you a Taiwan Citizen or Permanent Resident?", ["Yes", "No"]) == "No"
    assert (
        answer_facts.rule_option(
            "Immigration Status",
            ["台灣國民", "永久居留證", "就業金卡 (Employment Gold Card)", "外僑居留證 (ARC)"],
        )
        == "就業金卡 (Employment Gold Card)"
    )

    arc_prof = _write_profile(
        tmp_path,
        _base_profile(
            region="tw",
            work_authorization={
                "status": "外僑居留證",
                "needs_sponsorship": True,
                "can_work_without_sponsorship": False,
            },
        ),
    )
    monkeypatch.setenv("APPLYKIT_PROFILE", str(arc_prof))
    assert answer_facts.rule_option("Do you require visa sponsorship?", ["Yes", "No"]) == "Yes"
    assert (
        answer_facts.rule_option(
            "Immigration Status",
            ["台灣國民", "永久居留證", "就業金卡", "外僑居留證 (ARC)"],
        )
        == "外僑居留證 (ARC)"
    )


def test_us_profile_answer_facts(monkeypatch, tmp_path):
    # F-1 OPT + 未填電話（退回 +1 且必須選 United States 而非 Canada）
    opt_prof = _write_profile(
        tmp_path,
        _base_profile(
            region="us",
            identity={"phone": "", "nationality": "Taiwanese"},
            location={"city": "Berkeley", "address": "100 Main St", "postal_code": "94720", "country": "United States"},
            education={"current_school": "University of California, Berkeley", "degree": "BS Computer Science"},
            work_authorization={
                "status": "F-1 OPT",
                "needs_sponsorship": True,
                "can_work_without_sponsorship": False,
            },
            compensation={"expected_monthly": 6000, "currency": "USD"},
        ),
    )
    monkeypatch.setenv("APPLYKIT_PROFILE", str(opt_prof))

    assert answer_facts.rule_text("Phone country code")[0] == "+1"
    assert (
        answer_facts.rule_option("Phone Country Code", ["Canada (+1)", "United States (+1)", "United Kingdom (+44)"])
        == "United States (+1)"
    )
    assert answer_facts.rule_option("Do you require visa sponsorship?", ["Yes", "No"]) == "Yes"
    assert answer_facts.rule_option("Are you legally authorized to work without sponsorship?", ["Yes", "No"]) == "No"
    assert answer_facts.rule_option("Are you a US Citizen or Permanent Resident?", ["Yes", "No"]) == "No"
    assert (
        answer_facts.rule_option(
            "Immigration Status",
            ["US Citizen", "Permanent Resident / Green Card", "F-1 OPT / CPT", "H-1B", "Other"],
        )
        == "F-1 OPT / CPT"
    )
    assert answer_facts.rule_option("University", ["Stanford", "UC Berkeley", "MIT", "Other"]) == "UC Berkeley"
    assert answer_facts.rule_option("Education Level", ["Associate", "Bachelor's", "Master's", "PhD"]) == "Bachelor's"
    assert (
        answer_facts.rule_option(
            "Expected Monthly Compensation (USD)",
            ["Below $4,000", "$4,000 - $7,000", "$7,000+"],
        )
        == "$4,000 - $7,000"
    )
    assert answer_facts.rule_text("Expected Monthly Compensation (USD)")[0] == "6000"

    # US Citizen / Green Card / H-1B
    for status, exp_c, exp_pr, exp_cpr, needs_sp in [
        ("US Citizen", "Yes", "No", "Yes", False),
        ("Green Card", "No", "Yes", "Yes", False),
        ("H-1B", "No", "No", "No", True),
    ]:
        p = _write_profile(
            tmp_path,
            _base_profile(
                region="us",
                work_authorization={
                    "status": status,
                    "needs_sponsorship": needs_sp,
                    "can_work_without_sponsorship": not needs_sp,
                },
            ),
        )
        monkeypatch.setenv("APPLYKIT_PROFILE", str(p))
        assert answer_facts.rule_option("Are you a US Citizen?", ["Yes", "No"]) == exp_c
        assert answer_facts.rule_option("Are you a Permanent Resident?", ["Yes", "No"]) == exp_pr
        assert answer_facts.rule_option("Are you a US Citizen or Permanent Resident?", ["Yes", "No"]) == exp_cpr
        assert answer_facts.rule_option("Do you require visa sponsorship?", ["Yes", "No"]) == (
            "Yes" if needs_sp else "No"
        )


def test_uk_profile_answer_facts(monkeypatch, tmp_path):
    # Graduate Visa + Imperial College + MEng + GBP
    grad_prof = _write_profile(
        tmp_path,
        _base_profile(
            region="uk",
            identity={"phone": "", "nationality": "Taiwanese"},
            location={"city": "London", "address": "10 Exhibition Rd", "postal_code": "SW7 2AZ", "country": "United Kingdom"},
            education={"current_school": "Imperial College London", "degree": "MEng Computing"},
            work_authorization={
                "status": "Graduate Visa",
                "needs_sponsorship": True,
                "can_work_without_sponsorship": False,
            },
            compensation={"expected_monthly": 3200, "currency": "GBP"},
        ),
    )
    monkeypatch.setenv("APPLYKIT_PROFILE", str(grad_prof))

    assert answer_facts.rule_text("Phone country code")[0] == "+44"
    assert (
        answer_facts.rule_option(
            "Phone Country Code", ["United States (+1)", "United Kingdom (+44)", "France (+33)"]
        )
        == "United Kingdom (+44)"
    )
    assert answer_facts.rule_option("Do you require visa sponsorship?", ["Yes", "No"]) == "Yes"
    assert answer_facts.rule_option("Are you a British Citizen or Permanent Resident?", ["Yes", "No"]) == "No"
    assert (
        answer_facts.rule_option(
            "Immigration Status",
            ["British Citizen", "Indefinite Leave to Remain (ILR)", "Pre-settled Status", "Graduate Visa", "Skilled Worker Visa"],
        )
        == "Graduate Visa"
    )
    assert (
        answer_facts.rule_option("University", ["Oxford", "Cambridge", "Imperial College London", "Other"])
        == "Imperial College London"
    )
    assert answer_facts.rule_option("Education Level", ["Diploma", "Undergraduate", "Postgraduate"]) == "Postgraduate"
    assert (
        answer_facts.rule_option(
            "Expected Monthly Salary (GBP)",
            ["Below £2,500", "£2,500 - £3,500", "£3,500+"],
        )
        == "£2,500 - £3,500"
    )
    assert answer_facts.rule_text("Expected Monthly Salary (GBP)")[0] == "3200 GBP"

    # Pre-settled Status 不可誤判為 Settled Status (PR)；ILR / Settled Status 才是 PR
    pre_prof = _write_profile(
        tmp_path,
        _base_profile(
            region="uk",
            identity={"phone": "+44 20 7946 0100"},
            work_authorization={
                "status": "Pre-settled Status",
                "needs_sponsorship": False,
                "can_work_without_sponsorship": True,
            },
        ),
    )
    monkeypatch.setenv("APPLYKIT_PROFILE", str(pre_prof))
    assert answer_facts.rule_option("Are you a Permanent Resident?", ["Yes", "No"]) == "No"
    assert (
        answer_facts.rule_option(
            "Immigration Status",
            ["British Citizen", "Settled Status", "Pre-settled Status", "Student Visa"],
        )
        == "Pre-settled Status"
    )

    ilr_prof = _write_profile(
        tmp_path,
        _base_profile(
            region="uk",
            work_authorization={
                "status": "ILR",
                "needs_sponsorship": False,
                "can_work_without_sponsorship": True,
            },
        ),
    )
    monkeypatch.setenv("APPLYKIT_PROFILE", str(ilr_prof))
    assert answer_facts.rule_option("Are you a British Citizen?", ["Yes", "No"]) == "No"
    assert answer_facts.rule_option("Are you a Permanent Resident?", ["Yes", "No"]) == "Yes"
    assert answer_facts.rule_option("Are you a British Citizen or Permanent Resident?", ["Yes", "No"]) == "Yes"

    cit_prof = _write_profile(
        tmp_path,
        _base_profile(
            region="uk",
            work_authorization={
                "status": "British Citizen",
                "needs_sponsorship": False,
                "can_work_without_sponsorship": True,
            },
        ),
    )
    monkeypatch.setenv("APPLYKIT_PROFILE", str(cit_prof))
    assert answer_facts.rule_option("Are you a British Citizen?", ["Yes", "No"]) == "Yes"
    assert answer_facts.rule_option("Are you a Permanent Resident?", ["Yes", "No"]) == "No"


def test_eu_profile_answer_facts_and_no_phone_guessing(monkeypatch, tmp_path):
    # EU Blue Card + profile 電話國碼 +49 + TUM + Bologna Diplom + EUR
    eu_prof = _write_profile(
        tmp_path,
        _base_profile(
            region="eu",
            identity={"phone": "+49 30 5550 0100", "nationality": "Taiwanese"},
            location={"city": "Munich", "address": "Beispielstr. 10", "postal_code": "80333", "country": "Germany"},
            education={"current_school": "Technical University of Munich", "degree": "Diplom Informatik"},
            work_authorization={
                "status": "EU Blue Card",
                "needs_sponsorship": False,
                "can_work_without_sponsorship": True,
            },
            compensation={"expected_monthly": 3800, "currency": "EUR"},
        ),
    )
    monkeypatch.setenv("APPLYKIT_PROFILE", str(eu_prof))

    assert answer_facts.rule_text("Phone country code")[0] == "+49"
    assert (
        answer_facts.rule_option("Country Code", ["France (+33)", "Germany (+49)", "Netherlands (+31)"])
        == "Germany (+49)"
    )
    assert answer_facts.rule_option("Do you require visa sponsorship?", ["Yes", "No"]) == "No"
    assert answer_facts.rule_option("Are you an EU/EEA Citizen or Permanent Resident?", ["Yes", "No"]) == "No"
    assert (
        answer_facts.rule_option(
            "Immigration Status",
            ["EU/EEA Citizen", "EU Blue Card", "Permanent Resident", "National Work Permit"],
        )
        == "EU Blue Card"
    )
    assert answer_facts.rule_option("University", ["ETH Zurich", "TUM", "EPFL", "Other"]) == "TUM"
    assert answer_facts.rule_option("Education Level", ["Diploma", "Undergraduate", "Postgraduate"]) == "Postgraduate"
    assert (
        answer_facts.rule_option(
            "Expected Monthly Salary (EUR)",
            ["Below €2,500", "€2,500 - €4,000", "€4,000+"],
        )
        == "€2,500 - €4,000"
    )
    assert answer_facts.rule_text("Expected Monthly Salary (EUR)")[0] == "3800 EUR"

    # EU 未填電話時絕不可亂猜 +33 / +49，必須回 ASK_USER
    eu_no_phone = _write_profile(
        tmp_path,
        _base_profile(
            region="eu",
            identity={"phone": ""},
            work_authorization={
                "status": "EU/EEA Citizen",
                "needs_sponsorship": False,
                "can_work_without_sponsorship": True,
            },
        ),
    )
    monkeypatch.setenv("APPLYKIT_PROFILE", str(eu_no_phone))
    assert answer_facts.rule_text("Phone country code")[0] == ASK_USER
    assert answer_facts.rule_option("Country Code", ["France (+33)", "Germany (+49)"]) == ASK_USER
    assert answer_facts.rule_option("Are you an EU/EEA Citizen?", ["Yes", "No"]) == "Yes"


# ---------------------------------------------------------------------------
# 3. 不確定題目回 ASK_USER / 不亂猜不變量（跨地區）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("code", ["tw", "us", "uk", "eu"])
def test_uncertain_questions_return_ask_user_or_abstain(monkeypatch, tmp_path, code):
    currency_map = {"tw": "TWD", "us": "USD", "uk": "GBP", "eu": "EUR"}
    other_currency = "JPY"
    prof = _write_profile(
        tmp_path,
        _base_profile(
            region=code,
            identity={"phone": ""},
            work_authorization={
                # 刻意寫模糊 / 否定狀態，測試系統不猜測 Yes/No
                "status": "Non-Citizen Pending",
                "needs_sponsorship": True,
                "can_work_without_sponsorship": False,
            },
            compensation={"expected_monthly": 3000, "currency": currency_map[code]},
        ),
    )
    monkeypatch.setenv("APPLYKIT_PROFILE", str(prof))

    # 1. 證件號碼在任何地區永遠回 ASK_USER
    for id_q in (
        "身分證字號",
        "居留證號碼",
        "證件號碼",
        "National ID Number",
        "Government ID",
        "Unique Identification Number",
        "Identification Number",
        "Identity Number",
    ):
        assert answer_facts.rule_text(id_q)[0] == ASK_USER
        assert RulesOnlyAnswerer().answer(id_q).needs_user is True

    assert answer_facts.rule_option("ID Type", ["NRIC", "FIN", "Passport"]) == ASK_USER

    # 2. 模糊或否定工作身分不可亂猜，必須回 ASK_USER
    assert answer_facts.rule_option("Are you a Citizen or Permanent Resident?", ["Yes", "No"]) == ASK_USER
    assert (
        answer_facts.rule_option("Immigration Status", ["Citizen", "Permanent Resident", "Work Permit", "Other"])
        == ASK_USER
    )
    assert answer_facts.rule_text("Immigration Status")[0] == ASK_USER

    # 3. 跨幣別薪資詢問必須回 ASK_USER
    assert answer_facts.rule_text(f"Expected Monthly Salary ({other_currency})")[0] == ASK_USER
    assert (
        answer_facts.rule_option(
            f"Expected Monthly Salary ({other_currency})",
            [f"Below {other_currency} 200,000", f"{other_currency} 200,000+"],
        )
        == ASK_USER
    )

    # 4. 新加坡專屬強制 ASK_USER 題目（CPF / NS）在其他地區也回 ASK_USER
    assert answer_facts.rule_text("CPF Account Number")[0] == ASK_USER
    assert answer_facts.rule_option("Have you completed National Service (NS)?", ["Yes", "No"]) == ASK_USER

    # 5. 各地區敏感 / 不確定欄位絕不猜 Yes/No（退回 ASK_USER 或 None 交人工確認）
    sensitive_opts = [
        ("兵役狀況", ["役畢", "免役", "未役"]),
        ("是否已完成兵役？", ["Yes", "No"]),
        ("EEO Voluntary Self-Identification: Race / Ethnicity", ["Asian", "Decline to self-identify"]),
        ("Protected Veteran Status", ["Yes", "No", "Prefer not to say"]),
        ("Disability Status", ["Yes", "No", "Prefer not to say"]),
        ("Are you a US Person under ITAR / Export Control?", ["Yes", "No"]),
        ("Have you completed an Enhanced DBS check?", ["Yes", "No"]),
    ]
    for q, opts in sensitive_opts:
        ans = answer_facts.rule_option(q, opts)
        assert ans in (ASK_USER, None), f"{code}: unexpected guess {ans!r} for {q!r}"
        assert answer_facts.rule_option(q, opts, region="_default") == ASK_USER

    sensitive_texts = [
        "Social Security Number (SSN)",
        "Right to Work Share Code",
        "National Insurance (NI) Number",
        "Tax Identification Number (TIN)",
        "IBAN",
        "期待年薪（含幾個月年終）",
        "勞健保轉出證明",
    ]
    for q in sensitive_texts:
        res_rule = answer_facts.rule_text(q)
        assert res_rule is None or res_rule[0] == ASK_USER
        assert RulesOnlyAnswerer().answer(q).needs_user is True
        assert answer_facts.rule_text(q, region="_default")[0] == ASK_USER


# ---------------------------------------------------------------------------
# 4. authorized_to_work 統一旗標、學生簽證防高估與跨地區不誤判回歸測試
# ---------------------------------------------------------------------------


def test_authorized_to_work_flag_unified_across_all_yamls():
    legacy_keys = ("authorized_in_sg", "authorized_in_tw", "authorized_in_us", "authorized_in_uk", "authorized_in_eu")
    for code in ("sg", "tw", "us", "uk", "eu"):
        reg = regions.load_region(code)
        pass_types = (reg.get("work_authorization") or {}).get("pass_types") or []
        assert pass_types, f"{code} must define pass_types"
        for pt in pass_types:
            for old_key in legacy_keys:
                assert old_key not in pt, f"{code}/{pt.get('id')} still has legacy key {old_key}"
            assert "authorized_to_work" in pt, f"{code}/{pt.get('id')} missing authorized_to_work"
            assert pt["authorized_to_work"] in (True, False, None)


@pytest.mark.parametrize(
    "code,status",
    [
        ("sg", "Singapore Citizen"),
        ("sg", "Student Pass"),
        ("us", "US Citizen"),
        ("us", "Green Card"),
        ("us", "F-1 OPT"),
        ("uk", "British Citizen"),
        ("uk", "ILR"),
        ("tw", "中華民國國民"),
        ("tw", "永久居留證"),
        ("tw", "就業金卡"),
        ("eu", "EU/EEA Citizen"),
        ("eu", "EU Blue Card"),
    ],
)
def test_legally_authorized_to_work_yes_across_all_five_regions(monkeypatch, tmp_path, code, status):
    prof = _write_profile(
        tmp_path,
        _base_profile(
            region=code,
            work_authorization={
                "status": status,
                "needs_sponsorship": False,
                "can_work_without_sponsorship": True,
            },
        ),
    )
    monkeypatch.setenv("APPLYKIT_PROFILE", str(prof))

    q = "Are you legally authorized to work in this country?"
    assert answer_facts.rule_option(q, ["Yes", "No"]) == "Yes"
    assert answer_facts.rule_text(q)[0] == "Yes"


def test_student_visas_do_not_overestimate_work_authorization(monkeypatch, tmp_path):
    # 1. US 裸 F-1（無 OPT/CPT）與 F-1 OPT 必須分開：裸 F-1 不可誤答 Yes
    for bare_f1 in ("F-1", "F-1 Student", "F-1 Visa"):
        prof = _write_profile(
            tmp_path,
            _base_profile(
                region="us",
                work_authorization={
                    "status": bare_f1,
                    "needs_sponsorship": True,
                    "can_work_without_sponsorship": False,
                },
            ),
        )
        monkeypatch.setenv("APPLYKIT_PROFILE", str(prof))
        assert answer_facts.rule_option("Are you legally authorized to work in this country?", ["Yes", "No"]) == "No"
        assert answer_facts.rule_text("Are you legally authorized to work in this country?")[0] == "No"
        assert (
            answer_facts.rule_option("Are you legally authorized to work without sponsorship?", ["Yes", "No"]) == "No"
        )
        assert answer_facts.rule_option("Do you hold F-1 OPT / CPT?", ["Yes", "No"]) == "No"

        # 即使 profile 誤填 can_work_without_sponsorship=True，仍不可高估回 Yes
        over_prof = _write_profile(
            tmp_path,
            _base_profile(
                region="us",
                work_authorization={
                    "status": bare_f1,
                    "needs_sponsorship": False,
                    "can_work_without_sponsorship": True,
                },
            ),
        )
        monkeypatch.setenv("APPLYKIT_PROFILE", str(over_prof))
        assert (
            answer_facts.rule_option("Are you legally authorized to work without sponsorship?", ["Yes", "No"])
            == ASK_USER
        )
        assert answer_facts.rule_text("Are you legally authorized to work without sponsorship?")[0] == ASK_USER

    # 2. UK Student Visa / EU Student Residence Permit / TW 學生工作許可、僑外生工作許可、依親居留
    #    受工時或身分條件限制，面對一般工作授權題必須導向 ASK_USER，不可高估為 Yes
    for code, status in [
        ("uk", "Student Visa"),
        ("eu", "Student Residence Permit"),
        ("tw", "學生工作許可"),
        ("tw", "僑外生工作許可"),
        ("tw", "依親居留"),
    ]:
        prof = _write_profile(
            tmp_path,
            _base_profile(
                region=code,
                work_authorization={
                    "status": status,
                    "needs_sponsorship": True,
                    "can_work_without_sponsorship": False,
                },
            ),
        )
        monkeypatch.setenv("APPLYKIT_PROFILE", str(prof))
        assert (
            answer_facts.rule_option("Are you legally authorized to work in this country?", ["Yes", "No"])
            == ASK_USER
        )
        assert answer_facts.rule_text("Are you legally authorized to work in this country?")[0] == ASK_USER
        assert (
            answer_facts.rule_option("Are you legally authorized to work without sponsorship?", ["Yes", "No"]) == "No"
        )

        over_prof = _write_profile(
            tmp_path,
            _base_profile(
                region=code,
                work_authorization={
                    "status": status,
                    "needs_sponsorship": False,
                    "can_work_without_sponsorship": True,
                },
            ),
        )
        monkeypatch.setenv("APPLYKIT_PROFILE", str(over_prof))
        assert (
            answer_facts.rule_option("Are you legally authorized to work without sponsorship?", ["Yes", "No"])
            == ASK_USER
        )


def test_cross_region_pass_questions_and_pr_patterns(monkeypatch, tmp_path):
    # US Citizen 遇到 SG / UK / TW / EU 專屬身分題，不可誤答 Yes
    us_cit = _write_profile(
        tmp_path,
        _base_profile(
            region="us",
            work_authorization={
                "status": "US Citizen",
                "needs_sponsorship": False,
                "can_work_without_sponsorship": True,
            },
        ),
    )
    monkeypatch.setenv("APPLYKIT_PROFILE", str(us_cit))
    for cross_q in (
        "Are you a Singapore Citizen or Permanent Resident?",
        "Are you Singaporean?",
        "Do you hold an Employment Pass?",
        "Are you a British Citizen or ILR holder?",
        "Are you a Taiwan Citizen or APRC holder?",
        "Are you an EU/EEA Citizen?",
    ):
        assert answer_facts.rule_option(cross_q, ["Yes", "No"]) == ASK_USER
        assert answer_facts.rule_text(cross_q)[0] == ASK_USER

    # Green Card / ILR / APRC 透過各地區 PR option_patterns 正確辨識（不因沒寫 "permanent resident" 漏判）
    us_gc = _write_profile(
        tmp_path,
        _base_profile(
            region="us",
            work_authorization={"status": "Green Card", "needs_sponsorship": False, "can_work_without_sponsorship": True},
        ),
    )
    monkeypatch.setenv("APPLYKIT_PROFILE", str(us_gc))
    assert answer_facts.rule_option("Are you a US Citizen or Green Card holder?", ["Yes", "No"]) == "Yes"
    assert answer_facts.rule_option("Are you a US Citizen?", ["Yes", "No"]) == "No"

    uk_ilr = _write_profile(
        tmp_path,
        _base_profile(
            region="uk",
            work_authorization={"status": "ILR", "needs_sponsorship": False, "can_work_without_sponsorship": True},
        ),
    )
    monkeypatch.setenv("APPLYKIT_PROFILE", str(uk_ilr))
    assert answer_facts.rule_option("Are you a British Citizen or do you hold Indefinite Leave to Remain?", ["Yes", "No"]) == "Yes"
    assert answer_facts.rule_option("Do you hold Pre-settled Status?", ["Yes", "No"]) == "No"

    uk_pre = _write_profile(
        tmp_path,
        _base_profile(
            region="uk",
            work_authorization={"status": "Pre-settled Status", "needs_sponsorship": False, "can_work_without_sponsorship": True},
        ),
    )
    monkeypatch.setenv("APPLYKIT_PROFILE", str(uk_pre))
    assert answer_facts.rule_option("Do you hold Settled Status?", ["Yes", "No"]) == "No"
    assert answer_facts.rule_option("Do you hold Pre-settled Status?", ["Yes", "No"]) == "Yes"

    tw_aprc = _write_profile(
        tmp_path,
        _base_profile(
            region="tw",
            work_authorization={"status": "APRC", "needs_sponsorship": False, "can_work_without_sponsorship": True},
        ),
    )
    monkeypatch.setenv("APPLYKIT_PROFILE", str(tw_aprc))
    assert answer_facts.rule_option("Are you a Taiwan Citizen or APRC holder?", ["Yes", "No"]) == "Yes"

    # SG Citizen 遇到 US 題目回 ASK_USER，SG 題目正常作答
    sg_cit = _write_profile(
        tmp_path,
        _base_profile(
            region="sg",
            work_authorization={"status": "Singapore Citizen", "needs_sponsorship": False, "can_work_without_sponsorship": True},
        ),
    )
    monkeypatch.setenv("APPLYKIT_PROFILE", str(sg_cit))
    assert answer_facts.rule_option("Are you a US Citizen or Green Card holder?", ["Yes", "No"]) == ASK_USER
    assert answer_facts.rule_option("Are you Singaporean?", ["Yes", "No"]) == "Yes"


# ---------------------------------------------------------------------------
# 5. profile_schema.py 檢查
# ---------------------------------------------------------------------------


def test_profile_schema_work_auth_status_is_free_text_with_multi_region_hint():
    field = profile_schema.field_by_path("work_authorization.status")
    assert field is not None
    assert field.kind == "text"
    assert field.required is True
    assert field.choices == ()
    for marker in ("Student Pass", "就業金卡", "Green Card", "ILR", "Blue Card"):
        assert marker in field.hint
