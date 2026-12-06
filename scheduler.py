#!/usr/bin/env python3
"""applykit 跨平台每日排程工具。

支援：
  - macOS launchd（~/Library/LaunchAgents/com.applykit.scan.plist）
  - Windows 工作排程器（schtasks 指令 + Task Scheduler XML）
  - Linux systemd --user timer（不可用時自動退回 crontab）
  - 無法自動偵測或未支援的平台：顯示明確的手動設定說明

安全預設：
  排程預設執行 `scan.py --dry-run`（僅巡查評分、不送出申請）。
  只有在明確加上 `--i-know-this-submits` 時，才會設定為實際投遞模式。
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable
from xml.sax.saxutils import escape as xml_escape

BASE_DIR = Path(__file__).resolve().parent
SCAN_PY = BASE_DIR / "scan.py"
SCHEDULER_PY = Path(__file__).resolve()

DEFAULT_LABEL = "com.applykit.scan"
DEFAULT_UNIT = "applykit-scan"
DEFAULT_TASK_NAME = "ApplykitScan"
CRON_TAG = "# applykit-schedule"

BACKEND_ALIASES = {
    "auto": "auto",
    "launchd": "launchd",
    "macos": "launchd",
    "darwin": "launchd",
    "windows": "windows",
    "win": "windows",
    "schtasks": "windows",
    "systemd": "systemd",
    "crontab": "crontab",
    "cron": "crontab",
    "manual": "manual",
}

LIVE_SUBMIT_WARNING = """
====================================================================
⚠️  警告：已啟用全自動送出模式（--i-know-this-submits）
====================================================================
這個排程執行時不會帶 --dry-run，會在你不在電腦前的時候自動送出申請！
  • 送出去的申請收不回來，工具也可能投錯職缺，或對開放式問答給出平庸答案。
  • 建議先用預設的 dry-run 模式（不加 --i-know-this-submits）跑幾天，
    確認它挑的職缺你都認得之後，再啟用自動送出。
====================================================================
""".strip()


def get_applykit_dir(applykit_dir: Path | str | None = None) -> Path:
    """取得 applykit 資料目錄，優先權：參數 > APPLYKIT_DIR 環境變數 > ~/.applykit。"""
    if applykit_dir is not None:
        return Path(applykit_dir).expanduser()
    env_dir = os.environ.get("APPLYKIT_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    return Path.home() / ".applykit"


def get_home_dir(home_dir: Path | str | None = None) -> Path:
    if home_dir is not None:
        return Path(home_dir).expanduser()
    return Path.home()


def get_launch_agents_dir(
    home_dir: Path | str | None = None,
    launch_agents_dir: Path | str | None = None,
) -> Path:
    if launch_agents_dir is not None:
        return Path(launch_agents_dir).expanduser()
    env_dir = os.environ.get("APPLYKIT_LAUNCH_AGENTS_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    return get_home_dir(home_dir) / "Library" / "LaunchAgents"


def get_systemd_user_dir(
    home_dir: Path | str | None = None,
    systemd_dir: Path | str | None = None,
) -> Path:
    if systemd_dir is not None:
        return Path(systemd_dir).expanduser()
    env_dir = os.environ.get("APPLYKIT_SYSTEMD_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else (get_home_dir(home_dir) / ".config")
    return base / "systemd" / "user"


def schedule_file_path(applykit_dir: Path) -> Path:
    return applykit_dir / "schedule.json"


def status_file_path(applykit_dir: Path) -> Path:
    return applykit_dir / "schedule_status.json"


def get_log_path(applykit_dir: Path) -> Path:
    return applykit_dir / "logs" / "schedule.log"


def parse_time(value: str) -> tuple[int, int, str]:
    """驗證 HH:MM（00:00–23:59），回傳 (hour, minute, 'HH:MM')。"""
    raw = (value or "").strip()
    match = re.fullmatch(r"(\d{1,2}):(\d{2})", raw)
    if not match:
        raise ValueError(f"無效的時間格式：{value!r}（請使用 HH:MM，例如 09:00）")
    hour = int(match.group(1))
    minute = int(match.group(2))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"時間超出範圍：{value!r}（小時須為 00–23，分鐘須為 00–59）")
    return hour, minute, f"{hour:02d}:{minute:02d}"


def compute_next_run(hour: int, minute: int, now: datetime | None = None) -> datetime:
    """計算下一次排程執行時間（當地時區）。"""
    cur = now if now is not None else datetime.now().astimezone()
    candidate = cur.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate <= cur:
        candidate += timedelta(days=1)
    return candidate


def _format_duration_delta(delta: timedelta) -> str:
    total_mins = max(0, int(delta.total_seconds() // 60))
    hours, mins = divmod(total_mins, 60)
    if hours and mins:
        return f"約 {hours} 小時 {mins} 分後"
    if hours:
        return f"約 {hours} 小時後"
    return f"約 {mins} 分鐘後"


def normalize_backend(backend: str | None) -> str:
    raw = (backend or "auto").strip().lower()
    if raw not in BACKEND_ALIASES:
        valid = ", ".join(sorted({"auto", "launchd", "windows", "systemd", "crontab", "manual"}))
        raise ValueError(f"不支援的排程後端：{backend!r}（可用：{valid}）")
    return BACKEND_ALIASES[raw]


def resolve_python_executable(
    applykit_dir: Path,
    target_platform: str | None = None,
) -> str:
    """優先使用 applykit 獨立虛擬環境內的 Python，找不到再退回目前解譯器。"""
    sysname = (target_platform or platform.system()).strip()
    if sysname == "Windows":
        win_venv_py = applykit_dir / "venv" / "Scripts" / "python.exe"
        if win_venv_py.exists():
            return str(win_venv_py)
        if platform.system() == "Windows":
            return sys.executable
        return str(win_venv_py)
    posix_venv_py = applykit_dir / "venv" / "bin" / "python"
    if posix_venv_py.exists():
        return str(posix_venv_py)
    return sys.executable


def build_scan_command(python_exe: str, scan_py: Path, dry_run: bool) -> list[str]:
    cmd = [python_exe, str(scan_py)]
    if dry_run:
        cmd.append("--dry-run")
    return cmd


def _resolve_runner(
    runner: Callable[..., subprocess.CompletedProcess[str]] | None,
) -> Callable[..., subprocess.CompletedProcess[str]]:
    return runner if runner is not None else subprocess.run


def _resolve_which(
    which: Callable[[str], str | None] | None,
) -> Callable[[str], str | None]:
    return which if which is not None else shutil.which


def is_systemd_available(
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    which: Callable[[str], str | None] | None = None,
) -> tuple[bool, str]:
    """檢查 Linux user systemd 是否存在且可連線。"""
    run_fn = _resolve_runner(runner)
    which_fn = _resolve_which(which)
    if not which_fn("systemctl"):
        return False, "找不到 systemctl 指令"
    try:
        res = run_fn(
            ["systemctl", "--user", "show-environment"],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as exc:
        return False, str(exc)
    if res.returncode == 0:
        return True, ""
    detail = (res.stderr or res.stdout or f"exit {res.returncode}").strip()
    return False, detail


def is_crontab_available(
    which: Callable[[str], str | None] | None = None,
) -> bool:
    return bool(_resolve_which(which)("crontab"))


def detect_backend(
    backend: str = "auto",
    platform_name: str | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    which: Callable[[str], str | None] | None = None,
) -> tuple[str, str]:
    """決定使用的排程後端，回傳 (backend, reason)。"""
    run_fn = _resolve_runner(runner)
    which_fn = _resolve_which(which)
    norm = normalize_backend(backend)
    if norm != "auto":
        return norm, ""

    sysname = (platform_name if platform_name is not None else platform.system()).strip()
    if sysname == "Darwin":
        return "launchd", ""
    if sysname == "Windows":
        return "windows", ""
    if sysname == "Linux":
        sd_ok, sd_why = is_systemd_available(runner=run_fn, which=which_fn)
        if sd_ok:
            return "systemd", ""
        if is_crontab_available(which=which_fn):
            return "crontab", f"systemd --user 不可用（{sd_why}），自動退回 crontab"
        return "manual", f"Linux 上的 systemd --user（{sd_why}）與 crontab 皆不可用"
    return "manual", f"無法自動偵測或尚不支援此作業系統：{sysname or '未知'}"


# ── 各平台設定檔與指令產生器 ───────────────────────────────────────

def render_launchd_plist(
    *,
    label: str,
    cmd: list[str],
    hour: int,
    minute: int,
    workdir: Path,
    log_path: Path,
    applykit_dir: Path,
) -> bytes:
    """產生 macOS launchd plist XML 位元組。"""
    payload = {
        "Label": label,
        "ProgramArguments": list(cmd),
        "WorkingDirectory": str(workdir),
        "StartCalendarInterval": {"Hour": hour, "Minute": minute},
        "StandardOutPath": str(log_path),
        "StandardErrorPath": str(log_path),
        "RunAtLoad": False,
        "EnvironmentVariables": {
            "APPLYKIT_DIR": str(applykit_dir),
            "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
        },
    }
    return plistlib.dumps(payload, sort_keys=False)


def build_windows_schtasks_command(
    *,
    task_name: str,
    python_exe: str,
    scan_py: Path,
    dry_run: bool,
    time_str: str,
) -> list[str]:
    """產生 Windows schtasks /Create 指令參數清單。"""
    tr = f'"{python_exe}" "{scan_py}"' + (" --dry-run" if dry_run else "")
    return [
        "schtasks",
        "/Create",
        "/TN",
        task_name,
        "/TR",
        tr,
        "/SC",
        "DAILY",
        "/ST",
        time_str,
        "/F",
    ]


def build_windows_schtasks_xml_command(*, task_name: str, xml_path: Path) -> list[str]:
    """產生使用 XML 建立 Windows 排程工作的 schtasks 指令。"""
    return ["schtasks", "/Create", "/TN", task_name, "/XML", str(xml_path), "/F"]


def render_windows_task_xml(
    *,
    task_name: str,
    python_exe: str,
    scan_py: Path,
    dry_run: bool,
    hour: int,
    minute: int,
    workdir: Path,
) -> str:
    """產生 Windows Task Scheduler XML。"""
    mode_desc = "dry-run（僅巡查，不送出）" if dry_run else "自動送出模式"
    arguments = f'"{scan_py}" --dry-run' if dry_run else f'"{scan_py}"'
    boundary = f"2026-01-01T{hour:02d}:{minute:02d}:00"
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">\n'
        "  <RegistrationInfo>\n"
        f"    <Description>{xml_escape(f'applykit 每日職缺巡查排程（{task_name}：{mode_desc}）')}</Description>\n"
        "  </RegistrationInfo>\n"
        "  <Triggers>\n"
        "    <CalendarTrigger>\n"
        f"      <StartBoundary>{boundary}</StartBoundary>\n"
        "      <Enabled>true</Enabled>\n"
        "      <ScheduleByDay>\n"
        "        <DaysInterval>1</DaysInterval>\n"
        "      </ScheduleByDay>\n"
        "    </CalendarTrigger>\n"
        "  </Triggers>\n"
        "  <Principals>\n"
        '    <Principal id="Author">\n'
        "      <LogonType>InteractiveToken</LogonType>\n"
        "      <RunLevel>LeastPrivilege</RunLevel>\n"
        "    </Principal>\n"
        "  </Principals>\n"
        "  <Settings>\n"
        "    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>\n"
        "    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>\n"
        "    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>\n"
        "    <StartWhenAvailable>true</StartWhenAvailable>\n"
        "    <Enabled>true</Enabled>\n"
        "  </Settings>\n"
        '  <Actions Context="Author">\n'
        "    <Exec>\n"
        f"      <Command>{xml_escape(python_exe)}</Command>\n"
        f"      <Arguments>{xml_escape(arguments)}</Arguments>\n"
        f"      <WorkingDirectory>{xml_escape(str(workdir))}</WorkingDirectory>\n"
        "    </Exec>\n"
        "  </Actions>\n"
        "</Task>\n"
    )


def _systemd_quote(value: str) -> str:
    if any(ch.isspace() or ch in ('"', "'") for ch in value):
        escaped = value.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return value


def render_systemd_units(
    *,
    python_exe: str,
    scan_py: Path,
    dry_run: bool,
    hour: int,
    minute: int,
    workdir: Path,
    log_path: Path,
    applykit_dir: Path,
    unit_name: str = DEFAULT_UNIT,
) -> tuple[str, str]:
    """產生 systemd --user 的 .service 與 .timer 單元內容。"""
    mode_label = "dry-run" if dry_run else "自動送出"
    exec_parts = [_systemd_quote(python_exe), _systemd_quote(str(scan_py))]
    if dry_run:
        exec_parts.append("--dry-run")
    exec_start = " ".join(exec_parts)

    service_text = (
        "[Unit]\n"
        f"Description=applykit 每日職缺巡查 ({mode_label})\n"
        "After=network-online.target\n"
        "Wants=network-online.target\n\n"
        "[Service]\n"
        "Type=oneshot\n"
        f"WorkingDirectory={_systemd_quote(str(workdir))}\n"
        f"Environment={_systemd_quote(f'APPLYKIT_DIR={applykit_dir}')}\n"
        f"ExecStart={exec_start}\n"
        f"StandardOutput=append:{log_path}\n"
        f"StandardError=append:{log_path}\n"
    )

    timer_text = (
        "[Unit]\n"
        f"Description=applykit 每日職缺巡查定時器 ({hour:02d}:{minute:02d})\n\n"
        "[Timer]\n"
        f"OnCalendar=*-*-* {hour:02d}:{minute:02d}:00\n"
        "Persistent=true\n"
        f"Unit={unit_name}.service\n\n"
        "[Install]\n"
        "WantedBy=timers.target\n"
    )
    return service_text, timer_text


def render_crontab_line(
    *,
    python_exe: str,
    scan_py: Path,
    dry_run: bool,
    hour: int,
    minute: int,
    workdir: Path,
    log_path: Path,
    applykit_dir: Path,
) -> str:
    """產生附帶 `# applykit-schedule` 標記的 crontab 設定行。"""
    cmd = build_scan_command(python_exe, scan_py, dry_run=dry_run)
    cmd_str = " ".join(shlex.quote(part) for part in cmd)
    return (
        f"{minute} {hour} * * * "
        f"cd {shlex.quote(str(workdir))} && "
        f"APPLYKIT_DIR={shlex.quote(str(applykit_dir))} "
        f"{cmd_str} >> {shlex.quote(str(log_path))} 2>&1 "
        f"{CRON_TAG}"
    )


def render_manual_instructions(
    *,
    python_exe: str,
    scan_py: Path,
    dry_run: bool,
    hour: int,
    minute: int,
    workdir: Path,
    log_path: Path,
    applykit_dir: Path,
    reason: str = "",
) -> str:
    """當無法自動建立排程時，產生清楚的手動設定說明。"""
    mode_flag = " --dry-run" if dry_run else ""
    cmd_display = f"{python_exe} {scan_py}{mode_flag}"
    cron_line = render_crontab_line(
        python_exe=python_exe,
        scan_py=scan_py,
        dry_run=dry_run,
        hour=hour,
        minute=minute,
        workdir=workdir,
        log_path=log_path,
        applykit_dir=applykit_dir,
    )
    lines = []
    if reason:
        lines.append(f"無法自動設定排程：{reason}")
    else:
        lines.append("無法自動偵測或尚不支援目前的系統排程工具。")
    lines.extend([
        "",
        f"請在你的系統排程器設定每日 {hour:02d}:{minute:02d} 執行以下指令：",
        f"  工作目錄：{workdir}",
        f"  執行指令：{cmd_display}",
        f"  建議日誌：{log_path}",
        "",
        "常見手動方式：",
        "  1. 若系統有 cron（執行 `crontab -e` 加入這一行）：",
        f"     {cron_line}",
        "  2. 若為容器或無常駐排程器的環境，可由外部排程器定期呼叫：",
        f"     cd {workdir} && {cmd_display}",
    ])
    return "\n".join(lines)


# ── 中繼資料與執行紀錄讀寫 ───────────────────────────────────────

def load_schedule(applykit_dir: Path) -> dict[str, Any] | None:
    sf = schedule_file_path(applykit_dir)
    if not sf.exists():
        return None
    try:
        data = json.loads(sf.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def save_schedule(applykit_dir: Path, data: dict[str, Any]) -> Path:
    applykit_dir.mkdir(parents=True, exist_ok=True)
    sf = schedule_file_path(applykit_dir)
    sf.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return sf


def record_run_result(
    applykit_dir: Path,
    *,
    exit_code: int,
    mode: str,
    summary: str = "",
    run_at: str | None = None,
    log_path: Path | None = None,
) -> dict[str, Any]:
    """寫入最近一次排程執行結果至 schedule_status.json。"""
    applykit_dir.mkdir(parents=True, exist_ok=True)
    ts = run_at or datetime.now().astimezone().isoformat(timespec="seconds")
    payload = {
        "last_run_at": ts,
        "exit_code": int(exit_code),
        "status": "success" if int(exit_code) == 0 else "failed",
        "mode": mode,
        "summary": summary.strip(),
        "log_path": str(log_path or get_log_path(applykit_dir)),
    }
    status_file_path(applykit_dir).write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return payload


def _summarize_log_file(log_file: Path) -> dict[str, Any] | None:
    if not log_file.is_file():
        return None
    try:
        text = log_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        return None
    mtime = datetime.fromtimestamp(log_file.stat().st_mtime).astimezone().isoformat(timespec="seconds")
    tail = lines[-3:]
    joined = " | ".join(tail)
    has_error = any(tok in text for tok in ("Traceback", "[設定尚未就緒]", "ERROR", "失敗"))
    return {
        "last_run_at": mtime,
        "exit_code": None,
        "status": "failed" if has_error else "unknown",
        "mode": "dry-run" if "[DRY RUN]" in text else "unknown",
        "summary": joined[-240:],
        "log_path": str(log_file),
        "source": "log",
    }


def read_last_run(
    applykit_dir: Path,
    backend_exit_code: int | None = None,
) -> dict[str, Any] | None:
    """讀取最近一次執行結果；優先讀較新的 schedule_status.json 或 schedule.log。"""
    st_path = status_file_path(applykit_dir)
    status_data: dict[str, Any] | None = None
    if st_path.is_file():
        try:
            data = json.loads(st_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("last_run_at"):
                data.setdefault("source", "status")
                status_data = data
        except Exception:
            status_data = None

    for candidate in (get_log_path(applykit_dir), applykit_dir / "schedule.log"):
        info = _summarize_log_file(candidate)
        if info is not None:
            if status_data is not None:
                try:
                    if candidate.stat().st_mtime <= st_path.stat().st_mtime + 2.0:
                        return status_data
                except OSError:
                    return status_data
            if backend_exit_code is not None and info.get("exit_code") is None:
                info["exit_code"] = backend_exit_code
                info["status"] = "success" if backend_exit_code == 0 else "failed"
            return info
    return status_data


def run_scheduled_scan(
    *,
    dry_run: bool | None = None,
    applykit_dir: Path | str | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> int:
    """執行 scan.py、寫入 schedule.log 並更新 schedule_status.json。"""
    run_fn = _resolve_runner(runner)
    ak_dir = get_applykit_dir(applykit_dir)
    ak_dir.mkdir(parents=True, exist_ok=True)
    log_path = get_log_path(ak_dir)
    log_path.parent.mkdir(parents=True, exist_ok=True)

    if dry_run is None:
        existing = load_schedule(ak_dir)
        eff_dry_run = bool(existing.get("dry_run", True)) if existing else True
    else:
        eff_dry_run = bool(dry_run)

    py_exe = resolve_python_executable(ak_dir)
    cmd = build_scan_command(py_exe, SCAN_PY, dry_run=eff_dry_run)
    env = os.environ.copy()
    env["APPLYKIT_DIR"] = str(ak_dir)

    started_at = datetime.now().astimezone().isoformat(timespec="seconds")
    res = run_fn(
        cmd,
        cwd=str(BASE_DIR),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    out = res.stdout or ""
    err = res.stderr or ""
    combined = "\n".join(part for part in (out.strip(), err.strip()) if part).strip()

    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(f"=== [{started_at}] cmd={' '.join(cmd)} exit={res.returncode} ===\n")
        if combined:
            fh.write(combined + "\n")

    lines = [ln.strip() for ln in combined.splitlines() if ln.strip()]
    summary = lines[-1] if lines else f"exit={res.returncode}"
    record_run_result(
        ak_dir,
        exit_code=res.returncode,
        mode="dry-run" if eff_dry_run else "live",
        summary=summary,
        run_at=started_at,
        log_path=log_path,
    )
    if out:
        print(out, end="" if out.endswith("\n") else "\n")
    if err:
        print(err, end="" if err.endswith("\n") else "\n", file=sys.stderr)
    return int(res.returncode)


# ── 各後端安裝 / 移除 / 檢查實作 ───────────────────────────────────

def _unload_launchd(
    plist_path: Path,
    runner: Callable[..., subprocess.CompletedProcess[str]],
) -> None:
    if hasattr(os, "getuid"):
        uid = os.getuid()
        res = runner(
            ["launchctl", "bootout", f"gui/{uid}", str(plist_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode == 0:
            return
    runner(
        ["launchctl", "unload", str(plist_path)],
        capture_output=True,
        text=True,
        check=False,
    )


def _install_launchd(
    *,
    hour: int,
    minute: int,
    dry_run: bool,
    applykit_dir: Path,
    home_dir: Path | None,
    launch_agents_dir: Path | None,
    runner: Callable[..., subprocess.CompletedProcess[str]],
) -> dict[str, Any]:
    agents_dir = get_launch_agents_dir(home_dir=home_dir, launch_agents_dir=launch_agents_dir)
    agents_dir.mkdir(parents=True, exist_ok=True)
    log_path = get_log_path(applykit_dir)
    log_path.parent.mkdir(parents=True, exist_ok=True)

    py_exe = resolve_python_executable(applykit_dir, target_platform="Darwin")
    cmd = build_scan_command(py_exe, SCAN_PY, dry_run=dry_run)
    plist_bytes = render_launchd_plist(
        label=DEFAULT_LABEL,
        cmd=cmd,
        hour=hour,
        minute=minute,
        workdir=BASE_DIR,
        log_path=log_path,
        applykit_dir=applykit_dir,
    )
    plist_path = agents_dir / f"{DEFAULT_LABEL}.plist"
    plist_path.write_bytes(plist_bytes)

    _unload_launchd(plist_path, runner)
    loaded = False
    last_err = ""
    if hasattr(os, "getuid"):
        uid = os.getuid()
        res = runner(
            ["launchctl", "bootstrap", f"gui/{uid}", str(plist_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        loaded = res.returncode == 0
        last_err = (res.stderr or res.stdout or "").strip()
    if not loaded:
        res2 = runner(
            ["launchctl", "load", "-w", str(plist_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        loaded = res2.returncode == 0
        if not loaded:
            last_err = (res2.stderr or res2.stdout or last_err or f"exit {res2.returncode}").strip()
            raise RuntimeError(f"launchctl 載入失敗：{last_err}")

    return {
        "backend": "launchd",
        "installed": True,
        "enabled": True,
        "label": DEFAULT_LABEL,
        "artifact_paths": [str(plist_path)],
        "command": cmd,
        "log_path": str(log_path),
    }


def _install_windows(
    *,
    hour: int,
    minute: int,
    time_str: str,
    dry_run: bool,
    applykit_dir: Path,
    platform_name: str | None,
    runner: Callable[..., subprocess.CompletedProcess[str]],
    which: Callable[[str], str | None],
) -> dict[str, Any]:
    applykit_dir.mkdir(parents=True, exist_ok=True)
    log_path = get_log_path(applykit_dir)
    py_exe = resolve_python_executable(applykit_dir, target_platform="Windows")
    schtasks_cmd = build_windows_schtasks_command(
        task_name=DEFAULT_TASK_NAME,
        python_exe=py_exe,
        scan_py=SCAN_PY,
        dry_run=dry_run,
        time_str=time_str,
    )
    xml_text = render_windows_task_xml(
        task_name=DEFAULT_TASK_NAME,
        python_exe=py_exe,
        scan_py=SCAN_PY,
        dry_run=dry_run,
        hour=hour,
        minute=minute,
        workdir=BASE_DIR,
    )
    xml_path = applykit_dir / "applykit-scan.xml"
    xml_path.write_text(xml_text, encoding="utf-8")
    xml_cmd = build_windows_schtasks_xml_command(task_name=DEFAULT_TASK_NAME, xml_path=xml_path)

    sysname = (platform_name if platform_name is not None else platform.system()).strip()
    applied = False
    if sysname == "Windows" or which("schtasks"):
        tr_value = schtasks_cmd[schtasks_cmd.index("/TR") + 1]
        chosen_cmd = schtasks_cmd if len(tr_value) <= 260 else xml_cmd
        res = runner(chosen_cmd, capture_output=True, text=True, check=False)
        if res.returncode != 0:
            err = (res.stderr or res.stdout or f"exit {res.returncode}").strip()
            raise RuntimeError(f"schtasks 建立排程失敗：{err}")
        applied = True

    return {
        "backend": "windows",
        "installed": applied,
        "enabled": applied,
        "task_name": DEFAULT_TASK_NAME,
        "artifact_paths": [str(xml_path)],
        "command": build_scan_command(py_exe, SCAN_PY, dry_run=dry_run),
        "schtasks_command": schtasks_cmd,
        "schtasks_xml_command": xml_cmd,
        "xml_path": str(xml_path),
        "log_path": str(log_path),
    }


def _install_systemd(
    *,
    hour: int,
    minute: int,
    dry_run: bool,
    applykit_dir: Path,
    home_dir: Path | None,
    systemd_dir: Path | None,
    runner: Callable[..., subprocess.CompletedProcess[str]],
) -> dict[str, Any]:
    unit_dir = get_systemd_user_dir(home_dir=home_dir, systemd_dir=systemd_dir)
    unit_dir.mkdir(parents=True, exist_ok=True)
    log_path = get_log_path(applykit_dir)
    log_path.parent.mkdir(parents=True, exist_ok=True)

    py_exe = resolve_python_executable(applykit_dir, target_platform="Linux")
    service_text, timer_text = render_systemd_units(
        python_exe=py_exe,
        scan_py=SCAN_PY,
        dry_run=dry_run,
        hour=hour,
        minute=minute,
        workdir=BASE_DIR,
        log_path=log_path,
        applykit_dir=applykit_dir,
        unit_name=DEFAULT_UNIT,
    )
    service_path = unit_dir / f"{DEFAULT_UNIT}.service"
    timer_path = unit_dir / f"{DEFAULT_UNIT}.timer"
    service_path.write_text(service_text, encoding="utf-8")
    timer_path.write_text(timer_text, encoding="utf-8")

    reload_res = runner(
        ["systemctl", "--user", "daemon-reload"],
        capture_output=True,
        text=True,
        check=False,
    )
    if reload_res.returncode != 0:
        service_path.unlink(missing_ok=True)
        timer_path.unlink(missing_ok=True)
        err = (reload_res.stderr or reload_res.stdout or f"exit {reload_res.returncode}").strip()
        raise RuntimeError(f"systemctl --user daemon-reload 失敗：{err}")

    enable_res = runner(
        ["systemctl", "--user", "enable", "--now", f"{DEFAULT_UNIT}.timer"],
        capture_output=True,
        text=True,
        check=False,
    )
    if enable_res.returncode != 0:
        service_path.unlink(missing_ok=True)
        timer_path.unlink(missing_ok=True)
        err = (enable_res.stderr or enable_res.stdout or f"exit {enable_res.returncode}").strip()
        raise RuntimeError(f"systemctl --user enable 失敗：{err}")

    return {
        "backend": "systemd",
        "installed": True,
        "enabled": True,
        "unit_name": DEFAULT_UNIT,
        "artifact_paths": [str(service_path), str(timer_path)],
        "command": build_scan_command(py_exe, SCAN_PY, dry_run=dry_run),
        "log_path": str(log_path),
    }


def _read_crontab_lines(
    runner: Callable[..., subprocess.CompletedProcess[str]],
) -> list[str]:
    res = runner(["crontab", "-l"], capture_output=True, text=True, check=False)
    if res.returncode == 0:
        return (res.stdout or "").splitlines()
    combined = f"{res.stdout or ''}\n{res.stderr or ''}".lower()
    if "no crontab" in combined:
        return []
    if res.returncode == 1 and not (res.stdout or "").strip() and not (res.stderr or "").strip():
        return []
    err = (res.stderr or res.stdout or f"exit {res.returncode}").strip()
    raise RuntimeError(f"讀取 crontab 失敗：{err}")


def _write_crontab_lines(
    lines: list[str],
    runner: Callable[..., subprocess.CompletedProcess[str]],
) -> None:
    if lines:
        payload = "\n".join(lines) + "\n"
        res = runner(
            ["crontab", "-"],
            input=payload,
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode != 0:
            err = (res.stderr or res.stdout or f"exit {res.returncode}").strip()
            raise RuntimeError(f"更新 crontab 失敗：{err}")
    else:
        res = runner(
            ["crontab", "-r"],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode != 0:
            combined = f"{res.stdout or ''}\n{res.stderr or ''}".lower()
            if "no crontab" not in combined:
                err = (res.stderr or res.stdout or f"exit {res.returncode}").strip()
                raise RuntimeError(f"清除空 crontab 失敗：{err}")


def _install_crontab(
    *,
    hour: int,
    minute: int,
    dry_run: bool,
    applykit_dir: Path,
    runner: Callable[..., subprocess.CompletedProcess[str]],
) -> dict[str, Any]:
    log_path = get_log_path(applykit_dir)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    py_exe = resolve_python_executable(applykit_dir, target_platform="Linux")
    cron_line = render_crontab_line(
        python_exe=py_exe,
        scan_py=SCAN_PY,
        dry_run=dry_run,
        hour=hour,
        minute=minute,
        workdir=BASE_DIR,
        log_path=log_path,
        applykit_dir=applykit_dir,
    )
    existing = _read_crontab_lines(runner)
    filtered = [ln for ln in existing if CRON_TAG not in ln]
    filtered.append(cron_line)
    _write_crontab_lines(filtered, runner)

    return {
        "backend": "crontab",
        "installed": True,
        "enabled": True,
        "cron_line": cron_line,
        "artifact_paths": [],
        "command": build_scan_command(py_exe, SCAN_PY, dry_run=dry_run),
        "log_path": str(log_path),
    }


def _cleanup_backend(
    backend: str,
    *,
    applykit_dir: Path,
    home_dir: Path | None,
    launch_agents_dir: Path | None,
    systemd_dir: Path | None,
    platform_name: str | None,
    runner: Callable[..., subprocess.CompletedProcess[str]],
    which: Callable[[str], str | None],
) -> list[str]:
    removed_notes: list[str] = []
    if backend == "launchd":
        plist_path = get_launch_agents_dir(home_dir, launch_agents_dir) / f"{DEFAULT_LABEL}.plist"
        if plist_path.exists() or which("launchctl"):
            _unload_launchd(plist_path, runner)
        if plist_path.exists():
            plist_path.unlink()
            removed_notes.append(f"已移除 {plist_path}")
    elif backend == "systemd":
        unit_dir = get_systemd_user_dir(home_dir, systemd_dir)
        timer_path = unit_dir / f"{DEFAULT_UNIT}.timer"
        service_path = unit_dir / f"{DEFAULT_UNIT}.service"
        if which("systemctl"):
            runner(
                ["systemctl", "--user", "disable", "--now", f"{DEFAULT_UNIT}.timer"],
                capture_output=True,
                text=True,
                check=False,
            )
        for p in (timer_path, service_path):
            if p.exists():
                p.unlink()
                removed_notes.append(f"已移除 {p}")
        if which("systemctl"):
            runner(
                ["systemctl", "--user", "daemon-reload"],
                capture_output=True,
                text=True,
                check=False,
            )
    elif backend == "crontab":
        if which("crontab"):
            existing = _read_crontab_lines(runner)
            remaining = [ln for ln in existing if CRON_TAG not in ln]
            if len(remaining) != len(existing):
                _write_crontab_lines(remaining, runner)
                removed_notes.append("已從 crontab 移除 # applykit-schedule 項目")
    elif backend == "windows":
        sysname = (platform_name if platform_name is not None else platform.system()).strip()
        if sysname == "Windows" or which("schtasks"):
            runner(
                ["schtasks", "/Delete", "/TN", DEFAULT_TASK_NAME, "/F"],
                capture_output=True,
                text=True,
                check=False,
            )
            removed_notes.append(f"已移除工作排程器工作 {DEFAULT_TASK_NAME}")
        xml_path = applykit_dir / "applykit-scan.xml"
        if xml_path.exists():
            xml_path.unlink()
            removed_notes.append(f"已移除 {xml_path}")
    return removed_notes


def inspect_backend_state(
    record: dict[str, Any],
    *,
    applykit_dir: Path,
    home_dir: Path | None = None,
    launch_agents_dir: Path | None = None,
    systemd_dir: Path | None = None,
    platform_name: str | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    which: Callable[[str], str | None] | None = None,
) -> dict[str, Any]:
    """檢查既有排程設定檔與系統後端目前的啟用/安裝狀態。"""
    run_fn = _resolve_runner(runner)
    which_fn = _resolve_which(which)
    backend = str(record.get("backend") or "manual")
    installed = bool(record.get("installed", False))
    enabled = bool(record.get("enabled", False))
    last_exit_code: int | None = None

    if backend == "launchd":
        plist_path = get_launch_agents_dir(home_dir, launch_agents_dir) / f"{DEFAULT_LABEL}.plist"
        installed = plist_path.exists()
        enabled = installed
        if installed and which_fn("launchctl"):
            res = run_fn(
                ["launchctl", "list", str(record.get("label") or DEFAULT_LABEL)],
                capture_output=True,
                text=True,
                check=False,
            )
            if res.returncode == 0:
                enabled = True
                m = re.search(r'"LastExitStatus"\s*=\s*(\d+)', res.stdout or "")
                if m:
                    last_exit_code = int(m.group(1))
    elif backend == "systemd":
        unit_dir = get_systemd_user_dir(home_dir, systemd_dir)
        timer_path = unit_dir / f"{DEFAULT_UNIT}.timer"
        service_path = unit_dir / f"{DEFAULT_UNIT}.service"
        installed = timer_path.exists() and service_path.exists()
        enabled = installed
        if installed and which_fn("systemctl"):
            res = run_fn(
                ["systemctl", "--user", "is-enabled", f"{DEFAULT_UNIT}.timer"],
                capture_output=True,
                text=True,
                check=False,
            )
            if res.returncode == 0:
                enabled = True
            elif "disabled" in (res.stdout or "").lower():
                enabled = False
    elif backend == "crontab":
        if which_fn("crontab"):
            try:
                lines = _read_crontab_lines(run_fn)
                installed = any(CRON_TAG in ln for ln in lines)
                enabled = installed
            except Exception:
                pass
    elif backend == "windows":
        xml_path = applykit_dir / "applykit-scan.xml"
        sysname = (platform_name if platform_name is not None else platform.system()).strip()
        if sysname == "Windows" or which_fn("schtasks"):
            res = run_fn(
                ["schtasks", "/Query", "/TN", str(record.get("task_name") or DEFAULT_TASK_NAME)],
                capture_output=True,
                text=True,
                check=False,
            )
            installed = res.returncode == 0
            enabled = installed
        else:
            installed = bool(record.get("installed", False)) and xml_path.exists()
            enabled = installed

    return {
        "installed": installed,
        "enabled": enabled,
        "last_exit_code": last_exit_code,
    }


# ── 對外高階 API ─────────────────────────────────────────────────

def add_schedule(
    time_str: str,
    *,
    i_know_this_submits: bool = False,
    backend: str = "auto",
    applykit_dir: Path | str | None = None,
    home_dir: Path | str | None = None,
    launch_agents_dir: Path | str | None = None,
    systemd_dir: Path | str | None = None,
    platform_name: str | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    which: Callable[[str], str | None] | None = None,
) -> dict[str, Any]:
    """建立或更新每日排程。預設強制為 dry-run 模式。"""
    run_fn = _resolve_runner(runner)
    which_fn = _resolve_which(which)
    hour, minute, norm_time = parse_time(time_str)
    dry_run = not bool(i_know_this_submits)
    ak_dir = get_applykit_dir(applykit_dir)
    home = get_home_dir(home_dir)
    la_dir = Path(launch_agents_dir).expanduser() if launch_agents_dir else None
    sd_dir = Path(systemd_dir).expanduser() if systemd_dir else None

    norm_req = normalize_backend(backend)
    chosen_backend, detect_reason = detect_backend(
        backend=norm_req,
        platform_name=platform_name,
        runner=run_fn,
        which=which_fn,
    )

    previous = load_schedule(ak_dir)
    if previous and previous.get("backend") and previous.get("backend") != chosen_backend:
        _cleanup_backend(
            str(previous["backend"]),
            applykit_dir=ak_dir,
            home_dir=home,
            launch_agents_dir=la_dir,
            systemd_dir=sd_dir,
            platform_name=platform_name,
            runner=run_fn,
            which=which_fn,
        )

    notes: list[str] = []
    if detect_reason:
        notes.append(detect_reason)

    if chosen_backend == "launchd":
        result = _install_launchd(
            hour=hour,
            minute=minute,
            dry_run=dry_run,
            applykit_dir=ak_dir,
            home_dir=home,
            launch_agents_dir=la_dir,
            runner=run_fn,
        )
    elif chosen_backend == "windows":
        result = _install_windows(
            hour=hour,
            minute=minute,
            time_str=norm_time,
            dry_run=dry_run,
            applykit_dir=ak_dir,
            platform_name=platform_name,
            runner=run_fn,
            which=which_fn,
        )
    elif chosen_backend == "systemd":
        try:
            result = _install_systemd(
                hour=hour,
                minute=minute,
                dry_run=dry_run,
                applykit_dir=ak_dir,
                home_dir=home,
                systemd_dir=sd_dir,
                runner=run_fn,
            )
        except RuntimeError as exc:
            if norm_req == "auto" and is_crontab_available(which=which_fn):
                notes.append(f"{exc}，自動退回 crontab")
                result = _install_crontab(
                    hour=hour,
                    minute=minute,
                    dry_run=dry_run,
                    applykit_dir=ak_dir,
                    runner=run_fn,
                )
            elif norm_req == "auto":
                chosen_backend = "manual"
                detect_reason = str(exc)
                result = None
            else:
                raise
    elif chosen_backend == "crontab":
        result = _install_crontab(
            hour=hour,
            minute=minute,
            dry_run=dry_run,
            applykit_dir=ak_dir,
            runner=run_fn,
        )
    else:
        result = None

    if chosen_backend == "manual" or result is None:
        log_path = get_log_path(ak_dir)
        py_exe = resolve_python_executable(ak_dir, target_platform=platform_name)
        instructions = render_manual_instructions(
            python_exe=py_exe,
            scan_py=SCAN_PY,
            dry_run=dry_run,
            hour=hour,
            minute=minute,
            workdir=BASE_DIR,
            log_path=log_path,
            applykit_dir=ak_dir,
            reason=detect_reason,
        )
        return {
            "backend": "manual",
            "installed": False,
            "enabled": False,
            "time": norm_time,
            "hour": hour,
            "minute": minute,
            "dry_run": dry_run,
            "mode": "dry-run" if dry_run else "live",
            "reason": detect_reason,
            "instructions": instructions,
            "notes": notes,
        }

    now_iso = datetime.now().astimezone().isoformat(timespec="seconds")
    record: dict[str, Any] = {
        "version": 1,
        "time": norm_time,
        "hour": hour,
        "minute": minute,
        "dry_run": dry_run,
        "mode": "dry-run" if dry_run else "live",
        "backend": result["backend"],
        "installed": result["installed"],
        "enabled": result["enabled"],
        "command": result["command"],
        "artifact_paths": result.get("artifact_paths", []),
        "log_path": result["log_path"],
        "created_at": previous.get("created_at", now_iso) if previous else now_iso,
        "updated_at": now_iso,
    }
    for extra_key in ("label", "unit_name", "task_name", "cron_line", "schtasks_command", "schtasks_xml_command", "xml_path"):
        if extra_key in result:
            record[extra_key] = result[extra_key]

    save_schedule(ak_dir, record)
    record["notes"] = notes
    return record


def list_schedules(
    *,
    applykit_dir: Path | str | None = None,
    home_dir: Path | str | None = None,
    launch_agents_dir: Path | str | None = None,
    systemd_dir: Path | str | None = None,
    platform_name: str | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    which: Callable[[str], str | None] | None = None,
) -> list[dict[str, Any]]:
    run_fn = _resolve_runner(runner)
    which_fn = _resolve_which(which)
    ak_dir = get_applykit_dir(applykit_dir)
    record = load_schedule(ak_dir)
    if not record:
        return []
    home = get_home_dir(home_dir)
    la_dir = Path(launch_agents_dir).expanduser() if launch_agents_dir else None
    sd_dir = Path(systemd_dir).expanduser() if systemd_dir else None
    state = inspect_backend_state(
        record,
        applykit_dir=ak_dir,
        home_dir=home,
        launch_agents_dir=la_dir,
        systemd_dir=sd_dir,
        platform_name=platform_name,
        runner=run_fn,
        which=which_fn,
    )
    merged = dict(record)
    merged["installed"] = state["installed"]
    merged["enabled"] = state["enabled"]
    return [merged]


def remove_schedule(
    *,
    backend: str = "auto",
    applykit_dir: Path | str | None = None,
    home_dir: Path | str | None = None,
    launch_agents_dir: Path | str | None = None,
    systemd_dir: Path | str | None = None,
    platform_name: str | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    which: Callable[[str], str | None] | None = None,
) -> dict[str, Any]:
    run_fn = _resolve_runner(runner)
    which_fn = _resolve_which(which)
    ak_dir = get_applykit_dir(applykit_dir)
    home = get_home_dir(home_dir)
    la_dir = Path(launch_agents_dir).expanduser() if launch_agents_dir else None
    sd_dir = Path(systemd_dir).expanduser() if systemd_dir else None

    record = load_schedule(ak_dir)
    norm_req = normalize_backend(backend)
    if norm_req != "auto":
        target_backend = norm_req
    elif record and record.get("backend"):
        target_backend = str(record["backend"])
    else:
        target_backend, _ = detect_backend("auto", platform_name=platform_name, runner=run_fn, which=which_fn)

    notes = _cleanup_backend(
        target_backend,
        applykit_dir=ak_dir,
        home_dir=home,
        launch_agents_dir=la_dir,
        systemd_dir=sd_dir,
        platform_name=platform_name,
        runner=run_fn,
        which=which_fn,
    )
    sf = schedule_file_path(ak_dir)
    existed = bool(record) or bool(notes)
    if sf.exists():
        sf.unlink()
        notes.append(f"已刪除 {sf}")

    return {
        "removed": existed,
        "backend": target_backend,
        "notes": notes,
    }


def get_status(
    *,
    applykit_dir: Path | str | None = None,
    home_dir: Path | str | None = None,
    launch_agents_dir: Path | str | None = None,
    systemd_dir: Path | str | None = None,
    platform_name: str | None = None,
    now: datetime | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    which: Callable[[str], str | None] | None = None,
) -> dict[str, Any]:
    run_fn = _resolve_runner(runner)
    which_fn = _resolve_which(which)
    ak_dir = get_applykit_dir(applykit_dir)
    record = load_schedule(ak_dir)
    if not record:
        last_run = read_last_run(ak_dir)
        return {
            "configured": False,
            "backend": None,
            "mode": None,
            "dry_run": None,
            "time": None,
            "installed": False,
            "enabled": False,
            "next_run": None,
            "next_run_delta": None,
            "last_run": last_run,
        }

    home = get_home_dir(home_dir)
    la_dir = Path(launch_agents_dir).expanduser() if launch_agents_dir else None
    sd_dir = Path(systemd_dir).expanduser() if systemd_dir else None
    state = inspect_backend_state(
        record,
        applykit_dir=ak_dir,
        home_dir=home,
        launch_agents_dir=la_dir,
        systemd_dir=sd_dir,
        platform_name=platform_name,
        runner=run_fn,
        which=which_fn,
    )

    cur_now = now if now is not None else datetime.now().astimezone()
    hour = int(record["hour"])
    minute = int(record["minute"])
    next_dt = compute_next_run(hour, minute, now=cur_now)
    last_run = read_last_run(ak_dir, backend_exit_code=state.get("last_exit_code"))

    return {
        "configured": True,
        "backend": record.get("backend"),
        "mode": record.get("mode", "dry-run" if record.get("dry_run", True) else "live"),
        "dry_run": bool(record.get("dry_run", True)),
        "time": record.get("time"),
        "installed": state["installed"],
        "enabled": state["enabled"],
        "next_run": next_dt.isoformat(timespec="minutes"),
        "next_run_display": next_dt.strftime("%Y-%m-%d %H:%M"),
        "next_run_delta": _format_duration_delta(next_dt - cur_now),
        "last_run": last_run,
        "log_path": record.get("log_path", str(get_log_path(ak_dir))),
    }


# ── CLI ──────────────────────────────────────────────────────────

def _mode_text(dry_run: bool) -> str:
    return "dry-run（僅巡查，不送出申請）" if dry_run else "自動送出（live submit，會實際投遞）"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="scheduler.py",
        description="applykit 跨平台每日排程設定（預設 --dry-run，僅巡查不送出）",
    )
    parser.add_argument(
        "--backend",
        default="auto",
        choices=sorted({"auto", "launchd", "macos", "darwin", "windows", "win", "schtasks", "systemd", "crontab", "cron", "manual"}),
        help="指定排程後端（預設依系統自動偵測）",
    )

    sub = parser.add_subparsers(dest="subcommand", required=True)

    add_p = sub.add_parser("add", help="新增或更新每日排程")
    add_p.add_argument("--at", required=True, metavar="HH:MM", help="每日執行時間（00:00–23:59）")
    mode_grp = add_p.add_mutually_exclusive_group()
    mode_grp.add_argument(
        "--dry-run",
        action="store_true",
        help="明確指定 dry-run 模式（已為預設值，只巡查不送出）",
    )
    mode_grp.add_argument(
        "--i-know-this-submits",
        action="store_true",
        help="啟用自動送出模式（危險：不在電腦前也會送出申請）",
    )
    add_p.add_argument(
        "--backend",
        default=argparse.SUPPRESS,
        choices=sorted({"auto", "launchd", "macos", "darwin", "windows", "win", "schtasks", "systemd", "crontab", "cron", "manual"}),
        help="指定排程後端（預設依系統自動偵測）",
    )

    sub.add_parser("list", help="列出目前設定的排程")

    rm_p = sub.add_parser("remove", help="移除排程設定")
    rm_p.add_argument(
        "--backend",
        default=argparse.SUPPRESS,
        choices=sorted({"auto", "launchd", "macos", "darwin", "windows", "win", "schtasks", "systemd", "crontab", "cron", "manual"}),
        help="指定要移除的排程後端",
    )

    sub.add_parser("status", help="查看後端、模式、下次與上次執行結果")

    run_p = sub.add_parser("run", help="立即依排程模式執行一次 scan.py 並寫入執行紀錄")
    run_grp = run_p.add_mutually_exclusive_group()
    run_grp.add_argument("--dry-run", action="store_true", help="強制以 --dry-run 執行")
    run_grp.add_argument("--i-know-this-submits", action="store_true", help="允許實際送出申請")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        if args.subcommand == "add":
            if args.i_know_this_submits:
                print(LIVE_SUBMIT_WARNING)
                print()

            res = add_schedule(
                args.at,
                i_know_this_submits=bool(args.i_know_this_submits),
                backend=args.backend,
            )
            for note in res.get("notes") or []:
                print(f"[提示] {note}")

            if res["backend"] == "manual":
                print(res["instructions"])
                return 0 if normalize_backend(args.backend) == "manual" else 1

            print(f"✅ 已設定每日排程：{res['time']}（後端：{res['backend']}）")
            print(f"   模式：{_mode_text(res['dry_run'])}")
            print(f"   指令：{' '.join(res['command'])}")
            if res.get("artifact_paths"):
                print(f"   檔案：{', '.join(res['artifact_paths'])}")
            if res["backend"] == "windows":
                print(f"   schtasks 指令：{' '.join(res['schtasks_command'])}")
                if not res["installed"]:
                    print("   （目前不在 Windows 上執行，已產生工作排程器 XML 與指令供 Windows 使用）")
            print(f"   日誌：{res['log_path']}")
            print("   查看狀態：./applykit schedule status")
            return 0

        if args.subcommand == "list":
            items = list_schedules()
            if not items:
                print("目前沒有已設定的 applykit 排程。")
                print("新增方式：./applykit schedule add --at 09:00（預設 --dry-run，不會送出申請）")
                return 0
            for item in items:
                state_str = "已啟用／已安裝" if (item["installed"] and item["enabled"]) else (
                    "已產生設定（未在系統排程中啟用）" if item["artifact_paths"] else "未安裝"
                )
                print(
                    f"• 時間：{item['time']} | 模式：{_mode_text(bool(item.get('dry_run', True)))} | "
                    f"後端：{item['backend']} | 狀態：{state_str}"
                )
                if item.get("cron_line"):
                    print(f"  crontab：{item['cron_line']}")
                elif item.get("artifact_paths"):
                    print(f"  檔案：{', '.join(item['artifact_paths'])}")
            return 0

        if args.subcommand == "remove":
            res = remove_schedule(backend=args.backend)
            if not res["removed"]:
                print(f"目前沒有可移除的 applykit 排程（後端：{res['backend']}）。")
                return 0
            print(f"✅ 已移除 applykit 排程（後端：{res['backend']}）")
            for note in res.get("notes") or []:
                print(f"   • {note}")
            return 0

        if args.subcommand == "status":
            st = get_status()
            if not st["configured"]:
                print("排程狀態：尚未設定排程")
                print("設定方式：./applykit schedule add --at 09:00")
                if st["last_run"]:
                    lr = st["last_run"]
                    print(f"上次執行：{lr.get('last_run_at')}（狀態：{lr.get('status')}）")
                else:
                    print("上次執行：尚未執行過")
                return 0

            state_str = "已啟用" if st["enabled"] else ("已設定但未啟用" if st["installed"] else "未安裝")
            print(f"後端：{st['backend']}（{state_str}）")
            print(f"模式：{_mode_text(bool(st['dry_run']))}")
            print(f"每日時間：{st['time']}")
            print(f"下次執行：{st['next_run_display']}（{st['next_run_delta']}）")
            lr = st["last_run"]
            if not lr:
                print("上次執行：尚未執行過")
            else:
                exit_part = f"exit={lr['exit_code']}" if lr.get("exit_code") is not None else "exit=未知"
                status_map = {"success": "成功", "failed": "失敗", "unknown": "有日誌紀錄"}
                label = status_map.get(str(lr.get("status")), str(lr.get("status")))
                print(f"上次執行：{lr.get('last_run_at')} | 結果：{label}（{exit_part}）")
                if lr.get("summary"):
                    print(f"摘要：{lr['summary']}")
            print(f"日誌路徑：{st['log_path']}")
            return 0

        if args.subcommand == "run":
            dry_override = None
            if args.dry_run:
                dry_override = True
            elif args.i_know_this_submits:
                print(LIVE_SUBMIT_WARNING)
                dry_override = False
            return run_scheduled_scan(dry_run=dry_override)

    except ValueError as exc:
        print(f"錯誤：{exc}", file=sys.stderr)
        return 2
    except RuntimeError as exc:
        print(f"錯誤：{exc}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
