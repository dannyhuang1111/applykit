"""地區規則載入器：讀取 regions/_default.yaml 與 regions/<code_lower>.yaml。"""
from __future__ import annotations

import copy
import os
import re
import sys
from pathlib import Path
from typing import Any

import yaml

_ROOT = str(Path(__file__).resolve().parent.parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import applykit_profile  # noqa: E402

REGIONS_DIR = Path(__file__).resolve().parent
_SAFE_CODE_RE = re.compile(r"^[a-z0-9_-]+$")

_UNSET = object()
_last_env_dir: Any = _UNSET
_last_env_profile: Any = _UNSET
_last_profile_sig: Any = _UNSET


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = copy.deepcopy(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k] = _deep_merge(merged[k], v)
        else:
            merged[k] = copy.deepcopy(v)
    return merged


def _load_yaml_dict(path: Path) -> dict[str, Any]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    return data if isinstance(data, dict) else {}


def _profile_sig(path: Path) -> tuple[str, int | None, int | None]:
    try:
        st = path.stat()
        return (str(path), st.st_mtime_ns, st.st_size)
    except OSError:
        return (str(path), None, None)


def sync_profile_state() -> bool:
    """同步 APPLYKIT_DIR / APPLYKIT_PROFILE 環境變數與檔案異動，必要時使 profile 快取失效。

    回傳值為 True 代表設定路徑或檔案內容相較上次有變化。
    """
    global _last_env_dir, _last_env_profile, _last_profile_sig

    env_dir = os.environ.get("APPLYKIT_DIR")
    env_profile = os.environ.get("APPLYKIT_PROFILE")
    env_changed = False

    if _last_env_dir is _UNSET:
        _last_env_dir = env_dir
        if env_dir and Path(env_dir) != applykit_profile.APPLYKIT_DIR:
            applykit_profile.APPLYKIT_DIR = Path(env_dir)
            if not env_profile:
                applykit_profile.PROFILE_PATH = applykit_profile.APPLYKIT_DIR / "profile.yaml"
            env_changed = True
    elif env_dir != _last_env_dir:
        _last_env_dir = env_dir
        applykit_profile.APPLYKIT_DIR = Path(env_dir or (Path.home() / ".applykit"))
        if not env_profile:
            applykit_profile.PROFILE_PATH = applykit_profile.APPLYKIT_DIR / "profile.yaml"
        env_changed = True

    if _last_env_profile is _UNSET:
        _last_env_profile = env_profile
        if env_profile and Path(env_profile) != applykit_profile.PROFILE_PATH:
            applykit_profile.PROFILE_PATH = Path(env_profile)
            env_changed = True
    elif env_profile != _last_env_profile:
        _last_env_profile = env_profile
        applykit_profile.PROFILE_PATH = Path(
            env_profile or (applykit_profile.APPLYKIT_DIR / "profile.yaml")
        )
        env_changed = True

    if env_changed:
        applykit_profile._cache = None

    sig = _profile_sig(applykit_profile.PROFILE_PATH)
    if _last_profile_sig is _UNSET:
        _last_profile_sig = sig
        return env_changed

    if sig != _last_profile_sig:
        _last_profile_sig = sig
        applykit_profile._cache = None
        return True

    return env_changed


def _resolve_region_code(region_code: str | None) -> str:
    if region_code is None:
        sync_profile_state()
        try:
            return str(applykit_profile.region() or "_default").strip().lower() or "_default"
        except Exception:
            return "_default"
    return str(region_code).strip().lower() or "_default"


def load_region(region_code: str | None = None) -> dict[str, Any]:
    """載入地區規則：先讀 _default.yaml，再依安全檔名載入 <code_lower>.yaml 合併覆寫。

    若未設定地區或找不到對應 yaml（或檔名不合法），安全退回 _default，
    並標記 is_default=True 與 effective_region="_default"。
    """
    default_path = REGIONS_DIR / "_default.yaml"
    default_cfg = _load_yaml_dict(default_path)

    requested = _resolve_region_code(region_code)
    if requested == "_default" or not _SAFE_CODE_RE.fullmatch(requested):
        result = copy.deepcopy(default_cfg)
        result["requested_region"] = requested
        result["effective_region"] = "_default"
        result["is_default"] = True
        return result

    regions_root = REGIONS_DIR.resolve()
    candidate = (REGIONS_DIR / f"{requested}.yaml").resolve()
    if candidate.parent != regions_root or not candidate.is_file():
        result = copy.deepcopy(default_cfg)
        result["requested_region"] = requested
        result["effective_region"] = "_default"
        result["is_default"] = True
        return result

    override_cfg = _load_yaml_dict(candidate)
    result = _deep_merge(default_cfg, override_cfg)
    result["requested_region"] = requested
    result["effective_region"] = requested
    result["is_default"] = False
    return result
