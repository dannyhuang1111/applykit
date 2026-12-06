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
