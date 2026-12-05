"""純規則問答後端：僅依賴 answer_facts.rule_text()，絕不呼叫外部 CLI 或 LLM。"""

from __future__ import annotations

from answerers.base import (
    ASK_USER,
    AnswerResult,
    Answerer,
    is_id_number_question,
    try_import_answer_facts,
)


class RulesOnlyAnswerer(Answerer):
    """只使用確定性規則作答；答不出來時標記為待使用者確認。"""

    name = "rules_only"

    def is_available(self) -> bool:
        return True

    def answer(
        self,
        question_text: str,
        job_info: dict | None = None,
        prompt: str = "",
    ) -> AnswerResult:
        if is_id_number_question(question_text):
            return AnswerResult(
                answer=ASK_USER,
                provider=self.name,
                needs_user=True,
                reason="需使用者本人輸入（證件號碼）",
            )

        af = try_import_answer_facts()
        rule = None
        if af is not None:
            try:
                rule = af.rule_text(question_text)
            except Exception:
                rule = None

        if rule:
            if isinstance(rule, (tuple, list)):
                val = str(rule[0] or "") if len(rule) >= 1 else ""
                reason = str(rule[1] or "") if len(rule) >= 2 else ""
            else:
                val = str(rule or "")
                reason = ""

            if val == ASK_USER:
                return AnswerResult(
                    answer=ASK_USER,
                    provider=self.name,
                    needs_user=True,
                    reason=reason or "需使用者本人輸入（證件號碼）",
                )
            if val.strip():
                return AnswerResult(
                    answer=val,
                    provider=self.name,
                    needs_user=False,
                    reason=reason or "rules_only",
                )

        return AnswerResult(
            answer="",
            provider=self.name,
            needs_user=True,
            reason="rules_only: 待使用者確認",
        )
