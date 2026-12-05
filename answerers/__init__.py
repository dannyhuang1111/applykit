"""可抽換的開放式問答後端調度器（claude_cli / ollama / rules_only）。"""

from __future__ import annotations

from collections.abc import Iterable

import applykit_profile
from answerers.base import ASK_USER, AnswerResult, Answerer, build_open_prompt
from answerers.claude_cli import ClaudeCliAnswerer
from answerers.ollama import DEFAULT_OLLAMA_MODEL, DEFAULT_OLLAMA_URL, OllamaAnswerer
from answerers.rules_only import RulesOnlyAnswerer, evaluate_rule

DEFAULT_PROVIDERS = ["ollama", "rules_only"]


def get_answering_config(config: dict | None = None) -> dict:
    """安全讀取問答設定；profile.yaml 缺失或設定異常時降級為預設值。"""
    base = {
        "providers": list(DEFAULT_PROVIDERS),
        "ollama_model": DEFAULT_OLLAMA_MODEL,
        "ollama_url": DEFAULT_OLLAMA_URL,
    }
    raw: dict = {}
    if isinstance(config, dict):
        raw = config
    else:
        try:
            loaded = applykit_profile.answering_config()
            if isinstance(loaded, dict):
                raw = loaded
        except Exception:
            raw = {}

    if "providers" in raw and isinstance(raw["providers"], (list, tuple)):
        cleaned = [str(x).strip() for x in raw["providers"] if str(x).strip()]
        if cleaned:
            base["providers"] = cleaned
    if raw.get("ollama_model"):
        base["ollama_model"] = str(raw["ollama_model"]).strip()
    if raw.get("ollama_url"):
        base["ollama_url"] = str(raw["ollama_url"]).strip()
    return base


def _instantiate_provider(spec, cfg: dict) -> Answerer | None:
    if isinstance(spec, Answerer):
        return spec
    if not isinstance(spec, str):
        return None
    key = spec.strip().lower()
    if key == "claude_cli":
        return ClaudeCliAnswerer()
    if key == "ollama":
        return OllamaAnswerer(
            model=cfg.get("ollama_model") or DEFAULT_OLLAMA_MODEL,
            url=cfg.get("ollama_url") or DEFAULT_OLLAMA_URL,
        )
    if key == "rules_only":
        return RulesOnlyAnswerer()
    return None


def build_providers(
    providers: Iterable[str | Answerer] | None = None,
    config: dict | None = None,
) -> list[Answerer]:
    """依設定建立可用 provider 清單，安全略過未知名稱。"""
    cfg = get_answering_config(config)
    specs = cfg["providers"] if providers is None else providers
    if isinstance(specs, (str, bytes)) or not isinstance(specs, Iterable):
        specs = cfg["providers"]

    built: list[Answerer] = []
    for item in specs:
        try:
            inst = _instantiate_provider(item, cfg)
        except Exception:
            inst = None
        if inst is not None:
            built.append(inst)
    return built


def answer_question(
    question_text: str,
    job_info: dict | None = None,
    providers: Iterable[str | Answerer] | None = None,
    config: dict | None = None,
    prompt: str = "",
) -> AnswerResult:
    """依序嘗試各問答後端；規則／證件號優先，全部失敗時回傳 needs_user=True。"""
    rule_hit = evaluate_rule(question_text)
    if rule_hit is not None:
        return rule_hit

    if not (question_text or "").strip() and not (prompt or "").strip():
        return AnswerResult(
            answer="",
            provider="rules_only",
            needs_user=True,
            reason="題目為空，待使用者確認",
        )

    provider_list = build_providers(providers=providers, config=config)
    effective_prompt: str | None = prompt or None
    pending_result: AnswerResult | None = None

    for provider in provider_list:
        is_rules = isinstance(provider, RulesOnlyAnswerer) or getattr(provider, "name", "") == "rules_only"
        if not is_rules:
            try:
                if not provider.is_available():
                    continue
            except Exception:
                continue
            if effective_prompt is None:
                effective_prompt = build_open_prompt(question_text, job_info)

        try:
            res = provider.answer(
                question_text,
                job_info or {},
                prompt="" if is_rules else (effective_prompt or ""),
            )
        except Exception:
            continue

        if res is None:
            continue
        if res.answer == ASK_USER:
            return res
        if not res.needs_user and (res.answer or "").strip():
            return res
        if res.needs_user and pending_result is None:
            pending_result = res

    if pending_result is not None:
        return pending_result

    return AnswerResult(
        answer="",
        provider="none",
        needs_user=True,
        reason="無可用問答後端，待使用者確認",
    )


__all__ = [
    "ASK_USER",
    "AnswerResult",
    "Answerer",
    "ClaudeCliAnswerer",
    "DEFAULT_PROVIDERS",
    "OllamaAnswerer",
    "RulesOnlyAnswerer",
    "answer_question",
    "build_providers",
    "get_answering_config",
]
