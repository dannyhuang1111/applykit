#!/usr/bin/env python3
"""scheduler.py 與 install.sh schedule 派送的離線測試。

一律不註冊真實系統排程、不碰真實 ~/.applykit 或 ~/Library/LaunchAgents、
不執行真實 scan 投遞。所有系統指令皆以 mock runner 攔截驗證。
"""

from __future__ import annotations

import os
import plistlib
import re
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import scheduler  # noqa: E402

_REAL_SUBPROCESS_RUN = subprocess.run


class FakeRunner:
    """記錄並模擬系統排程指令呼叫（絕不碰真實系統排程）。"""

    def __init__(self, handler=None):
        self.calls: list[dict] = []
        self._handler = handler

    def __call__(self, cmd, **kwargs):
        cmd_list = list(cmd)
        self.calls.append({"cmd": cmd_list, "kwargs": kwargs})
        if self._handler is not None:
            res = self._handler(cmd_list, kwargs)
            if res is not None:
                return res
        return subprocess.CompletedProcess(cmd_list, 0, stdout="", stderr="")


@pytest.fixture(autouse=True)
def isolated_env(tmp_path, monkeypatch):
    """強制所有測試隔離在 tmp_path，絕不碰真實家目錄或執行真實系統排程指令。"""
    home_dir = tmp_path / "home"
    home_dir.mkdir(parents=True, exist_ok=True)
    ak_dir = tmp_path / "applykit_data"
    ak_dir.mkdir(parents=True, exist_ok=True)
    xdg_dir = home_dir / ".config"

    monkeypatch.setenv("HOME", str(home_dir))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg_dir))
    monkeypatch.setenv("APPLYKIT_DIR", str(ak_dir))
    monkeypatch.setenv("APPLYKIT_PROFILE", str(ak_dir / "profile.yaml"))
    monkeypatch.setenv("APPLYKIT_LAUNCH_AGENTS_DIR", str(home_dir / "Library" / "LaunchAgents"))
    monkeypatch.setenv("APPLYKIT_SYSTEMD_DIR", str(xdg_dir / "systemd" / "user"))

    def forbid_real_subprocess(*args, **kwargs):
        raise AssertionError(f"測試未攔截 subprocess.run：{args} {kwargs}")

    monkeypatch.setattr(subprocess, "run", forbid_real_subprocess)
    return {
        "tmp_path": tmp_path,
        "home_dir": home_dir,
        "applykit_dir": ak_dir,
        "launch_agents_dir": home_dir / "Library" / "LaunchAgents",
        "systemd_dir": xdg_dir / "systemd" / "user",
    }


# ── CLI 與時間驗證 ──────────────────────────────────────────────────

def test_cli_help_without_profile(capsys):
    with pytest.raises(SystemExit) as exc:
        scheduler.main(["--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "add" in out
    assert "list" in out
    assert "remove" in out
    assert "status" in out


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("00:00", (0, 0, "00:00")),
        ("09:00", (9, 0, "09:00")),
        ("9:05", (9, 5, "09:05")),
        ("23:59", (23, 59, "23:59")),
    ],
)
def test_parse_time_valid(raw, expected):
    assert scheduler.parse_time(raw) == expected


@pytest.mark.parametrize("bad", ["25:00", "24:00", "12:60", "abc", "9:5", "-1:00", ""])
def test_parse_time_invalid(bad, capsys):
    with pytest.raises(ValueError):
        scheduler.parse_time(bad)
    rc = scheduler.main(["add", "--at", bad])
    assert rc != 0
    err = capsys.readouterr().err
    assert "無效" in err or "超出範圍" in err


def test_backend_flag_before_or_after_subcommand(isolated_env, monkeypatch):
    runner = FakeRunner()
    monkeypatch.setattr(subprocess, "run", runner)
    monkeypatch.setattr(scheduler.platform, "system", lambda: "Darwin")

    assert scheduler.main(["--backend", "launchd", "add", "--at", "09:00"]) == 0
    assert scheduler.main(["add", "--at", "10:30", "--backend", "launchd"]) == 0

    meta = scheduler.load_schedule(isolated_env["applykit_dir"])
    assert meta["time"] == "10:30"
    assert meta["backend"] == "launchd"


# ── 安全規則：預設 dry-run 與 --i-know-this-submits 警告 ────────────

def test_default_add_enforces_dry_run(isolated_env, monkeypatch, capsys):
    runner = FakeRunner()
    monkeypatch.setattr(subprocess, "run", runner)
    monkeypatch.setattr(scheduler.platform, "system", lambda: "Darwin")

    rc = scheduler.main(["add", "--at", "09:00"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "dry-run" in out
    assert "會在你不在電腦前的時候自動送出申請" not in out

    meta = scheduler.load_schedule(isolated_env["applykit_dir"])
    assert meta["dry_run"] is True
    assert meta["mode"] == "dry-run"
    assert meta["command"][-1] == "--dry-run"
    assert any("scan.py" in part for part in meta["command"])


def test_explicit_dry_run_flag_keeps_dry_run(isolated_env, monkeypatch):
    runner = FakeRunner()
    monkeypatch.setattr(subprocess, "run", runner)
    monkeypatch.setattr(scheduler.platform, "system", lambda: "Darwin")

    rc = scheduler.main(["add", "--at", "09:00", "--dry-run"])
    assert rc == 0
    meta = scheduler.load_schedule(isolated_env["applykit_dir"])
    assert meta["dry_run"] is True
    assert "--dry-run" in meta["command"]


def test_live_submit_requires_flag_and_prints_warning(isolated_env, monkeypatch, capsys):
    runner = FakeRunner()
    monkeypatch.setattr(subprocess, "run", runner)
    monkeypatch.setattr(scheduler.platform, "system", lambda: "Darwin")

    rc = scheduler.main(["add", "--at", "09:15", "--i-know-this-submits"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "警告" in out
    assert "會在你不在電腦前的時候自動送出申請" in out

    meta = scheduler.load_schedule(isolated_env["applykit_dir"])
    assert meta["dry_run"] is False
    assert meta["mode"] == "live"
    assert "--dry-run" not in meta["command"]

    plist_path = isolated_env["launch_agents_dir"] / f"{scheduler.DEFAULT_LABEL}.plist"
    plist_obj = plistlib.loads(plist_path.read_bytes())
    assert "--dry-run" not in plist_obj["ProgramArguments"]


# ── macOS launchd 後端 ───────────────────────────────────────────────

def test_macos_launchd_plist_and_lifecycle(isolated_env, monkeypatch, capsys):
    runner = FakeRunner()
    monkeypatch.setattr(subprocess, "run", runner)
    monkeypatch.setattr(scheduler.platform, "system", lambda: "Darwin")

    # 建一個假的 venv python 來驗證優先使用 venv
    venv_py = isolated_env["applykit_dir"] / "venv" / "bin" / "python"
    venv_py.parent.mkdir(parents=True, exist_ok=True)
    venv_py.write_text("#!/bin/sh\n", encoding="utf-8")

    rc = scheduler.main(["add", "--at", "08:45"])
    assert rc == 0

    plist_path = isolated_env["launch_agents_dir"] / f"{scheduler.DEFAULT_LABEL}.plist"
    assert plist_path.is_file()
    plist_obj = plistlib.loads(plist_path.read_bytes())

    assert plist_obj["Label"] == scheduler.DEFAULT_LABEL
    assert plist_obj["ProgramArguments"] == [str(venv_py), str(scheduler.SCAN_PY), "--dry-run"]
    assert plist_obj["StartCalendarInterval"] == {"Hour": 8, "Minute": 45}
    assert plist_obj["RunAtLoad"] is False
    assert plist_obj["StandardOutPath"] == str(isolated_env["applykit_dir"] / "logs" / "schedule.log")
    assert plist_obj["StandardErrorPath"] == str(isolated_env["applykit_dir"] / "logs" / "schedule.log")
    assert plist_obj["EnvironmentVariables"]["APPLYKIT_DIR"] == str(isolated_env["applykit_dir"])

    # 確認呼叫了 launchctl 載入
    launchctl_cmds = [c["cmd"] for c in runner.calls if c["cmd"][0] == "launchctl"]
    assert any(cmd[1] in ("bootstrap", "load") and str(plist_path) in cmd for cmd in launchctl_cmds)

    # list 應顯示時間、dry-run、launchd 與啟用狀態
    capsys.readouterr()
    assert scheduler.main(["list"]) == 0
    list_out = capsys.readouterr().out
    assert "08:45" in list_out
    assert "dry-run" in list_out
    assert "launchd" in list_out
    assert "已啟用" in list_out

    # remove 應卸載並刪除 plist 與 schedule.json
    runner.calls.clear()
    assert scheduler.main(["remove"]) == 0
    rm_out = capsys.readouterr().out
    assert "已移除" in rm_out
    assert not plist_path.exists()
    assert not (isolated_env["applykit_dir"] / "schedule.json").exists()
    rm_cmds = [c["cmd"] for c in runner.calls if c["cmd"][0] == "launchctl"]
    assert any(cmd[1] in ("bootout", "unload") and str(plist_path) in cmd for cmd in rm_cmds)


# ── Windows Task Scheduler 後端 ─────────────────────────────────────

def test_windows_schtasks_and_xml_dry_run_and_live(isolated_env, monkeypatch, capsys):
    runner = FakeRunner()
    monkeypatch.setattr(subprocess, "run", runner)
    monkeypatch.setattr(scheduler.platform, "system", lambda: "Windows")
    monkeypatch.setattr(scheduler.shutil, "which", lambda name: "C:\\Windows\\System32\\schtasks.exe" if name == "schtasks" else None)

    win_venv_py = isolated_env["applykit_dir"] / "venv" / "Scripts" / "python.exe"
    win_venv_py.parent.mkdir(parents=True, exist_ok=True)
    win_venv_py.write_text("", encoding="utf-8")

    # 預設 dry-run
    assert scheduler.main(["add", "--at", "07:30"]) == 0
    out = capsys.readouterr().out
    assert "windows" in out
    assert "schtasks" in out

    xml_path = isolated_env["applykit_dir"] / "applykit-scan.xml"
    assert xml_path.is_file()
    xml_text = xml_path.read_text(encoding="utf-8")
    root = ET.fromstring(xml_text)
    ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
    assert root.findtext(".//t:StartBoundary", namespaces=ns) == "2026-01-01T07:30:00"
    assert root.findtext(".//t:Command", namespaces=ns) == str(win_venv_py)
    args_text = root.findtext(".//t:Arguments", namespaces=ns)
    assert "scan.py" in args_text
    assert "--dry-run" in args_text

    create_calls = [c["cmd"] for c in runner.calls if c["cmd"][0] == "schtasks" and "/Create" in c["cmd"]]
    assert len(create_calls) == 1
    assert "/TN" in create_calls[0]
    assert scheduler.DEFAULT_TASK_NAME in create_calls[0]

    # Live 模式：XML 與 schtasks 指令都不含 --dry-run
    runner.calls.clear()
    assert scheduler.main(["add", "--at", "07:30", "--i-know-this-submits"]) == 0
    live_out = capsys.readouterr().out
    assert "會在你不在電腦前的時候自動送出申請" in live_out
    live_xml = xml_path.read_text(encoding="utf-8")
    assert "--dry-run" not in live_xml
    live_root = ET.fromstring(live_xml)
    live_args = live_root.findtext(".//t:Arguments", namespaces=ns)
    assert "scan.py" in live_args
    assert "--dry-run" not in live_args

    meta = scheduler.load_schedule(isolated_env["applykit_dir"])
    assert "--dry-run" not in " ".join(meta["schtasks_command"])

    # remove 呼叫 schtasks /Delete 並清理 XML
    runner.calls.clear()
    assert scheduler.main(["remove"]) == 0
    assert any(c["cmd"][:3] == ["schtasks", "/Delete", "/TN"] for c in runner.calls)
    assert not xml_path.exists()


# ── Linux systemd user timer 與 crontab 自動退回 ────────────────────

def test_linux_systemd_user_timer_install_and_remove(isolated_env, monkeypatch):
    runner = FakeRunner()
    monkeypatch.setattr(subprocess, "run", runner)
    monkeypatch.setattr(scheduler.platform, "system", lambda: "Linux")
    monkeypatch.setattr(scheduler.shutil, "which", lambda name: f"/usr/bin/{name}" if name in ("systemctl", "crontab") else None)

    assert scheduler.main(["add", "--at", "10:15"]) == 0

    service_path = isolated_env["systemd_dir"] / f"{scheduler.DEFAULT_UNIT}.service"
    timer_path = isolated_env["systemd_dir"] / f"{scheduler.DEFAULT_UNIT}.timer"
    assert service_path.is_file()
    assert timer_path.is_file()

    service_text = service_path.read_text(encoding="utf-8")
    timer_text = timer_path.read_text(encoding="utf-8")
    assert "scan.py --dry-run" in service_text
    assert f"APPLYKIT_DIR={isolated_env['applykit_dir']}" in service_text
    assert "OnCalendar=*-*-* 10:15:00" in timer_text
    assert "Persistent=true" in timer_text

    cmds = [c["cmd"] for c in runner.calls]
    assert ["systemctl", "--user", "daemon-reload"] in cmds
    assert ["systemctl", "--user", "enable", "--now", f"{scheduler.DEFAULT_UNIT}.timer"] in cmds

    # remove 停用 timer 並刪除單元檔
    runner.calls.clear()
    assert scheduler.main(["remove"]) == 0
    rm_cmds = [c["cmd"] for c in runner.calls]
    assert ["systemctl", "--user", "disable", "--now", f"{scheduler.DEFAULT_UNIT}.timer"] in rm_cmds
    assert ["systemctl", "--user", "daemon-reload"] in rm_cmds
    assert not service_path.exists()
    assert not timer_path.exists()


def test_linux_falls_back_to_crontab_and_preserves_existing_entries(isolated_env, monkeypatch, capsys):
    crontab_store = {
        "text": "MAILTO=ops@example.com\n0 2 * * * /usr/local/bin/backup.sh\n"
    }

    def cron_handler(cmd, kwargs):
        if cmd[:2] == ["systemctl", "--user"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="Failed to connect to bus: No medium found")
        if cmd == ["crontab", "-l"]:
            if crontab_store["text"] is None:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="no crontab for user")
            return subprocess.CompletedProcess(cmd, 0, stdout=crontab_store["text"], stderr="")
        if cmd == ["crontab", "-"]:
            crontab_store["text"] = kwargs.get("input", "")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd == ["crontab", "-r"]:
            crontab_store["text"] = None
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    runner = FakeRunner(cron_handler)
    monkeypatch.setattr(subprocess, "run", runner)
    monkeypatch.setattr(scheduler.platform, "system", lambda: "Linux")
    monkeypatch.setattr(scheduler.shutil, "which", lambda name: f"/usr/bin/{name}" if name in ("systemctl", "crontab") else None)

    assert scheduler.main(["add", "--at", "06:30"]) == 0
    out = capsys.readouterr().out
    assert "crontab" in out

    # 保留原有 crontab 行，並加入 # applykit-schedule 行
    lines = crontab_store["text"].splitlines()
    assert "MAILTO=ops@example.com" in lines
    assert "0 2 * * * /usr/local/bin/backup.sh" in lines
    ak_lines = [ln for ln in lines if scheduler.CRON_TAG in ln]
    assert len(ak_lines) == 1
    assert ak_lines[0].startswith("30 6 * * * ")
    assert "scan.py --dry-run" in ak_lines[0]

    # 重複 add 應取代而非重複產生
    assert scheduler.main(["add", "--at", "07:45"]) == 0
    lines2 = crontab_store["text"].splitlines()
    ak_lines2 = [ln for ln in lines2 if scheduler.CRON_TAG in ln]
    assert len(ak_lines2) == 1
    assert ak_lines2[0].startswith("45 7 * * * ")

    # list 應識別 crontab 已啟用
    capsys.readouterr()
    assert scheduler.main(["list"]) == 0
    list_out = capsys.readouterr().out
    assert "07:45" in list_out
    assert "crontab" in list_out
    assert "已啟用" in list_out

    # remove 只移除 applykit 那行，不覆蓋其他行
    assert scheduler.main(["remove"]) == 0
    remaining = crontab_store["text"].splitlines()
    assert remaining == [
        "MAILTO=ops@example.com",
        "0 2 * * * /usr/local/bin/backup.sh",
    ]


def test_linux_crontab_handles_empty_crontab_cleanly(isolated_env, monkeypatch):
    crontab_store = {"text": None}

    def cron_handler(cmd, kwargs):
        if cmd == ["crontab", "-l"]:
            if crontab_store["text"] is None:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="no crontab for tester")
            return subprocess.CompletedProcess(cmd, 0, stdout=crontab_store["text"], stderr="")
        if cmd == ["crontab", "-"]:
            crontab_store["text"] = kwargs.get("input", "")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd == ["crontab", "-r"]:
            crontab_store["text"] = None
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    runner = FakeRunner(cron_handler)
    monkeypatch.setattr(subprocess, "run", runner)
    monkeypatch.setattr(scheduler.platform, "system", lambda: "Linux")
    # 模擬找不到 systemctl（只有 crontab）
    monkeypatch.setattr(scheduler.shutil, "which", lambda name: "/usr/bin/crontab" if name == "crontab" else None)

    assert scheduler.main(["add", "--at", "11:00"]) == 0
    assert scheduler.CRON_TAG in crontab_store["text"]
    assert scheduler.main(["remove"]) == 0
    assert crontab_store["text"] is None


# ── 未知／不支援平台退回手動說明 ────────────────────────────────────

def test_unknown_platform_prints_manual_instructions(isolated_env, monkeypatch, capsys):
    monkeypatch.setattr(scheduler.platform, "system", lambda: "FreeBSD")
    monkeypatch.setattr(scheduler.shutil, "which", lambda _: None)

    rc = scheduler.main(["add", "--at", "09:00"])
    assert rc == 1
    out = capsys.readouterr().out
    assert "FreeBSD" in out
    assert "無法自動" in out
    assert "scan.py --dry-run" in out
    assert "0 9 * * *" in out

    # live 模式手冊也應正確省略 --dry-run 並印警告
    rc_live = scheduler.main(["add", "--at", "09:00", "--i-know-this-submits"])
    assert rc_live == 1
    out_live = capsys.readouterr().out
    assert "會在你不在電腦前的時候自動送出申請" in out_live
    assert "scan.py --dry-run" not in out_live
    assert "scan.py" in out_live


# ── status：下次執行時間與上次執行結果 ─────────────────────────────

def test_compute_next_run_today_and_tomorrow():
    tz = timezone.utc
    morning = datetime(2026, 12, 6, 8, 30, 0, tzinfo=tz)
    assert scheduler.compute_next_run(9, 0, now=morning) == datetime(2026, 12, 6, 9, 0, 0, tzinfo=tz)

    exact = datetime(2026, 12, 6, 9, 0, 0, tzinfo=tz)
    assert scheduler.compute_next_run(9, 0, now=exact) == datetime(2026, 12, 7, 9, 0, 0, tzinfo=tz)

    evening = datetime(2026, 12, 6, 19, 15, 0, tzinfo=tz)
    assert scheduler.compute_next_run(9, 0, now=evening) == datetime(2026, 12, 7, 9, 0, 0, tzinfo=tz)


def test_status_reports_never_run_and_last_run_results(isolated_env, monkeypatch, capsys):
    runner = FakeRunner()
    monkeypatch.setattr(subprocess, "run", runner)
    monkeypatch.setattr(scheduler.platform, "system", lambda: "Darwin")

    # 尚未設定時
    assert scheduler.main(["status"]) == 0
    empty_out = capsys.readouterr().out
    assert "尚未設定排程" in empty_out
    assert "尚未執行過" in empty_out

    # 設定後但尚未執行過
    assert scheduler.main(["add", "--at", "09:00"]) == 0
    capsys.readouterr()
    assert scheduler.main(["status"]) == 0
    never_out = capsys.readouterr().out
    assert "launchd" in never_out
    assert "dry-run" in never_out
    assert "09:00" in never_out
    assert "尚未執行過" in never_out

    # 透過 run_scheduled_scan 模擬一次成功執行
    def scan_ok_handler(cmd, kwargs):
        return subprocess.CompletedProcess(cmd, 0, stdout="[DRY RUN] 預計處理: 3 筆\n", stderr="")

    scan_runner = FakeRunner(scan_ok_handler)
    monkeypatch.setattr(subprocess, "run", scan_runner)
    assert scheduler.main(["run"]) == 0
    capsys.readouterr()

    monkeypatch.setattr(subprocess, "run", runner)
    assert scheduler.main(["status"]) == 0
    ok_out = capsys.readouterr().out
    assert "成功" in ok_out
    assert "exit=0" in ok_out
    assert "預計處理: 3 筆" in ok_out

    # 模擬一次失敗執行
    def scan_fail_handler(cmd, kwargs):
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="[設定尚未就緒] 找不到 profile.yaml\n")

    monkeypatch.setattr(subprocess, "run", FakeRunner(scan_fail_handler))
    assert scheduler.main(["run"]) == 1
    capsys.readouterr()

    monkeypatch.setattr(subprocess, "run", runner)
    assert scheduler.main(["status"]) == 0
    fail_out = capsys.readouterr().out
    assert "失敗" in fail_out
    assert "exit=1" in fail_out
    assert "找不到 profile.yaml" in fail_out


def test_status_reads_schedule_log_when_newer_than_status_file(isolated_env, monkeypatch, capsys):
    runner = FakeRunner()
    monkeypatch.setattr(subprocess, "run", runner)
    monkeypatch.setattr(scheduler.platform, "system", lambda: "Darwin")

    assert scheduler.main(["add", "--at", "09:00"]) == 0
    ak_dir = isolated_env["applykit_dir"]
    scheduler.record_run_result(ak_dir, exit_code=0, mode="dry-run", summary="舊紀錄")

    log_file = scheduler.get_log_path(ak_dir)
    log_file.parent.mkdir(parents=True, exist_ok=True)
    log_file.write_text("[DRY RUN] 最新掃描完成，找到 2 筆職缺\n", encoding="utf-8")

    # 讓 schedule.log 的 mtime 比 schedule_status.json 新超過 2 秒（模擬背景 launchd 直接寫 log）
    st_mtime = scheduler.status_file_path(ak_dir).stat().st_mtime
    os.utime(log_file, (st_mtime + 10, st_mtime + 10))
    assert time.time() > 0  # sanity

    capsys.readouterr()
    assert scheduler.main(["status"]) == 0
    out = capsys.readouterr().out
    assert "最新掃描完成" in out


# ── install.sh 啟動器檢查 ────────────────────────────────────────────

def test_install_sh_launcher_dispatches_schedule_and_documents_usage(tmp_path):
    install_text = (REPO_ROOT / "install.sh").read_text(encoding="utf-8")
    assert 'schedule) exec "\\$VPY" "\\$DIR/scheduler.py" "\\$@" ;;' in install_text
    assert "schedule add --at HH:MM" in install_text
    assert "schedule list" in install_text
    assert "schedule remove" in install_text
    assert "schedule status" in install_text

    # 擷取 install.sh 中的 LAUNCHER heredoc 區段並實際產生啟動器腳本測試派送
    match = re.search(
        r'cat > "\$DIR/applykit" <<LAUNCHER\n(.*?)\nLAUNCHER',
        install_text,
        flags=re.DOTALL,
    )
    assert match is not None, "install.sh 缺少 LAUNCHER heredoc"

    fake_dir = tmp_path / "repo_copy"
    fake_dir.mkdir()
    (fake_dir / "scheduler.py").write_text(
        (REPO_ROOT / "scheduler.py").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    fake_venv = tmp_path / "venv"
    fake_vpy = fake_venv / "bin" / "python"
    fake_vpy.parent.mkdir(parents=True)
    fake_vpy.symlink_to(sys.executable)

    snippet = (
        f'DIR="{fake_dir}"\n'
        f'VENV="{fake_venv}"\n'
        'cat > "$DIR/applykit" <<LAUNCHER\n'
        f"{match.group(1)}\n"
        'LAUNCHER\n'
        'chmod +x "$DIR/applykit"\n'
    )
    gen_res = _REAL_SUBPROCESS_RUN(
        ["/bin/bash", "-eu"],
        input=snippet,
        capture_output=True,
        text=True,
        check=True,
    )
    assert gen_res.returncode == 0

    launcher_path = fake_dir / "applykit"
    launcher_body = launcher_path.read_text(encoding="utf-8")
    assert 'schedule) exec "$VPY" "$DIR/scheduler.py" "$@" ;;' in launcher_body
    assert f'VPY="{fake_venv}/bin/python"' in launcher_body

    help_res = _REAL_SUBPROCESS_RUN(
        [str(launcher_path), "help"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "schedule add --at HH:MM" in help_res.stdout
    assert "schedule list" in help_res.stdout
    assert "schedule remove" in help_res.stdout
    assert "schedule status" in help_res.stdout

    sched_help = _REAL_SUBPROCESS_RUN(
        [str(launcher_path), "schedule", "--help"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "applykit" in sched_help.stdout
    assert "--backend" in sched_help.stdout


def test_linux_systemd_enable_failure_falls_back_to_crontab(isolated_env, monkeypatch, capsys):
    crontab_store = {"text": ""}

    def handler(cmd, kwargs):
        if cmd == ["systemctl", "--user", "show-environment"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd == ["systemctl", "--user", "daemon-reload"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[:3] == ["systemctl", "--user", "enable"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="Unit failed to enable")
        if cmd == ["crontab", "-l"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=crontab_store["text"], stderr="")
        if cmd == ["crontab", "-"]:
            crontab_store["text"] = kwargs.get("input", "")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", FakeRunner(handler))
    monkeypatch.setattr(scheduler.platform, "system", lambda: "Linux")
    monkeypatch.setattr(scheduler.shutil, "which", lambda name: f"/usr/bin/{name}" if name in ("systemctl", "crontab") else None)

    assert scheduler.main(["add", "--at", "09:45"]) == 0
    out = capsys.readouterr().out
    assert "自動退回 crontab" in out
    assert scheduler.CRON_TAG in crontab_store["text"]
    assert not (isolated_env["systemd_dir"] / f"{scheduler.DEFAULT_UNIT}.timer").exists()
    assert not (isolated_env["systemd_dir"] / f"{scheduler.DEFAULT_UNIT}.service").exists()


def test_linux_without_systemd_or_crontab_prints_manual(isolated_env, monkeypatch, capsys):
    monkeypatch.setattr(scheduler.platform, "system", lambda: "Linux")
    monkeypatch.setattr(scheduler.shutil, "which", lambda _: None)

    assert scheduler.main(["add", "--at", "09:00"]) == 1
    out = capsys.readouterr().out
    assert "systemd --user" in out
    assert "crontab" in out
    assert "scan.py --dry-run" in out


def test_windows_backend_renders_offline_when_not_on_windows(isolated_env, monkeypatch, capsys):
    monkeypatch.setattr(scheduler.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(scheduler.shutil, "which", lambda _: None)

    assert scheduler.main(["add", "--at", "08:00", "--backend", "windows"]) == 0
    out = capsys.readouterr().out
    assert "目前不在 Windows 上執行" in out
    assert "schtasks 指令" in out
    assert (isolated_env["applykit_dir"] / "applykit-scan.xml").is_file()


def test_status_uses_launchd_last_exit_status_with_schedule_log(isolated_env, monkeypatch, capsys):
    def handler(cmd, kwargs):
        if cmd[:2] == ["launchctl", "list"]:
            return subprocess.CompletedProcess(cmd, 0, stdout='{\n  "LastExitStatus" = 1;\n};\n', stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", FakeRunner(handler))
    monkeypatch.setattr(scheduler.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(scheduler.shutil, "which", lambda name: "/bin/launchctl" if name == "launchctl" else None)

    assert scheduler.main(["add", "--at", "09:00"]) == 0
    log_file = scheduler.get_log_path(isolated_env["applykit_dir"])
    log_file.parent.mkdir(parents=True, exist_ok=True)
    log_file.write_text("scan crashed unexpectedly\n", encoding="utf-8")

    capsys.readouterr()
    assert scheduler.main(["status"]) == 0
    out = capsys.readouterr().out
    assert "失敗" in out
    assert "exit=1" in out


def test_switching_backend_cleans_previous_artifacts(isolated_env, monkeypatch):
    crontab_store = {"text": ""}

    def handler(cmd, kwargs):
        if cmd == ["crontab", "-l"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=crontab_store["text"], stderr="")
        if cmd == ["crontab", "-"]:
            crontab_store["text"] = kwargs.get("input", "")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd == ["crontab", "-r"]:
            crontab_store["text"] = ""
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", FakeRunner(handler))
    monkeypatch.setattr(scheduler.platform, "system", lambda: "Linux")
    monkeypatch.setattr(scheduler.shutil, "which", lambda name: f"/usr/bin/{name}" if name in ("systemctl", "crontab") else None)

    assert scheduler.main(["add", "--at", "09:00", "--backend", "systemd"]) == 0
    timer_path = isolated_env["systemd_dir"] / f"{scheduler.DEFAULT_UNIT}.timer"
    service_path = isolated_env["systemd_dir"] / f"{scheduler.DEFAULT_UNIT}.service"
    assert timer_path.exists()
    assert service_path.exists()

    assert scheduler.main(["add", "--at", "10:00", "--backend", "crontab"]) == 0
    assert not timer_path.exists()
    assert not service_path.exists()
    assert scheduler.CRON_TAG in crontab_store["text"]
