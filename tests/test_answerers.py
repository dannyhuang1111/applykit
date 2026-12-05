"""離線單元與整合測試：驗證 answerers/ 可抽換問答介面與 shared_apply_core 重構。"""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

import pytest

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import answerers  # noqa: E402
import applykit_profile  # noqa: E402
from answerers.base import ASK_USER, AnswerResult, build_open_prompt  # noqa: E402
from answerers.claude_cli import ClaudeCliAnswerer  # noqa: E402
from answerers.ollama import OllamaAnswerer  # noqa: E402
from answerers.rules_only import RulesOnlyAnswerer  # noqa: E402
import shared_apply_core  # noqa: E402


class _FakeHTTPResponse:
    def __init__(self, body: bytes):
        self._buf = io.BytesIO(body)

    def read(self) -> bytes:
        return self._buf.read()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


def _write_temp_profile(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    providers=None,
    ollama_model: str = "qwen3:8b",
    ollama_url: str = "http://localhost:11434/api/generate",
) -> Path:
    """建立不含個資的暫存 profile.yaml，並將 APPLYKIT_PROFILE 指向它。"""
    import yaml

    providers_list = ["ollama", "rules_only"] if providers is None else list(providers)
    data = {
        "identity": {
            "first_name": "Ada",
            "last_name": "Lovelace",
            "preferred_name": "Ada",
            "email": "ada@example.com",
            "phone": "+65 6000 0000",
            "nationality": "Taiwan",
            "linkedin_url": "https://www.linkedin.com/in/example-profile",
        },
        "location": {
            "city": "Singapore",
            "address": "1 Example Way",
            "postal_code": "119077",
            "country": "Singapore",
        },
        "region": "sg",
        "work_authorization": {
            "status": "Student Pass",
            "needs_sponsorship": False,
            "can_work_without_sponsorship": True,
            "notice_period_days": 0,
        },
        "education": {
            "current_school": "National University of Singapore",
            "degree": "Master of Science, Data Science",
            "enrolment": "2026-08",
            "expected_graduation": "2027-06",
            "previous_school": "Example University",
            "previous_degree": "Bachelor of Science",
            "gpa": "4.0 / 4.3",
        },
        "availability": {
            "internship_start": "2027-01-11",
            "internship_end": "2027-06-30",
            "full_time_or_part_time": "Full-time",
            "days_per_week": 5,
            "credit_bearing": True,
        },
        "compensation": {
            "expected_monthly": "1800",
            "currency": "SGD",
        },
        "documents": {
            "resume": "/Users/you/Documents/CV.pdf",
            "transcript": "",
            "cover_letter_template": "",
        },
        "answering": {
            "providers": providers_list,
            "ollama_model": ollama_model,
            "ollama_url": ollama_url,
        },
    }
    profile_path = tmp_path / "profile.yaml"
    profile_path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")

    monkeypatch.setenv("APPLYKIT_DIR", str(tmp_path))
    monkeypatch.setenv("APPLYKIT_PROFILE", str(profile_path))
    monkeypatch.setattr(applykit_profile, "APPLYKIT_DIR", tmp_path)
    monkeypatch.setattr(applykit_profile, "PROFILE_PATH", profile_path)
    applykit_profile._cache = None
    sys.modules.pop("answer_facts", None)
    return profile_path


@pytest.fixture(autouse=True)
def _reset_caches(monkeypatch):
    yield
    applykit_profile._cache = None
    sys.modules.pop("answer_facts", None)
    shared_apply_core.PENDING_USER_QUESTIONS.clear()


# ---------------------------------------------------------------------------
# 1. ClaudeCliAnswerer 測試
# ---------------------------------------------------------------------------


def test_claude_cli_success_and_cleans_output(tmp_path, monkeypatch):
    _write_temp_profile(tmp_path, monkeypatch)
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/local/bin/claude" if name == "claude" else None)

    captured_cmd = []

    def fake_run(cmd, capture_output=True, text=True, timeout=90):
        captured_cmd.extend(cmd)
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout="<think>internal reasoning</think>\n\nI bring strong Python and ML engineering experience.\n\n這是多餘的中文說明。",
            stderr="",
        )

    monkeypatch.setattr(subprocess, "run", fake_run)
    ans = ClaudeCliAnswerer(timeout=45).answer(
        "Why do you want this internship?",
        {"company": "Acme", "title": "Data Intern"},
        prompt="Test prompt",
    )
    assert ans is not None
    assert ans.provider == "claude_cli"
    assert ans.needs_user is False
    assert ans.answer == "I bring strong Python and ML engineering experience."
    assert captured_cmd == ["/usr/local/bin/claude", "-p", "Test prompt"]


def test_claude_cli_unavailable_when_which_returns_none(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda _name: None)

    def fail_run(*args, **kwargs):
        raise AssertionError("subprocess.run 不應在 claude 不存在時被呼叫")

    monkeypatch.setattr(subprocess, "run", fail_run)
    cli = ClaudeCliAnswerer()
    assert cli.is_available() is False
    assert cli.answer("Why this role?", {}, prompt="p") is None


@pytest.mark.parametrize(
    "exc",
    [
        subprocess.TimeoutExpired(cmd="claude", timeout=90),
        FileNotFoundError("claude not found"),
        OSError("permission denied"),
    ],
)
def test_claude_cli_exceptions_degrade_cleanly(monkeypatch, exc):
    monkeypatch.setattr(shutil, "which", lambda _name: "/usr/bin/claude")

    def fake_run(*args, **kwargs):
        raise exc

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert ClaudeCliAnswerer().answer("Why this role?", {}, prompt="p") is None


@pytest.mark.parametrize(
    "returncode,stdout,stderr",
    [
        (1, "Some output", ""),
        (0, "", ""),
        (0, "   \n  ", ""),
        (0, "Rate limit reached, try later", ""),
        (0, "You exceeded your usage quota.", ""),
        (0, "Auth error: please login again", ""),
        (0, "已達使用額度上限", ""),
        (0, "Error: limit exceeded", ""),
        (0, "Valid looking text", "API rate limit exceeded"),
        (0, "Valid looking text", "authentication error"),
        (0, "I couldn't find any record for this field.", ""),
    ],
)
def test_claude_cli_error_and_limit_signals_degrade_cleanly(tmp_path, monkeypatch, returncode, stdout, stderr):
    _write_temp_profile(tmp_path, monkeypatch)
    monkeypatch.setattr(shutil, "which", lambda _name: "/usr/bin/claude")
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(args[0], returncode, stdout=stdout, stderr=stderr),
    )
    assert ClaudeCliAnswerer().answer("Why this role?", {}, prompt="p") is None


def test_claude_cli_allows_normal_essay_containing_author(tmp_path, monkeypatch):
    _write_temp_profile(tmp_path, monkeypatch)
    monkeypatch.setattr(shutil, "which", lambda _name: "/usr/bin/claude")
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            args[0], 0, stdout="I am the author of an open-source ETL pipeline.", stderr=""
        ),
    )
    res = ClaudeCliAnswerer().answer("Describe a project.", {}, prompt="p")
    assert res is not None
    assert res.answer == "I am the author of an open-source ETL pipeline."


# ---------------------------------------------------------------------------
# 2. OllamaAnswerer 測試
# ---------------------------------------------------------------------------


def test_ollama_success_default_model_and_cleans_think(tmp_path, monkeypatch):
    _write_temp_profile(tmp_path, monkeypatch)
    seen_payloads = []
    seen_urls = []

    def fake_urlopen(req, timeout=60):
        seen_urls.append(req.full_url)
        seen_payloads.append(json.loads(req.data.decode("utf-8")))
        body = json.dumps(
            {"response": "<think>chain of thought</think>\n\nI built automated analytics tools."}
        ).encode("utf-8")
        return _FakeHTTPResponse(body)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    ollama = OllamaAnswerer()
    assert ollama.model == "qwen3:8b"
    assert ollama.url == "http://localhost:11434/api/generate"

    res = ollama.answer("Why do you want to work here?", {"company": "Acme"}, prompt="Prompt text")
    assert res is not None
    assert res.provider == "ollama"
    assert res.needs_user is False
    assert res.answer == "I built automated analytics tools."
    assert seen_urls == ["http://localhost:11434/api/generate"]
    assert seen_payloads[0]["model"] == "qwen3:8b"


def test_ollama_custom_model_and_url_from_profile(tmp_path, monkeypatch):
    _write_temp_profile(
        tmp_path,
        monkeypatch,
        ollama_model="llama3.1:8b",
        ollama_url="http://127.0.0.1:11435/api/generate",
    )
    seen = {}

    def fake_urlopen(req, timeout=60):
        seen["url"] = req.full_url
        seen["payload"] = json.loads(req.data.decode("utf-8"))
        return _FakeHTTPResponse(json.dumps({"response": "Tailored engineering response."}).encode("utf-8"))

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    res = OllamaAnswerer().answer("Why us?", {}, prompt="Prompt text")
    assert res is not None
    assert res.answer == "Tailored engineering response."
    assert seen["url"] == "http://127.0.0.1:11435/api/generate"
    assert seen["payload"]["model"] == "llama3.1:8b"


@pytest.mark.parametrize(
    "effect",
    [
        urllib.error.URLError(ConnectionRefusedError("Connection refused")),
        TimeoutError("timed out"),
        OSError("network unreachable"),
        b"{not valid json",
        b"null",
        b'{"error": "model not found"}',
        b'{"response": ""}',
        b'{"response": "<think>only thinking</think>"}',
    ],
)
def test_ollama_failures_and_bad_json_degrade_cleanly(tmp_path, monkeypatch, effect):
    _write_temp_profile(tmp_path, monkeypatch)

    def fake_urlopen(req, timeout=60):
        if isinstance(effect, Exception):
            raise effect
        return _FakeHTTPResponse(effect)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    assert OllamaAnswerer().answer("Why us?", {}, prompt="Prompt text") is None


# ---------------------------------------------------------------------------
# 3. RulesOnlyAnswerer 測試
# ---------------------------------------------------------------------------


def test_rules_only_hits_rule_without_llm_calls(tmp_path, monkeypatch):
    _write_temp_profile(tmp_path, monkeypatch)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no CLI")))
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no HTTP")))

    res = RulesOnlyAnswerer().answer("How did you hear about us?")
    assert res.provider == "rules_only"
    assert res.needs_user is False
    assert res.answer == "LinkedIn"


def test_rules_only_open_question_marks_needs_user(tmp_path, monkeypatch):
    _write_temp_profile(tmp_path, monkeypatch)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no CLI")))
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no HTTP")))

    res = RulesOnlyAnswerer().answer("Tell us about a challenging data science project you led.")
    assert res.provider == "rules_only"
    assert res.needs_user is True
    assert res.answer == ""
    assert "待使用者確認" in res.reason


@pytest.mark.parametrize(
    "question",
    [
        "What is your NRIC number?",
        "FIN number",
        "請輸入證件號碼",
        "Identity number",
        "居留證號碼",
    ],
)
def test_rules_only_id_number_always_returns_ask_user(tmp_path, monkeypatch, question):
    _write_temp_profile(tmp_path, monkeypatch)
    res = RulesOnlyAnswerer().answer(question)
    assert res.answer == ASK_USER
    assert res.needs_user is True


# ---------------------------------------------------------------------------
# 4. Profile provider 順序、降級、未知 provider 與無 profile 測試
# ---------------------------------------------------------------------------


def test_profile_providers_ollama_then_rules_only(tmp_path, monkeypatch):
    _write_temp_profile(tmp_path, monkeypatch, providers=["ollama", "rules_only"])

    cli_called = []
    monkeypatch.setattr(shutil, "which", lambda _n: "/usr/bin/claude")
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: cli_called.append(True))

    # Ollama 成功時直接採用 Ollama，不呼叫 Claude CLI
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda req, timeout=60: _FakeHTTPResponse(json.dumps({"response": "Ollama essay answer."}).encode("utf-8")),
    )
    res_ok = answerers.answer_question("Why this company?", {"company": "Acme", "title": "Intern"})
    assert res_ok.provider == "ollama"
    assert res_ok.needs_user is False
    assert res_ok.answer == "Ollama essay answer."
    assert cli_called == []

    # Ollama 連線失敗時降級至 rules_only，並標記待使用者確認
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda req, timeout=60: (_ for _ in ()).throw(urllib.error.URLError("down")),
    )
    res_down = answerers.answer_question("Why this company?", {"company": "Acme", "title": "Intern"})
    assert res_down.provider == "rules_only"
    assert res_down.needs_user is True
    assert res_down.answer == ""


def test_profile_providers_claude_cli_ollama_rules_only_fallback_chain(tmp_path, monkeypatch):
    _write_temp_profile(tmp_path, monkeypatch, providers=["claude_cli", "ollama", "rules_only"])
    monkeypatch.setattr(shutil, "which", lambda _n: "/usr/bin/claude")

    # 1) Claude CLI 成功 -> 不會打 Ollama
    ollama_calls = []

    def fail_if_ollama(req, timeout=60):
        ollama_calls.append(True)
        return _FakeHTTPResponse(json.dumps({"response": "from ollama"}).encode("utf-8"))

    monkeypatch.setattr(urllib.request, "urlopen", fail_if_ollama)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a[0], 0, stdout="From Claude CLI.", stderr=""),
    )
    res1 = answerers.answer_question("Why are you interested?", {"company": "Acme", "title": "DS"})
    assert res1.provider == "claude_cli"
    assert res1.answer == "From Claude CLI."
    assert ollama_calls == []

    # 2) Claude CLI 限流 -> 降級到 Ollama
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a[0], 0, stdout="rate limit exceeded", stderr=""),
    )
    res2 = answerers.answer_question("Why are you interested?", {"company": "Acme", "title": "DS"})
    assert res2.provider == "ollama"
    assert res2.answer == "from ollama"
    assert len(ollama_calls) == 1

    # 3) Claude CLI 與 Ollama 都失敗 -> 降級到 rules_only 標待確認
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda req, timeout=60: (_ for _ in ()).throw(TimeoutError("timeout")),
    )
    res3 = answerers.answer_question("Why are you interested?", {"company": "Acme", "title": "DS"})
    assert res3.provider == "rules_only"
    assert res3.needs_user is True
    assert res3.answer == ""


def test_unknown_provider_names_degrade_safely(tmp_path, monkeypatch):
    _write_temp_profile(tmp_path, monkeypatch, providers=["unknown_x", "rules_only"])
    res = answerers.answer_question("Why do you want this role?", {"company": "Acme"})
    assert res.provider == "rules_only"
    assert res.needs_user is True
    assert res.answer == ""

    res_all_unknown = answerers.answer_question(
        "Why do you want this role?",
        {"company": "Acme"},
        providers=["unknown_a", "unknown_b"],
    )
    assert res_all_unknown.needs_user is True
    assert res_all_unknown.answer == ""


def test_missing_profile_yaml_safe_degradation(tmp_path, monkeypatch):
    missing = tmp_path / "does_not_exist.yaml"
    monkeypatch.setenv("APPLYKIT_PROFILE", str(missing))
    monkeypatch.setattr(applykit_profile, "PROFILE_PATH", missing)
    applykit_profile._cache = None
    sys.modules.pop("answer_facts", None)

    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda req, timeout=60: (_ for _ in ()).throw(urllib.error.URLError("offline")),
    )

    # 開放題不應拋出 ProfileError
    res_open = answerers.answer_question("Why do you want to work with us?", {"company": "Acme"})
    assert res_open.needs_user is True
    assert res_open.answer == ""

    # 無 profile 時 OllamaAnswerer 仍保有預設模型與網址
    ollama = OllamaAnswerer()
    assert ollama.model == "qwen3:8b"
    assert ollama.url == "http://localhost:11434/api/generate"

    # 無 profile 時證件號碼仍必須回傳 ASK_USER
    res_id = answerers.answer_question("What is your NRIC number?")
    assert res_id.answer == ASK_USER
    assert res_id.needs_user is True


# ---------------------------------------------------------------------------
# 5. shared_apply_core 整合與保護測試
# ---------------------------------------------------------------------------


def test_shared_apply_core_imports_cleanly_without_profile_in_fresh_process(tmp_path):
    missing = tmp_path / "missing_profile.yaml"
    env = dict(os.environ)
    env["APPLYKIT_DIR"] = str(tmp_path)
    env["APPLYKIT_PROFILE"] = str(missing)
    script = (
        "import shared_apply_core as sc; "
        "assert sc.STATE_FILE == sc.APPLYKIT_DIR / 'state.json'; "
        "assert sc.EXTERNAL_QUEUE_FILE == sc.APPLYKIT_DIR / 'external_queue.json'; "
        "assert sc.JOBS_TG_PY == sc.BASE_DIR / 'tracker.py'; "
        "assert sc.STD_APPLY_EMAIL == ''; "
        "assert sc.STD_APPLY_FIRST_NAME == ''; "
        "assert sc.STD_APPLY_LAST_NAME == ''; "
        "assert sc.STD_APPLY_PASSWORD == ''; "
        "assert sc.STD_APPLY_PHONE == ''; "
        "assert sc.ask_claude_or_local_fallback('NRIC number', {}) == sc.ASK_USER"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(ROOT_DIR),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"


def test_shared_apply_core_ask_claude_or_local_fallback_integration(tmp_path, monkeypatch):
    _write_temp_profile(tmp_path, monkeypatch, providers=["claude_cli", "ollama", "rules_only"])
    monkeypatch.setattr(shutil, "which", lambda _n: "/usr/bin/claude")

    # 1) Claude CLI 成功
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a[0], 0, stdout="Strong fit for data science.", stderr=""),
    )
    ans = shared_apply_core.ask_claude_or_local_fallback(
        "Why do you want this role?", {"company": "Acme", "title": "Data Intern"}
    )
    assert ans == "Strong fit for data science."

    # 2) Claude CLI 失敗、Ollama 也失敗 -> 回傳空字串並記錄待確認
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a[0], 1, stdout="", stderr="quota exceeded"),
    )
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda req, timeout=60: (_ for _ in ()).throw(urllib.error.URLError("down")),
    )
    ans_empty = shared_apply_core.ask_claude_or_local_fallback(
        "Describe your leadership philosophy.", {"company": "Acme", "title": "Data Intern"}
    )
    assert ans_empty == ""
    assert len(shared_apply_core.PENDING_USER_QUESTIONS) == 1
    assert shared_apply_core.PENDING_USER_QUESTIONS[0]["provider"] == "rules_only"

    # 3) 規則題直接命中 rule_text，證件號碼永遠回傳 ASK_USER
    assert shared_apply_core.ask_claude_or_local_fallback("How did you hear about us?", {}) == "LinkedIn"
    assert shared_apply_core.ask_claude_or_local_fallback("Please enter your FIN number", {}) == shared_apply_core.ASK_USER


def test_shared_apply_core_loads_std_apply_fields_from_temp_profile(tmp_path, monkeypatch):
    profile_path = _write_temp_profile(tmp_path, monkeypatch)
    env = dict(os.environ)
    env["APPLYKIT_DIR"] = str(tmp_path)
    env["APPLYKIT_PROFILE"] = str(profile_path)
    script = (
        "import shared_apply_core as sc; "
        "assert sc.STD_APPLY_EMAIL == 'ada@example.com'; "
        "assert sc.STD_APPLY_FIRST_NAME == 'Ada'; "
        "assert sc.STD_APPLY_LAST_NAME == 'Lovelace'; "
        "assert sc.STD_APPLY_PASSWORD == ''; "
        "assert sc.STD_APPLY_PHONE == '+65 6000 0000'"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(ROOT_DIR),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"


def test_open_prompt_keyerror_is_safely_handled(tmp_path, monkeypatch):
    """確認 answer_facts.open_prompt 丟出 KeyError 或 ProfileError 時不會炸出未捕捉例外。"""
    _write_temp_profile(tmp_path, monkeypatch, providers=["ollama", "rules_only"])
    import answer_facts

    monkeypatch.setattr(
        answer_facts,
        "open_prompt",
        lambda _q, _job: (_ for _ in ()).throw(KeyError("在新加坡的工作許可身分")),
    )
    prompt = build_open_prompt("Why do you want this internship?", {"company": "Acme", "title": "Intern"})
    assert "Why do you want this internship?" in prompt

    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda req, timeout=60: _FakeHTTPResponse(json.dumps({"response": "Fallback prompt succeeded."}).encode("utf-8")),
    )
    res = shared_apply_core.ask_open_question(
        "Why do you want this internship?", {"company": "Acme", "title": "Intern"}
    )
    assert res.provider == "ollama"
    assert res.answer == "Fallback prompt succeeded."
