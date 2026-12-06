"""Windows 原生安裝器（install.ps1 / applykit.cmd）與 secrets_store Windows 路徑的離線測試。

全程在 macOS/Linux 上可離線執行，不連網、不啟動真實瀏覽器，也不在 Windows 實機執行 PowerShell。
"""
import importlib
import platform
import re
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import secrets_store  # noqa: E402


# ---------- install.sh <-> applykit.cmd 子命令對齊 ----------

def _parse_install_sh_launcher():
    """從 install.sh 抽出 ./applykit 的子命令與對應腳本。"""
    text = (ROOT / "install.sh").read_text(encoding="utf-8")
    m = re.search(r"cat > \"\$DIR/applykit\" <<LAUNCHER\n(.*?)\nLAUNCHER", text, re.S)
    assert m, "在 install.sh 找不到 launcher heredoc"
    launcher = m.group(1)
    case_m = re.search(r'case "\\?\$cmd" in\n(.*?)\nesac', launcher, re.S)
    assert case_m, "在 install.sh launcher 找不到 case 區塊"

    cmds = {}
    help_aliases = set()
    for line in case_m.group(1).splitlines():
        s = line.strip()
        # 例如: doctor) exec "\$VPY" "\$DIR/doctor.py" "\$@" ;;
        m_exec = re.match(
            r'^([a-z]+)\)\s+exec\s+"\\?\$VPY"\s+(?:"\\?\$DIR/([^"]+)"\s+)?"\\?\$@"\s*;;$',
            s,
        )
        if m_exec:
            name, target = m_exec.group(1), m_exec.group(2)
            cmds[name] = target  # python 子命令的 target 為 None
            continue
        m_help = re.match(r'^([a-z0-9|_-]+)\)$', s)
        if m_help and "help" in m_help.group(1):
            help_aliases.update(m_help.group(1).split("|"))
    return cmds, help_aliases


def _parse_applykit_cmd():
    """從 applykit.cmd 抽出子命令分派目標、help 別名與標籤內容。"""
    raw = (ROOT / "applykit.cmd").read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf"), "applykit.cmd 不可以有 UTF-8 BOM（cmd.exe 會解析失敗）"
    text = raw.decode("utf-8")

    dispatch = {}
    help_aliases = set()
    for m in re.finditer(r'^if "%CMD%"=="([^"]+)"\s+goto\s+:([A-Za-z0-9_]+)\s*$', text, re.M):
        cmd_name, label = m.group(1), m.group(2)
        if label == "cmd_help":
            help_aliases.add(cmd_name)
        else:
            dispatch[cmd_name] = label

    labels = {}
    parts = re.split(r'^:([A-Za-z0-9_]+)\r?\n', text, flags=re.M)
    for i in range(1, len(parts), 2):
        labels[parts[i]] = parts[i + 1]

    targets = {}
    for cmd_name, label in dispatch.items():
        body = labels[label]
        assert "exit /b %ERRORLEVEL%" in body, f"{cmd_name} 沒有回傳 %ERRORLEVEL%"
        assert "%ARGS%" in body, f"{cmd_name} 沒有轉傳 %ARGS%"
        m_py = re.search(r'"%VPY%"\s+"%DIR%\\([^"]+)"%ARGS%', body)
        if m_py:
            targets[cmd_name] = m_py.group(1)
        elif '"%VPY%"%ARGS%' in body:
            targets[cmd_name] = None
        else:
            pytest.fail(f"無法解析 {cmd_name} 在 :{label} 的呼叫目標：{body!r}")

    return text, targets, help_aliases, labels


def test_applykit_cmd_matches_install_sh_subcommands():
    sh_cmds, sh_help = _parse_install_sh_launcher()
    cmd_text, cmd_targets, cmd_help, labels = _parse_applykit_cmd()

    assert sh_cmds == {
        "doctor": "doctor.py",
        "setup": "setup.py",
        "scan": "scan.py",
        "track": "tracker.py",
        "mail": "local_mail_tracker.py",
        "ui": "ui.py",
        "schedule": "scheduler.py",
        "python": None,
    }
    assert cmd_targets == sh_cmds
    assert cmd_help == sh_help == {"help", "-h", "--help"}

    # 確認使用說明把所有指令都列出來
    help_body = labels["cmd_help"]
    for name in sh_cmds:
        assert re.search(rf'\b{re.escape(name)}\b', help_body), f"help 漏掉 {name}"
    assert "exit /b 0" in help_body

    # echo 裡的 < 與 > 必須跳脫成 ^< 與 ^>
    for line in help_body.splitlines():
        if line.strip().startswith("echo "):
            unescaped = re.sub(r'\^[<>]', '', line)
            assert "<" not in unescaped and ">" not in unescaped, f"未跳脫的重導向字元：{line}"

    assert 'if "%CMD%"=="" set "CMD=help"' in cmd_text


def test_applykit_cmd_env_args_and_error_handling():
    raw = (ROOT / "applykit.cmd").read_bytes()
    assert b"\r\n" in raw, "applykit.cmd 應使用 CRLF 換行"
    text = raw.decode("utf-8")

    # 環境目錄與 venv 路徑
    assert "if defined APPLYKIT_DIR" in text
    assert "%USERPROFILE%\\.applykit" in text
    assert "venv\\Scripts\\python.exe" in text
    assert "if not exist \"%VPY%\"" in text
    assert ".\\install.ps1" in text

    # shift 後必須用 %ARGS%，不能直接傳 %*（cmd.exe 的 shift 不會改 %*）
    assert "shift" in text
    assert "%*" not in text

    # 找不到 venv 與未知指令都要回傳非 0
    assert text.count("exit /b 1") >= 2
    assert "不認識的指令" in text


# ---------- install.ps1 結構驗證 ----------

def test_install_ps1_structure_and_guidance():
    raw = (ROOT / "install.ps1").read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf"), "install.ps1 應含 UTF-8 BOM 以相容 Windows PowerShell 5.1"
    text = raw.decode("utf-8-sig")

    # 覆寫目錄與預設家目錄
    assert "$env:APPLYKIT_DIR" in text
    assert 'Join-Path $env:USERPROFILE ".applykit"' in text
    assert '"Scripts"' in text and '"python.exe"' in text

    # Python 3.10+ 與 venv 檢查
    assert '"py"' in text and '"-3"' in text
    assert '"python"' in text and '"python3"' in text
    assert "sys.version_info >= (3, 10)" in text
    assert "import sys, venv" in text

    # 缺 Python 時的引導訊息
    assert "https://www.python.org/downloads/" in text
    assert "Add python.exe to PATH" in text
    assert "winget install -e --id Python.Python.3.12" in text

    # venv 建立與套件安裝
    assert '"-m", "venv"' in text
    assert "-m pip install --quiet --upgrade pip" in text
    assert "requirements.txt" in text

    # Playwright 瀏覽器檢查與重試提示
    assert "ms-playwright" in text
    assert "chromium-*" in text
    assert "-m playwright install chromium" in text

    # 個人檔案引導與 doctor
    assert "profile.yaml" in text
    assert "[Y/n]" in text
    assert "PDF 履歷" in text
    assert "Gmail" in text
    assert "應用程式密碼" in text
    assert "證件號碼不會問" in text
    assert "setup.py" in text
    assert "doctor.py" in text
    assert ".\\applykit.cmd scan --dry-run" in text
    assert ".\\applykit.cmd doctor" in text


def test_install_ps1_embedded_launcher_matches_applykit_cmd():
    ps1_text = (ROOT / "install.ps1").read_text(encoding="utf-8-sig")
    m = re.search(r"\$LauncherContent = @'\r?\n(.*?)\r?\n'@", ps1_text, re.S)
    assert m, "install.ps1 缺少 $LauncherContent here-string"
    embedded = m.group(1).replace("\r\n", "\n") + "\n"
    actual = (ROOT / "applykit.cmd").read_text(encoding="utf-8").replace("\r\n", "\n")
    assert embedded == actual, "install.ps1 內嵌的 applykit.cmd 範本與 repo 中的 applykit.cmd 不一致"


def test_requirements_includes_keyring_for_windows():
    reqs = (ROOT / "requirements.txt").read_text(encoding="utf-8")
    assert any(
        "keyring" in ln and 'sys_platform != "darwin"' in ln
        for ln in reqs.splitlines()
        if not ln.strip().startswith("#")
    )


def test_readme_windows_section_honest_about_unverified():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert ".\\install.ps1" in readme
    assert ".\\applykit.cmd" in readme
    assert "未在 Windows 實機驗證" in readme
    assert "WSL" in readme and "備案" in readme


# ---------- secrets_store.py Windows keyring 測試 ----------

class _FakeKeyringError(Exception):
    pass


class _FakeNoKeyringError(_FakeKeyringError, RuntimeError):
    pass


class _FakePasswordSetError(_FakeKeyringError):
    pass


class _FakePasswordDeleteError(_FakeKeyringError):
    pass


class _FakeKeyringLocked(_FakeKeyringError):
    pass


class _FakeInitError(_FakeKeyringError):
    pass


def _make_fake_keyring(*, backend=None, fail_on_get=None, fail_on_set=None, fail_on_delete=None):
    """建立離線用的假 keyring 模組，模擬 Windows Credential Manager 行為。"""
    kr = types.ModuleType("keyring")
    kr.errors = types.SimpleNamespace(
        KeyringError=_FakeKeyringError,
        NoKeyringError=_FakeNoKeyringError,
        PasswordSetError=_FakePasswordSetError,
        PasswordDeleteError=_FakePasswordDeleteError,
        KeyringLocked=_FakeKeyringLocked,
        InitError=_FakeInitError,
    )
    kr.store = {}

    if backend is None:
        class WinVaultKeyring:
            priority = 5
        WinVaultKeyring.__module__ = "keyring.backends.Windows"
        backend = WinVaultKeyring()

    kr.get_keyring = lambda: backend

    def set_password(service, key, value):
        if fail_on_set is not None:
            raise fail_on_set
        kr.store[(service, key)] = value

    def get_password(service, key):
        if fail_on_get is not None:
            raise fail_on_get
        return kr.store.get((service, key))

    def delete_password(service, key):
        if fail_on_delete is not None:
            raise fail_on_delete
        if (service, key) not in kr.store:
            raise _FakePasswordDeleteError(service)
        del kr.store[(service, key)]

    kr.set_password = set_password
    kr.get_password = get_password
    kr.delete_password = delete_password
    return kr


@pytest.mark.parametrize("mock_mode", ["platform_system", "module_sys"])
def test_secrets_store_windows_put_get_delete_roundtrip(monkeypatch, mock_mode):
    fake_kr = _make_fake_keyring()
    monkeypatch.setitem(sys.modules, "keyring", fake_kr)
    if mock_mode == "platform_system":
        monkeypatch.setattr(platform, "system", lambda: "Windows")
    else:
        monkeypatch.setattr(secrets_store, "_SYS", "Windows")

    def boom(*a, **kw):
        raise AssertionError("Windows 路徑不該呼叫 macOS security 指令")

    monkeypatch.setattr(secrets_store, "_mac", boom)

    assert secrets_store.get("gmail_app_password") is None

    sample_a = "aaaa-bbbb-cccc-dddd"
    sample_b = "eeee-ffff-gggg-hhhh"
    secrets_store.put("gmail_app_password", sample_a)
    assert secrets_store.get("gmail_app_password") == sample_a
    assert fake_kr.store[("applykit", "gmail_app_password")] == sample_a

    # 覆蓋舊值
    secrets_store.put("gmail_app_password", sample_b)
    assert secrets_store.get("gmail_app_password") == sample_b

    # 刪除存在項目回 True，再刪一次（不存在而丟 PasswordDeleteError）回 False
    assert secrets_store.delete("gmail_app_password") is True
    assert secrets_store.get("gmail_app_password") is None
    assert secrets_store.delete("gmail_app_password") is False


def test_secrets_store_windows_put_empty_and_get_required(monkeypatch):
    fake_kr = _make_fake_keyring()
    monkeypatch.setitem(sys.modules, "keyring", fake_kr)
    monkeypatch.setattr(platform, "system", lambda: "Windows")

    with pytest.raises(secrets_store.SecretError, match="空值不存"):
        secrets_store.put("gmail_app_password", "")

    with pytest.raises(secrets_store.SecretError, match="鑰匙圈裡沒有"):
        secrets_store.get("gmail_app_password", required=True)


def test_secrets_store_windows_missing_keyring_raises(monkeypatch):
    monkeypatch.setitem(sys.modules, "keyring", None)
    monkeypatch.setattr(platform, "system", lambda: "Windows")

    with pytest.raises(secrets_store.SecretError, match="keyring"):
        secrets_store.put("k", "val-123456")
    with pytest.raises(secrets_store.SecretError, match="keyring"):
        secrets_store.get("k")
    with pytest.raises(secrets_store.SecretError, match="keyring"):
        secrets_store.delete("k")


@pytest.mark.parametrize("backend_mod,backend_name", [
    ("keyring.backends.fail", "Keyring"),
    ("keyring.backends.null", "Keyring"),
    ("custom.mod", "FailKeyring"),
    ("custom.mod", "NullKeyring"),
])
def test_secrets_store_windows_rejects_fail_or_null_backend(monkeypatch, backend_mod, backend_name):
    cls = type(backend_name, (), {"__module__": backend_mod, "priority": 0})
    fake_kr = _make_fake_keyring(backend=cls())
    monkeypatch.setitem(sys.modules, "keyring", fake_kr)
    monkeypatch.setattr(platform, "system", lambda: "Windows")

    for fn in (
        lambda: secrets_store.put("k", "val-123456"),
        lambda: secrets_store.get("k"),
        lambda: secrets_store.delete("k"),
    ):
        with pytest.raises(secrets_store.SecretError, match="沒有可用的系統鑰匙圈後端"):
            fn()


def test_secrets_store_windows_converts_keyring_errors(monkeypatch):
    base_kr = _make_fake_keyring()
    NoKeyringError = base_kr.errors.NoKeyringError
    KeyringError = base_kr.errors.KeyringError

    for err in (NoKeyringError("no backend"), KeyringError("locked")):
        fake_kr = _make_fake_keyring(fail_on_set=err, fail_on_get=err, fail_on_delete=err)
        monkeypatch.setitem(sys.modules, "keyring", fake_kr)
        monkeypatch.setattr(platform, "system", lambda: "Windows")

        with pytest.raises(secrets_store.SecretError):
            secrets_store.put("k", "val-123456")
        with pytest.raises(secrets_store.SecretError):
            secrets_store.get("k")
        with pytest.raises(secrets_store.SecretError):
            secrets_store.delete("k")


def test_secrets_store_windows_delete_error_while_entry_still_present_raises(monkeypatch):
    probe_kr = _make_fake_keyring()
    err = probe_kr.errors.PasswordDeleteError("denied")
    fake_kr = _make_fake_keyring(fail_on_delete=err)
    fake_kr.store[("applykit", "k")] = "still-here"
    monkeypatch.setitem(sys.modules, "keyring", fake_kr)
    monkeypatch.setattr(platform, "system", lambda: "Windows")

    with pytest.raises(secrets_store.SecretError, match="刪除系統鑰匙圈失敗"):
        secrets_store.delete("k")


def test_applykit_profile_gmail_credentials_survives_windows_nokeyring(monkeypatch, tmp_path):
    prof_path = tmp_path / "profile.yaml"
    prof_path.write_text(
        "identity:\n  email: ada@example.com\n"
        "work_authorization:\n  status: Citizen\n"
        "education:\n  current_school: Example Univ\n"
        "documents:\n  resume: resume.pdf\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("APPLYKIT_DIR", str(tmp_path))
    monkeypatch.setenv("APPLYKIT_PROFILE", str(prof_path))

    prof_mod = importlib.import_module("applykit_profile")
    importlib.reload(prof_mod)

    probe_kr = _make_fake_keyring()
    fake_kr = _make_fake_keyring(fail_on_get=probe_kr.errors.NoKeyringError("none"))
    monkeypatch.setitem(sys.modules, "keyring", fake_kr)
    monkeypatch.setattr(platform, "system", lambda: "Windows")

    addr, pw = prof_mod.gmail_credentials()
    assert addr == "ada@example.com"
    assert pw is None
