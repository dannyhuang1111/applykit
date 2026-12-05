"""Claude Code CLI (`claude -p`) 問答後端。"""

from __future__ import annotations

import re
import shutil
import subprocess

from answerers.base import AnswerResult, Answerer, build_open_prompt, clean_answer

_STDERR_ERROR_SIGNALS = (
    "limit",
    "quota",
    "rate limit",
    "ratelimit",
    "rate_limit",
    "exceeded",
    "auth",
    "額度",
    "error",
)

_STDOUT_SIGNAL_RE = re.compile(
    r"(?:"
    r"\brate[\s_-]*limit\b|"
    r"\bquota\b|"
    r"\bexceeded\b|"
    r"\blimit\b|"
    r"\bauth\b|"
    r"\bauth(?:entication|oriz\w+)\s+(?:error|fail\w*|required|invalid|denied)\b|"
    r"\bnot\s+authenticated\b|"
    r"\bunauthorized\b|"
    r"\binvalid\s+api\s+key\b|"
    r"額度|"
    r"^\s*(?:api\s+)?error\b"
    r")",
    re.I,
)


class ClaudeCliAnswerer(Answerer):
    """透過本地 `claude -p` CLI 產生開放式問答；失敗或額度不足時回傳 None。"""

    name = "claude_cli"

    def __init__(self, timeout: int = 90, claude_bin: str | None = None):
        self.timeout = timeout
        self._claude_bin = claude_bin

    def _resolve_bin(self) -> str:
        try:
            if self._claude_bin is not None:
                return str(self._claude_bin).strip()
            return (shutil.which("claude") or "").strip()
        except Exception:
            return ""

    def is_available(self) -> bool:
        return bool(self._resolve_bin())

    @staticmethod
    def _has_error_signal(stdout: str, stderr: str) -> bool:
        stderr_low = (stderr or "").lower()
        if any(sig in stderr_low for sig in _STDERR_ERROR_SIGNALS):
            return True
        if _STDOUT_SIGNAL_RE.search(stdout or ""):
            return True
        return False

    def answer(
        self,
        question_text: str,
        job_info: dict | None = None,
        prompt: str = "",
    ) -> AnswerResult | None:
        claude_bin = self._resolve_bin()
        if not claude_bin:
            return None

        effective_prompt = prompt or build_open_prompt(question_text, job_info)
        try:
            res = subprocess.run(
                [claude_bin, "-p", effective_prompt],
                capture_output=True,
                text=True,
                timeout=self.timeout,
            )
        except (subprocess.TimeoutExpired, FileNotFoundError, OSError, ValueError):
            return None
        except Exception:
            return None

        if getattr(res, "returncode", 1) != 0:
            return None

        output = (getattr(res, "stdout", "") or "").strip()
        stderr = (getattr(res, "stderr", "") or "").strip()
        if not output or self._has_error_signal(output, stderr):
            return None

        cleaned = clean_answer(output, question_text)
        if not cleaned:
            return None

        return AnswerResult(
            answer=cleaned,
            provider=self.name,
            needs_user=False,
            reason="claude_cli",
        )
