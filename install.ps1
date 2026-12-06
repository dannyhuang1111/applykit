# applykit Windows 安裝器 —— 建立獨立的 Python 環境、裝相依、下載瀏覽器核心、建立個人檔案。
#
# 所有相依都裝進 %USERPROFILE%\.applykit\venv（可用 $env:APPLYKIT_DIR 覆寫），
# 不會汙染系統 Python，也不會跟 conda 打架。
# 之後一律用 .\applykit.cmd 這支啟動器執行，確保用的是同一個解譯器。
# 可以重複執行，已經裝好的會跳過。

$ErrorActionPreference = "Continue"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$OutputEncoding = [System.Text.Encoding]::UTF8

$RepoDir = if ($PSScriptRoot) { $PSScriptRoot } else { Split-Path -Parent $MyInvocation.MyCommand.Path }
Set-Location -LiteralPath $RepoDir

$ApplykitHome = if ($env:APPLYKIT_DIR) { $env:APPLYKIT_DIR } else { Join-Path $env:USERPROFILE ".applykit" }
$Venv = Join-Path $ApplykitHome "venv"
$Vpy = Join-Path (Join-Path $Venv "Scripts") "python.exe"

function Write-Step($Msg) {
    Write-Host ""
    Write-Host "▸ $Msg" -ForegroundColor White
}

function Write-Ok($Msg) {
    Write-Host "  ✓ $Msg" -ForegroundColor Green
}

function Write-Warn($Msg) {
    Write-Host "  ! $Msg" -ForegroundColor Yellow
}

function Stop-Install($Msg, $Hint = "") {
    Write-Host ""
    Write-Host "  ✗ $Msg" -ForegroundColor Red
    if ($Hint) {
        Write-Host ""
        Write-Host "  $Hint"
    }
    Write-Host ""
    exit 1
}

Write-Host ""
Write-Host "applykit 安裝" -ForegroundColor White
Write-Host "全部裝在你自己的電腦上，不會上傳任何資料。" -ForegroundColor DarkGray

# ── 1. 找一個夠新的 Python 來建環境 ────────────────────
Write-Step "1/5 檢查 Python"
$Candidates = @(
    @{ Exe = "py";         Prefix = @("-3") },
    @{ Exe = "py";         Prefix = @("-3.13") },
    @{ Exe = "py";         Prefix = @("-3.12") },
    @{ Exe = "py";         Prefix = @("-3.11") },
    @{ Exe = "py";         Prefix = @("-3.10") },
    @{ Exe = "python";     Prefix = @() },
    @{ Exe = "python3";    Prefix = @() },
    @{ Exe = "python3.13"; Prefix = @() },
    @{ Exe = "python3.12"; Prefix = @() },
    @{ Exe = "python3.11"; Prefix = @() },
    @{ Exe = "python3.10"; Prefix = @() }
)

$PyExe = $null
$PyPrefix = @()
$PyLabel = $null
$PyVer = $null

foreach ($Cand in $Candidates) {
    if (-not (Get-Command $Cand.Exe -ErrorAction SilentlyContinue)) {
        continue
    }
    $ProbeArgs = @($Cand.Prefix) + @("-c", "import sys, venv; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)")
    & $Cand.Exe @ProbeArgs 2>$null | Out-Null
    if ($LASTEXITCODE -ne 0) {
        continue
    }
    $VerArgs = @($Cand.Prefix) + @("-c", "import sys; print('.'.join(map(str, sys.version_info[:3])))")
    $VerOut = (& $Cand.Exe @VerArgs 2>$null | Out-String).Trim()
    if ($LASTEXITCODE -eq 0 -and $VerOut -match '^\d+\.\d+\.\d+$') {
        $PyExe = $Cand.Exe
        $PyPrefix = @($Cand.Prefix)
        $PyLabel = if ($PyPrefix.Count -gt 0) { "$PyExe $($PyPrefix -join ' ')" } else { $PyExe }
        $PyVer = $VerOut
        break
    }
}

if (-not $PyExe) {
    $Hint = @"
安裝方式（任一）：
    • 從 https://www.python.org/downloads/ 下載 Python 3.10 以上安裝檔，
      安裝時記得勾選 "Add python.exe to PATH"
    • 或在 PowerShell 用 winget 安裝：
      winget install -e --id Python.Python.3.12
"@
    Stop-Install "找不到可用的 Python 3.10 以上（需含 venv 模組）" $Hint
}
Write-Ok "$PyLabel（$PyVer）"

# ── 2. 獨立環境與相依套件 ──────────────────────────────
Write-Step "2/5 建立獨立環境並安裝套件"
if (-not (Test-Path -LiteralPath $ApplykitHome)) {
    try {
        New-Item -ItemType Directory -Path $ApplykitHome -Force | Out-Null
    } catch {
        Stop-Install "無法建立 $ApplykitHome" "檢查家目錄權限：$_"
    }
}

if (Test-Path -LiteralPath $Vpy) {
    Write-Ok "環境已存在：$Venv"
} else {
    $VenvArgs = $PyPrefix + @("-m", "venv", $Venv)
    & $PyExe @VenvArgs
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $Vpy)) {
        Stop-Install "建立虛擬環境失敗" "請確認 Python 安裝完整（含 venv），或從 https://www.python.org/downloads/ 重新安裝。"
    }
    Write-Ok "已建立 $Venv"
}

& $Vpy -m pip install --quiet --upgrade pip *> $null
$ReqFile = Join-Path $RepoDir "requirements.txt"
& $Vpy -m pip install --quiet --upgrade --requirement $ReqFile
if ($LASTEXITCODE -ne 0) {
    Stop-Install "套件安裝失敗" "手動執行看完整錯誤：`n    `"$Vpy`" -m pip install -r `"$ReqFile`""
}
Write-Ok "套件已安裝"

# ── 3. 瀏覽器核心 ──────────────────────────────────────
Write-Step "3/5 下載瀏覽器核心"
$LocalAppData = if ($env:LOCALAPPDATA) { $env:LOCALAPPDATA } else { Join-Path (Join-Path $env:USERPROFILE "AppData") "Local" }
$PwCache = if ($env:PLAYWRIGHT_BROWSERS_PATH) { $env:PLAYWRIGHT_BROWSERS_PATH } else { Join-Path $LocalAppData "ms-playwright" }
$HasChromium = $false
if (Test-Path -LiteralPath $PwCache) {
    $ChromiumDirs = Get-ChildItem -LiteralPath $PwCache -Directory -Filter "chromium-*" -ErrorAction SilentlyContinue
    if ($ChromiumDirs) {
        $HasChromium = $true
    }
}
if ($HasChromium) {
    Write-Ok "已經有了，跳過"
} else {
    Write-Host "  約 150MB，第一次要等一下…" -ForegroundColor DarkGray
    & $Vpy -m playwright install chromium
    if ($LASTEXITCODE -ne 0) {
        Stop-Install "瀏覽器核心下載失敗" "網路穩定後重跑：`n    `"$Vpy`" -m playwright install chromium"
    }
    Write-Ok "Chromium 已下載"
}

# ── 4. 啟動器 ──────────────────────────────────────────
Write-Step "4/5 檢查並建立啟動器"
& $Vpy -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" *> $null
if ($LASTEXITCODE -ne 0) {
    Stop-Install "虛擬環境 Python 無法執行：$Vpy" "請刪除 $Venv 後重跑 .\install.ps1"
}

$LauncherPath = Join-Path $RepoDir "applykit.cmd"
$LauncherContent = @'
@echo off
setlocal EnableExtensions
chcp 65001 >nul 2>nul

set "DIR=%~dp0"
if "%DIR:~-1%"=="\" if not "%DIR:~-2%"==":\" set "DIR=%DIR:~0,-1%"

if defined APPLYKIT_DIR (
    set "APPLYKIT_HOME=%APPLYKIT_DIR%"
) else (
    set "APPLYKIT_HOME=%USERPROFILE%\.applykit"
)
if "%APPLYKIT_HOME:~-1%"=="\" if not "%APPLYKIT_HOME:~-2%"==":\" set "APPLYKIT_HOME=%APPLYKIT_HOME:~0,-1%"
set "VPY=%APPLYKIT_HOME%\venv\Scripts\python.exe"

if not exist "%VPY%" (
    echo 環境不見了，請重跑 .\install.ps1（找不到 "%VPY%"）
    exit /b 1
)

set "CMD=%~1"
if "%CMD%"=="" set "CMD=help"

set "ARGS="
:collect_args
shift
if not "%~1"=="" goto :keep_arg
if [%1]==[] goto :args_done
:keep_arg
set ARGS=%ARGS% %1
goto :collect_args
:args_done

if "%CMD%"=="doctor" goto :cmd_doctor
if "%CMD%"=="setup"  goto :cmd_setup
if "%CMD%"=="scan"   goto :cmd_scan
if "%CMD%"=="track"  goto :cmd_track
if "%CMD%"=="mail"   goto :cmd_mail
if "%CMD%"=="ui"     goto :cmd_ui
if "%CMD%"=="schedule" goto :cmd_schedule
if "%CMD%"=="python" goto :cmd_python
if "%CMD%"=="help"   goto :cmd_help
if "%CMD%"=="-h"     goto :cmd_help
if "%CMD%"=="--help" goto :cmd_help

echo 不認識的指令："%CMD%"（試試 .\applykit.cmd help）
exit /b 1

:cmd_doctor
"%VPY%" "%DIR%\doctor.py"%ARGS%
exit /b %ERRORLEVEL%

:cmd_setup
"%VPY%" "%DIR%\setup.py"%ARGS%
exit /b %ERRORLEVEL%

:cmd_scan
"%VPY%" "%DIR%\scan.py"%ARGS%
exit /b %ERRORLEVEL%

:cmd_track
"%VPY%" "%DIR%\tracker.py"%ARGS%
exit /b %ERRORLEVEL%

:cmd_mail
"%VPY%" "%DIR%\local_mail_tracker.py"%ARGS%
exit /b %ERRORLEVEL%

:cmd_ui
"%VPY%" "%DIR%\ui.py"%ARGS%
exit /b %ERRORLEVEL%

:cmd_schedule
"%VPY%" "%DIR%\scheduler.py"%ARGS%
exit /b %ERRORLEVEL%

:cmd_python
"%VPY%"%ARGS%
exit /b %ERRORLEVEL%

:cmd_help
echo 用法：.\applykit.cmd ^<指令^>
echo.
echo   doctor              檢查環境與個人檔案
echo   setup               建立或修改個人檔案
echo   scan --dry-run      巡查並列出會投什麼，不送出
echo   scan                巡查後投遞
echo   track ^<子命令^>      查看或修改投遞狀態
echo   mail                讀信更新投遞階段
echo   ui                  開本機網頁介面（不會送出申請）
echo   schedule add --at HH:MM  設定每日排程（預設 --dry-run，不送出）
echo   schedule list            列出目前設定的排程
echo   schedule remove          移除排程
echo   schedule status          查看後端、模式、下次與上次執行結果
echo   python ^<檔案^>       用 applykit 的環境執行任意腳本
exit /b 0
'@

$LauncherCrlf = ($LauncherContent -replace "`r?`n", "`r`n") + "`r`n"
$Utf8NoBom = New-Object System.Text.UTF8Encoding($false)
$NeedsWrite = $true
if (Test-Path -LiteralPath $LauncherPath) {
    $ExistingBytes = [System.IO.File]::ReadAllBytes($LauncherPath)
    $ExpectedBytes = $Utf8NoBom.GetBytes($LauncherCrlf)
    if ($ExistingBytes.Length -eq $ExpectedBytes.Length) {
        $Same = $true
        for ($i = 0; $i -lt $ExpectedBytes.Length; $i++) {
            if ($ExistingBytes[$i] -ne $ExpectedBytes[$i]) {
                $Same = $false
                break
            }
        }
        if ($Same) {
            $NeedsWrite = $false
        }
    }
}
if ($NeedsWrite) {
    [System.IO.File]::WriteAllText($LauncherPath, $LauncherCrlf, $Utf8NoBom)
    Write-Ok ".\applykit.cmd 已建立"
} else {
    Write-Ok ".\applykit.cmd 已就緒"
}

# ── 5. 個人檔案 ────────────────────────────────────────
Write-Step "5/5 建立個人檔案"
$ProfilePath = Join-Path $ApplykitHome "profile.yaml"
if (Test-Path -LiteralPath $ProfilePath) {
    Write-Ok "已經有個人檔案了"
    Write-Host "    要修改：.\applykit.cmd setup" -ForegroundColor DarkGray
} else {
    Write-Host "  接下來會問你一些問題建立個人檔案。"
    Write-Host "  先準備好：PDF 履歷的路徑、求職用的 Gmail、那個信箱的應用程式密碼。" -ForegroundColor DarkGray
    Write-Host "  證件號碼不會問，這個工具不收。" -ForegroundColor DarkGray
    Write-Host ""
    $Ans = Read-Host "  現在就設定嗎？[Y/n]"
    if ($Ans -match '^[Nn]') {
        Write-Warn "跳過。之後執行：.\applykit.cmd setup"
    } else {
        & $Vpy (Join-Path $RepoDir "setup.py")
        if ($LASTEXITCODE -ne 0) {
            Write-Warn "設定沒完成，之後可以重跑：.\applykit.cmd setup"
        }
    }
}

# ── 收尾 ───────────────────────────────────────────────
Write-Host ""
Write-Host "檢查結果" -ForegroundColor White
& $Vpy (Join-Path $RepoDir "doctor.py")
$DoctorRc = $LASTEXITCODE

Write-Host ""
Write-Host "接下來" -ForegroundColor White
if ($DoctorRc -eq 0) {
    Write-Host "  先跑一次不送出的巡查，確認它挑的職缺你認得："
    Write-Host ""
    Write-Host "      .\applykit.cmd scan --dry-run"
    Write-Host ""
} else {
    Write-Host "  上面標 ✗ 的項目處理完後重跑這支安裝器，或直接："
    Write-Host ""
    Write-Host "      .\applykit.cmd doctor"
    Write-Host ""
}
