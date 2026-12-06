#!/usr/bin/env python3
"""憑證存取 —— 一律走作業系統的鑰匙圈，不落地成檔案。

macOS   /usr/bin/security（內建）
Windows keyring（Windows 憑證管理員）
Linux   keyring + secretstorage

對外只有三個函式：get / put / delete。
"""
import importlib
import platform
import shutil
import subprocess

SERVICE = "applykit"
_DEFAULT_SYS = platform.system()
_SYS = _DEFAULT_SYS


class SecretError(RuntimeError):
    pass


def _system() -> str:
    """回傳目前作業系統；同時相容直接覆寫 _SYS 或 mock platform.system()。"""
    return _SYS if _SYS != _DEFAULT_SYS else platform.system()


def _mac(args, input_=None):
    return subprocess.run(["/usr/bin/security"] + args, capture_output=True,
                          text=True, input=input_)


def _is_unusable_backend(backend) -> bool:
    if backend is None:
        return True
    for cls in type(backend).__mro__:
        mod = getattr(cls, "__module__", "") or ""
        name = getattr(cls, "__name__", "") or ""
        if mod.endswith((".fail", ".null")) or name in ("FailKeyring", "NullKeyring"):
            return True
        if name == "ChainerBackend" and not getattr(backend, "backends", ()):
            return True
    return False


def _get_keyring():
    try:
        import keyring
    except ImportError as e:
        raise SecretError("需要 keyring：pip install keyring") from e
    if keyring is None:
        raise SecretError("需要 keyring：pip install keyring")
    get_kr = getattr(keyring, "get_keyring", None)
    if callable(get_kr):
        try:
            backend = get_kr()
        except Exception as e:
            raise SecretError(f"初始化系統鑰匙圈失敗：{e}") from e
        if _is_unusable_backend(backend):
            cls = type(backend)
            desc = f"{getattr(cls, '__module__', '')}.{getattr(cls, '__name__', '')}".strip(".")
            if _system() == "Windows":
                hint = "請確認已安裝 keyring（pip install keyring）且 Windows 憑證管理員可用"
            else:
                hint = "Linux 需要 keyring + secret service（pip install keyring secretstorage）"
            raise SecretError(f"沒有可用的系統鑰匙圈後端（{desc}）。{hint}")
    return keyring


def _keyring_error_cls(kr, name: str):
    errs = getattr(kr, "errors", None)
    if errs is None and hasattr(kr, "__path__"):
        try:
            errs = importlib.import_module("keyring.errors")
        except Exception:
            return None
    if errs is None:
        return None
    cls = getattr(errs, name, None)
    if isinstance(cls, type) and issubclass(cls, BaseException):
        return cls
    return None


def _keyring_error_classes(kr, exclude: tuple[str, ...] = ()) -> tuple[type[BaseException], ...]:
    names = ("KeyringError", "NoKeyringError", "PasswordSetError",
             "PasswordDeleteError", "KeyringLocked", "InitError")
    classes = []
    for name in names:
        if name in exclude:
            continue
        cls = _keyring_error_cls(kr, name)
        if cls is not None and cls not in classes:
            classes.append(cls)
    return tuple(classes)


def _redact_secret(msg: str, secret: str | None) -> str:
    if not secret:
        return msg
    for needle in (secret, repr(secret)):
        if needle and needle in msg:
            msg = msg.replace(needle, "***")
    return msg


def _call_keyring(kr, action: str, fn, *args, redact: str | None = None):
    err_types = _keyring_error_classes(kr) + (RuntimeError, OSError)
    try:
        return fn(*args)
    except SecretError:
        raise
    except err_types as e:
        raw = str(e)
        masked = _redact_secret(raw, redact)
        cause = None if masked != raw else e
        raise SecretError(f"{action}系統鑰匙圈失敗：{masked}") from cause


def put(key: str, value: str) -> None:
    """存一筆憑證。同名會覆蓋。"""
    if not value:
        raise SecretError("空值不存")
    if _system() == "Darwin":
        # -U 覆蓋。密碼經由 argv 傳給 security，所以同一個使用者的其他程序在那一瞬間
        # 可以用 ps 看到。這個工具的信任邊界就是「你這個使用者帳號」，所以可以接受；
        # 但它不會落地成檔案，也不會進 shell 歷史。
        r = _mac(["add-generic-password", "-s", SERVICE, "-a", key, "-w", value, "-U"])
        if r.returncode != 0:
            detail = _redact_secret((r.stderr or "").strip(), value)
            raise SecretError(detail or "寫入鑰匙圈失敗")
        return
    kr = _get_keyring()
    _call_keyring(kr, "寫入", kr.set_password, SERVICE, key, value, redact=value)


def get(key: str, required: bool = False) -> str | None:
    if _system() == "Darwin":
        if not shutil.which("security"):
            raise SecretError("找不到 security 指令")
        r = _mac(["find-generic-password", "-s", SERVICE, "-a", key, "-w"])
        if r.returncode == 0:
            return r.stdout.rstrip("\n")
        val = None
    else:
        kr = _get_keyring()
        val = _call_keyring(kr, "讀取", kr.get_password, SERVICE, key)
    if required and not val:
        raise SecretError(f"鑰匙圈裡沒有 {key}，請跑 python3 setup.py")
    return val


def delete(key: str) -> bool:
    if _system() == "Darwin":
        return _mac(["delete-generic-password", "-s", SERVICE, "-a", key]).returncode == 0
    kr = _get_keyring()
    delete_err = _keyring_error_cls(kr, "PasswordDeleteError")
    other_errs = _keyring_error_classes(kr, exclude=("PasswordDeleteError",)) + (RuntimeError, OSError)
    try:
        kr.delete_password(SERVICE, key)
        return True
    except SecretError:
        raise
    except Exception as e:
        if delete_err and isinstance(e, delete_err):
            # WinVaultKeyring 在條目不存在時會丟 PasswordDeleteError；
            # 若仍讀得出密碼代表條目存在卻刪除失敗，改回報 SecretError。
            try:
                still_there = kr.get_password(SERVICE, key)
            except Exception:
                still_there = None
            if still_there is None:
                return False
            raw = str(e)
            masked = _redact_secret(raw, still_there if isinstance(still_there, str) else None)
            cause = None if masked != raw else e
            raise SecretError(f"刪除系統鑰匙圈失敗：{masked}") from cause
        if isinstance(e, other_errs):
            raise SecretError(f"刪除系統鑰匙圈失敗：{e}") from e
        raise


if __name__ == "__main__":
    import sys
    if len(sys.argv) < 3:
        print("用法：secrets_store.py get|put|delete <key> [value]")
        sys.exit(1)
    cmd, key = sys.argv[1], sys.argv[2]
    try:
        if cmd == "get":
            v = get(key)
            print("（有存，不顯示內容）" if v else "（沒有）")
        elif cmd == "put":
            if len(sys.argv) < 4:
                print("用法：secrets_store.py put <key> <value>")
                sys.exit(1)
            put(key, sys.argv[3]); print("已存入鑰匙圈")
        elif cmd == "delete":
            print("已刪除" if delete(key) else "找不到")
        else:
            print("用法：secrets_store.py get|put|delete <key> [value]")
            sys.exit(1)
    except SecretError as e:
        print(f"錯誤：{e}", file=sys.stderr)
        sys.exit(1)
