"""secrets_store.py 專用離線單元測試。

完全使用 monkeypatch 注入的假 keyring 與假 subprocess.run，
不碰真實作業系統鑰匙圈、不讀寫任何使用者設定或暫存憑證檔。
"""
import platform
import shutil
import subprocess
import sys
import traceback
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import secrets_store  # noqa: E402


class _FakeKeyringError(Exception):
    pass


class _FakeNoKeyringError(_FakeKeyringError, RuntimeError):
    pass


class _FakePasswordSetError(_FakeKeyringError):
    pass


class _FakePasswordDeleteError(_FakeKeyringError):
    pass


def _make_fake_keyring(*, backend=None, fail_on_set=None, fail_on_get=None, fail_on_delete=None):
    kr = types.ModuleType("keyring")
    kr.errors = types.SimpleNamespace(
        KeyringError=_FakeKeyringError,
        NoKeyringError=_FakeNoKeyringError,
        PasswordSetError=_FakePasswordSetError,
        PasswordDeleteError=_FakePasswordDeleteError,
    )
    kr.store = {}
    kr.calls = []

    if backend is None:
        class WinVaultKeyring:
            priority = 5
        WinVaultKeyring.__module__ = "keyring.backends.Windows"
        backend = WinVaultKeyring()

    kr.get_keyring = lambda: backend

    def set_password(service, key, value):
        kr.calls.append(("set_password", service, key, value))
        if fail_on_set is not None:
            raise fail_on_set
        kr.store[(service, key)] = value

    def get_password(service, key):
        kr.calls.append(("get_password", service, key))
        if fail_on_get is not None:
            raise fail_on_get
        return kr.store.get((service, key))

    def delete_password(service, key):
        kr.calls.append(("delete_password", service, key))
        if fail_on_delete is not None:
            raise fail_on_delete
        if (service, key) not in kr.store:
            raise _FakePasswordDeleteError(service)
        del kr.store[(service, key)]

    kr.set_password = set_password
    kr.get_password = get_password
    kr.delete_password = delete_password
    return kr


# 1. 空值不存
def test_put_empty_value_raises_secret_error(monkeypatch):
    monkeypatch.setattr(platform, "system", lambda: "Windows")
    with pytest.raises(secrets_store.SecretError, match="空值不存"):
        secrets_store.put("k", "")


# 2. Windows 分支：put / get / delete 與 SERVICE="applykit"
def test_windows_put_get_delete_passes_applykit_service(monkeypatch):
    fake_kr = _make_fake_keyring()
    monkeypatch.setitem(sys.modules, "keyring", fake_kr)
    monkeypatch.setattr(platform, "system", lambda: "Windows")

    sample_val = "fake-win-cred-9876"
    secrets_store.put("gmail_app_password", sample_val)
    assert secrets_store.get("gmail_app_password") == sample_val
    assert secrets_store.delete("gmail_app_password") is True
    assert secrets_store.get("gmail_app_password") is None

    assert fake_kr.calls == [
        ("set_password", "applykit", "gmail_app_password", sample_val),
        ("get_password", "applykit", "gmail_app_password"),
        ("delete_password", "applykit", "gmail_app_password"),
        ("get_password", "applykit", "gmail_app_password"),
    ]
    assert all(call[1] == "applykit" for call in fake_kr.calls)


# 3. 不可用後端（FailKeyring / NullKeyring / 空 ChainerBackend）在不同 OS 下給出正確提示
@pytest.mark.parametrize("backend_factory", [
    lambda: type("FailKeyring", (), {"__module__": "keyring.backends.fail", "priority": 0})(),
    lambda: type("NullKeyring", (), {"__module__": "keyring.backends.null", "priority": -1})(),
    lambda: type("ChainerBackend", (), {"__module__": "keyring.backends.chainer", "backends": ()})(),
])
@pytest.mark.parametrize("sys_name,expected_hint", [
    ("Windows", "憑證管理員"),
    ("Linux", "secretstorage"),
])
def test_unusable_backend_raises_with_os_hint(monkeypatch, backend_factory, sys_name, expected_hint):
    fake_kr = _make_fake_keyring(backend=backend_factory())
    monkeypatch.setitem(sys.modules, "keyring", fake_kr)
    monkeypatch.setattr(platform, "system", lambda: sys_name)

    for op in (
        lambda: secrets_store.put("k", "fake-val-1234"),
        lambda: secrets_store.get("k"),
        lambda: secrets_store.delete("k"),
    ):
        with pytest.raises(secrets_store.SecretError, match=expected_hint):
            op()


# 4. _is_unusable_backend 對正常後端回 False，異常後端回 True
def test_is_unusable_backend_normal_vs_unusable():
    class WinVaultKeyring:
        priority = 5
    WinVaultKeyring.__module__ = "keyring.backends.Windows"

    class NonEmptyChainerBackend:
        backends = [WinVaultKeyring()]
    NonEmptyChainerBackend.__module__ = "keyring.backends.chainer"

    class ChainerBackend:
        backends = ()
    ChainerBackend.__module__ = "keyring.backends.chainer"

    class FailKeyring:
        pass

    class NullKeyring:
        pass

    assert secrets_store._is_unusable_backend(WinVaultKeyring()) is False
    assert secrets_store._is_unusable_backend(NonEmptyChainerBackend()) is False
    assert secrets_store._is_unusable_backend(None) is True
    assert secrets_store._is_unusable_backend(FailKeyring()) is True
    assert secrets_store._is_unusable_backend(NullKeyring()) is True
    assert secrets_store._is_unusable_backend(ChainerBackend()) is True


# 5. PasswordDeleteError：條目不存在回 False；條目仍在改丟 SecretError
def test_delete_password_delete_error_missing_vs_still_present(monkeypatch):
    fake_kr = _make_fake_keyring()
    monkeypatch.setitem(sys.modules, "keyring", fake_kr)
    monkeypatch.setattr(platform, "system", lambda: "Windows")

    # 不存在 -> delete_password 丟 PasswordDeleteError -> get_password 為 None -> 回 False
    assert secrets_store.delete("missing_key") is False

    # 條目仍在卻丟 PasswordDeleteError -> 改丟 SecretError
    locked_kr = _make_fake_keyring(fail_on_delete=_FakePasswordDeleteError("cannot delete"))
    locked_kr.store[("applykit", "locked_key")] = "still-stored"
    monkeypatch.setitem(sys.modules, "keyring", locked_kr)
    with pytest.raises(secrets_store.SecretError, match="刪除系統鑰匙圈失敗"):
        secrets_store.delete("locked_key")


# 6. 錯誤訊息不得洩漏密碼值（Windows keyring 與 macOS security stderr）
def test_error_messages_redact_secret_value_on_windows_and_macos(monkeypatch):
    sentinel = "SENTINEL-DO-NOT-LEAK-9487"  # pii-gate: allow 測試用可辨識假密碼

    # Windows keyring 例外夾帶密碼值
    leaky_kr = _make_fake_keyring(
        fail_on_set=_FakeKeyringError(f"failed storing {sentinel} into vault")
    )
    monkeypatch.setitem(sys.modules, "keyring", leaky_kr)
    monkeypatch.setattr(platform, "system", lambda: "Windows")

    with pytest.raises(secrets_store.SecretError) as win_exc:
        secrets_store.put("gmail_app_password", sentinel)
    assert sentinel not in str(win_exc.value)
    assert sentinel not in "".join(traceback.format_exception(win_exc.value))
    assert "***" in str(win_exc.value)

    # Windows delete 條目仍在且 PasswordDeleteError 夾帶條目密碼
    leaky_del_kr = _make_fake_keyring(
        fail_on_delete=_FakePasswordDeleteError(f"denied for {sentinel}")
    )
    leaky_del_kr.store[("applykit", "gmail_app_password")] = sentinel
    monkeypatch.setitem(sys.modules, "keyring", leaky_del_kr)
    with pytest.raises(secrets_store.SecretError) as del_exc:
        secrets_store.delete("gmail_app_password")
    assert sentinel not in str(del_exc.value)
    assert sentinel not in "".join(traceback.format_exception(del_exc.value))
    assert "***" in str(del_exc.value)

    # macOS security stderr 夾帶密碼值
    monkeypatch.setattr(platform, "system", lambda: "Darwin")

    def fake_run_fail(cmd, capture_output=False, text=False, input=None):
        return subprocess.CompletedProcess(
            cmd, returncode=1, stdout="",
            stderr=f"security: unable to store {sentinel}\n",
        )

    monkeypatch.setattr(subprocess, "run", fake_run_fail)
    with pytest.raises(secrets_store.SecretError) as mac_exc:
        secrets_store.put("gmail_app_password", sentinel)
    assert sentinel not in str(mac_exc.value)
    assert "***" in str(mac_exc.value)


# 7. macOS 分支走 /usr/bin/security，不寫任何檔案
def test_macos_uses_security_cli_and_writes_no_files(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(platform, "system", lambda: "Darwin")
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/security" if name == "security" else None)

    recorded = []
    sample_val = "mac-fake-cred-5678"  # pii-gate: allow 測試用假憑證

    def fake_run(cmd, capture_output=False, text=False, input=None):
        recorded.append((cmd, capture_output, text, input))
        if cmd[1] == "find-generic-password":
            return subprocess.CompletedProcess(cmd, returncode=0, stdout=sample_val + "\n", stderr="")
        return subprocess.CompletedProcess(cmd, returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)

    secrets_store.put("gmail_app_password", sample_val)
    assert secrets_store.get("gmail_app_password") == sample_val
    assert secrets_store.delete("gmail_app_password") is True

    # 找不到時回 None / False
    def fake_run_missing(cmd, capture_output=False, text=False, input=None):
        recorded.append((cmd, capture_output, text, input))
        return subprocess.CompletedProcess(cmd, returncode=44, stdout="", stderr="not found\n")

    monkeypatch.setattr(subprocess, "run", fake_run_missing)
    assert secrets_store.get("missing_key") is None
    assert secrets_store.delete("missing_key") is False

    assert recorded == [
        (["/usr/bin/security", "add-generic-password", "-s", "applykit", "-a", "gmail_app_password", "-w", sample_val, "-U"], True, True, None),
        (["/usr/bin/security", "find-generic-password", "-s", "applykit", "-a", "gmail_app_password", "-w"], True, True, None),
        (["/usr/bin/security", "delete-generic-password", "-s", "applykit", "-a", "gmail_app_password"], True, True, None),
        (["/usr/bin/security", "find-generic-password", "-s", "applykit", "-a", "missing_key", "-w"], True, True, None),
        (["/usr/bin/security", "delete-generic-password", "-s", "applykit", "-a", "missing_key"], True, True, None),
    ]
    assert list(tmp_path.iterdir()) == []
