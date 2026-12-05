#!/usr/bin/env python3
"""憑證存取 —— 一律走作業系統的鑰匙圈，不落地成檔案。

macOS   /usr/bin/security（內建）
Windows keyring（Windows 憑證管理員）
Linux   keyring + secretstorage

對外只有三個函式：get / put / delete。
"""
import platform
import shutil
import subprocess

SERVICE = "applykit"
_SYS = platform.system()


class SecretError(RuntimeError):
    pass


def _mac(args, input_=None):
    return subprocess.run(["/usr/bin/security"] + args, capture_output=True,
                          text=True, input=input_)


def put(key: str, value: str) -> None:
    """存一筆憑證。同名會覆蓋。"""
    if not value:
        raise SecretError("空值不存")
    if _SYS == "Darwin":
        # -U 覆蓋。密碼經由 argv 傳給 security，所以同一個使用者的其他程序在那一瞬間
        # 可以用 ps 看到。這個工具的信任邊界就是「你這個使用者帳號」，所以可以接受；
        # 但它不會落地成檔案，也不會進 shell 歷史。
        r = _mac(["add-generic-password", "-s", SERVICE, "-a", key, "-w", value, "-U"])
        if r.returncode != 0:
            raise SecretError(r.stderr.strip() or "寫入鑰匙圈失敗")
        return
    try:
        import keyring
    except ImportError:
        raise SecretError("需要 keyring：pip install keyring")
    keyring.set_password(SERVICE, key, value)


def get(key: str, required: bool = False) -> str | None:
    if _SYS == "Darwin":
        if not shutil.which("security"):
            raise SecretError("找不到 security 指令")
        r = _mac(["find-generic-password", "-s", SERVICE, "-a", key, "-w"])
        if r.returncode == 0:
            return r.stdout.rstrip("\n")
        val = None
    else:
        try:
            import keyring
        except ImportError:
            raise SecretError("需要 keyring：pip install keyring")
        val = keyring.get_password(SERVICE, key)
    if required and not val:
        raise SecretError(f"鑰匙圈裡沒有 {key}，請跑 python3 setup.py")
    return val


def delete(key: str) -> bool:
    if _SYS == "Darwin":
        return _mac(["delete-generic-password", "-s", SERVICE, "-a", key]).returncode == 0
    try:
        import keyring
        keyring.delete_password(SERVICE, key)
        return True
    except Exception:
        return False


if __name__ == "__main__":
    import sys
    if len(sys.argv) < 2:
        print("用法：secrets_store.py get|put|delete <key> [value]")
        sys.exit(1)
    cmd, key = sys.argv[1], sys.argv[2]
    if cmd == "get":
        v = get(key)
        print("（有存，不顯示內容）" if v else "（沒有）")
    elif cmd == "put":
        put(key, sys.argv[3]); print("已存入鑰匙圈")
    elif cmd == "delete":
        print("已刪除" if delete(key) else "找不到")
