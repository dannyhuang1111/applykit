#!/bin/bash
# applykit 安裝器 —— 建立獨立的 Python 環境、裝相依、下載瀏覽器核心、建立個人檔案。
#
# 所有相依都裝進 ~/.applykit/venv，不會汙染系統 Python，也不會跟 conda 打架。
# 之後一律用 ./applykit 這支啟動器執行，確保用的是同一個解譯器。
# 可以重複執行，已經裝好的會跳過。
set -u

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$DIR" || exit 1

APPLYKIT_HOME="${APPLYKIT_DIR:-$HOME/.applykit}"
VENV="$APPLYKIT_HOME/venv"
VPY="$VENV/bin/python"

BOLD=$'\033[1m'; DIM=$'\033[2m'; OK=$'\033[32m'; WARN=$'\033[33m'; ERR=$'\033[31m'; OFF=$'\033[0m'
step() { printf "\n%s▸ %s%s\n" "$BOLD" "$1" "$OFF"; }
ok()   { printf "  %s✓%s %s\n" "$OK" "$OFF" "$1"; }
warn() { printf "  %s!%s %s\n" "$WARN" "$OFF" "$1"; }
die()  { printf "\n  %s✗ %s%s\n\n  %s\n\n" "$ERR" "$1" "$OFF" "$2"; exit 1; }

printf "\n%sapplykit 安裝%s\n%s全部裝在你自己的電腦上，不會上傳任何資料。%s\n" "$BOLD" "$OFF" "$DIM" "$OFF"

# ── 1. 找一個夠新的 Python 來建環境 ────────────────────
step "1/5 檢查 Python"
PY=""
for cand in python3 python3.13 python3.12 python3.11 python3.10; do
    command -v "$cand" >/dev/null 2>&1 || continue
    "$cand" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3,10) else 1)' 2>/dev/null || continue
    "$cand" -c 'import venv' 2>/dev/null || continue
    PY="$cand"; break
done
if [ -z "$PY" ]; then
    case "$(uname -s)" in
      Darwin) HINT="安裝方式（任一）：
    • 從 https://www.python.org/downloads/ 下載安裝檔，最簡單
    • 或者有 Homebrew 的話：brew install python@3.12" ;;
      *)      HINT="請從 https://www.python.org/downloads/ 安裝 Python 3.10 以上，
    安裝時記得勾選 Add Python to PATH。
    Debian/Ubuntu 另外需要：sudo apt install python3-venv" ;;
    esac
    die "找不到可用的 Python 3.10 以上（需含 venv 模組）" "$HINT"
fi
ok "$PY（$("$PY" -c 'import sys;print(".".join(map(str,sys.version_info[:3])))')）"

# ── 2. 獨立環境與相依套件 ──────────────────────────────
step "2/5 建立獨立環境並安裝套件"
mkdir -p "$APPLYKIT_HOME" || die "無法建立 $APPLYKIT_HOME" "檢查家目錄權限"
chmod 700 "$APPLYKIT_HOME" 2>/dev/null
if [ -x "$VPY" ]; then
    ok "環境已存在：$VENV"
else
    "$PY" -m venv "$VENV" || die "建立虛擬環境失敗" \
      "Debian/Ubuntu 需要先裝：sudo apt install python3-venv"
    ok "已建立 $VENV"
fi
"$VPY" -m pip install --quiet --upgrade pip >/dev/null 2>&1
if "$VPY" -m pip install --quiet --upgrade --requirement requirements.txt; then
    ok "套件已安裝"
else
    die "套件安裝失敗" "手動執行看完整錯誤：
    $VPY -m pip install -r requirements.txt"
fi

# ── 3. 瀏覽器核心 ──────────────────────────────────────
step "3/5 下載瀏覽器核心"
case "$(uname -s)" in
  Darwin) CACHE="$HOME/Library/Caches/ms-playwright" ;;
  *)      CACHE="$HOME/.cache/ms-playwright" ;;
esac
if ls "$CACHE"/chromium-* >/dev/null 2>&1; then
    ok "已經有了，跳過"
else
    printf "  %s約 150MB，第一次要等一下…%s\n" "$DIM" "$OFF"
    "$VPY" -m playwright install chromium || die "瀏覽器核心下載失敗" \
      "網路穩定後重跑：$VPY -m playwright install chromium"
    ok "Chromium 已下載"
fi

# ── 4. 啟動器 ──────────────────────────────────────────
step "4/5 建立啟動器"
cat > "$DIR/applykit" <<LAUNCHER
#!/bin/bash
# 由 install.sh 產生。固定使用 applykit 自己的 Python 環境。
set -u
DIR="\$(cd "\$(dirname "\${BASH_SOURCE[0]}")" && pwd)"
VPY="${VENV}/bin/python"
[ -x "\$VPY" ] || { echo "環境不見了，請重跑 ./install.sh"; exit 1; }
cmd="\${1:-help}"; shift 2>/dev/null || true
case "\$cmd" in
  doctor) exec "\$VPY" "\$DIR/doctor.py" "\$@" ;;
  setup)  exec "\$VPY" "\$DIR/setup.py" "\$@" ;;
  scan)   exec "\$VPY" "\$DIR/scan.py" "\$@" ;;
  schedule) exec "\$VPY" "\$DIR/scheduler.py" "\$@" ;;
  track)  exec "\$VPY" "\$DIR/tracker.py" "\$@" ;;
  mail)   exec "\$VPY" "\$DIR/local_mail_tracker.py" "\$@" ;;
  ui)     exec "\$VPY" "\$DIR/ui.py" "\$@" ;;
  python) exec "\$VPY" "\$@" ;;
  help|-h|--help)
    cat <<'USAGE'
用法：./applykit <指令>

  doctor              檢查環境與個人檔案
  setup               建立或修改個人檔案
  scan --dry-run      巡查並列出會投什麼，不送出
  scan                巡查後投遞
  schedule add --at HH:MM  設定每日排程（預設 --dry-run，不送出）
  schedule list            列出目前設定的排程
  schedule remove          移除排程
  schedule status          查看後端、模式、下次與上次執行結果
  track <子命令>      查看或修改投遞狀態
  mail                讀信更新投遞階段
  ui                  開本機網頁介面（不會送出申請）
  python <檔案>       用 applykit 的環境執行任意腳本
USAGE
    ;;
  *) echo "不認識的指令：\$cmd（試試 ./applykit help）"; exit 1 ;;
esac
LAUNCHER
chmod +x "$DIR/applykit"
ok "./applykit 已建立"

# ── 5. 個人檔案 ────────────────────────────────────────
step "5/5 建立個人檔案"
if [ -f "$APPLYKIT_HOME/profile.yaml" ]; then
    ok "已經有個人檔案了"
    printf "    %s要修改：./applykit setup%s\n" "$DIM" "$OFF"
else
    printf "  接下來會問你一些問題建立個人檔案。\n"
    printf "  %s先準備好：PDF 履歷的路徑、求職用的 Gmail、那個信箱的應用程式密碼。%s\n" "$DIM" "$OFF"
    printf "  %s證件號碼不會問，這個工具不收。%s\n\n" "$DIM" "$OFF"
    printf "  現在就設定嗎？[Y/n] "
    read -r ans
    case "${ans:-y}" in
      [Nn]*) warn "跳過。之後執行：./applykit setup" ;;
      *)     "$VPY" setup.py || warn "設定沒完成，之後可以重跑：./applykit setup" ;;
    esac
fi

# ── 收尾 ───────────────────────────────────────────────
printf "\n%s檢查結果%s\n" "$BOLD" "$OFF"
"$VPY" doctor.py
rc=$?

printf "\n%s接下來%s\n" "$BOLD" "$OFF"
if [ $rc -eq 0 ]; then
    printf "  先跑一次不送出的巡查，確認它挑的職缺你認得：\n\n      ./applykit scan --dry-run\n\n"
else
    printf "  上面標 ✗ 的項目處理完後重跑這支安裝器，或直接：\n\n      ./applykit doctor\n\n"
fi
