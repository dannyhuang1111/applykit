"""本機 Ollama HTTP API 問答後端。"""

from __future__ import annotations

import json
import urllib.error
import urllib.request

import applykit_profile
from answerers.base import AnswerResult, Answerer, build_open_prompt, clean_answer

DEFAULT_OLLAMA_MODEL = "qwen3:8b"
DEFAULT_OLLAMA_URL = "http://localhost:11434/api/generate"


class OllamaAnswerer(Answerer):
    """透過本機 Ollama `/api/generate` 產生開放式問答；未啟動或異常時回傳 None。"""

    name = "ollama"

    def __init__(
        self,
        model: str | None = None,
        url: str | None = None,
        timeout: int = 60,
    ):
        self._model = model
        self._url = url
        self.timeout = timeout

    def _config_values(self) -> tuple[str, str]:
        cfg_model = DEFAULT_OLLAMA_MODEL
        cfg_url = DEFAULT_OLLAMA_URL
        if self._model is None or self._url is None:
            try:
                cfg = applykit_profile.answering_config() or {}
                if cfg.get("ollama_model"):
                    cfg_model = str(cfg["ollama_model"]).strip()
                if cfg.get("ollama_url"):
                    cfg_url = str(cfg["ollama_url"]).strip()
            except Exception:
                pass
        model = cfg_model if self._model is None else str(self._model).strip()
        url = cfg_url if self._url is None else str(self._url).strip()
        return model, url

    @property
    def model(self) -> str:
        return self._config_values()[0]

    @property
    def url(self) -> str:
        return self._config_values()[1]

    def is_available(self) -> bool:
        model, url = self._config_values()
        return bool(model) and url.startswith(("http://", "https://"))

    def answer(
        self,
        question_text: str,
        job_info: dict | None = None,
        prompt: str = "",
    ) -> AnswerResult | None:
        model, url = self._config_values()
        if not model or not url.startswith(("http://", "https://")):
            return None

        effective_prompt = prompt or build_open_prompt(question_text, job_info)
        payload = {
            "model": model,
            "prompt": effective_prompt,
            "stream": False,
            "think": False,
            "options": {"temperature": 0.3},
        }
        try:
            req = urllib.request.Request(
                url,
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw_body = resp.read()
                if isinstance(raw_body, bytes):
                    raw_body = raw_body.decode("utf-8", errors="replace")
                data = json.loads(raw_body)
        except (
            urllib.error.URLError,
            urllib.error.HTTPError,
            TimeoutError,
            OSError,
            json.JSONDecodeError,
            UnicodeDecodeError,
            ValueError,
            TypeError,
        ):
            return None
        except Exception:
            return None

        if not isinstance(data, dict) or data.get("error"):
            return None

        raw_ans = data.get("response", "")
        if not isinstance(raw_ans, str) or not raw_ans.strip():
            return None

        cleaned = clean_answer(raw_ans, question_text)
        if not cleaned:
            return None

        return AnswerResult(
            answer=cleaned,
            provider=self.name,
            needs_user=False,
            reason=f"ollama:{model}",
        )
