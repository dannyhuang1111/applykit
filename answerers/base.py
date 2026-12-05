"""開放式問答後端共用介面與輔助函式。"""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from dataclasses import dataclass

from applykit_profile import ASK_USER, ProfileError, facts_block as _profile_facts_block

_JUNK_LABEL_RE = re.compile(
    r"^[\s*:：]*$|^\d+\s*/\s*\d+$|^文字欄位$|^(radio|dropdown) question$|^question$",
    re.I,
)
_META_RE = re.compile(
    r"i (couldn'?t|could not|did not|didn'?t) find|i checked (his|your)|nothing records|no record|"
    r"\[specific|\[careers|建議選項|找不到|沒找到|没找到|這題是|这题是|這一欄|这一栏|我搜了|我沒有|我没有",
    re.I,
)
_REFERRAL_RE = re.compile(r"referr(er|ed|al)|recruitment agency|agency name|employee referral", re.I)
_ID_EXCLUDE_KEYWORDS = (
    "passport",
    "護照",
    "student id",
    "matric",
    "employee id",
    "job id",
    "tax",
    "bank",
    "apple id",
    "user id",
    "name as per",
    "as per nric",
    "as per fin",
)
_ID_KEYWORDS = (
    "nric",
    "fin number",
    "fin no",
    "unique identification number",
    "identification number",
    "identity number",
    "national id",
    "government id",
    "證件號碼",
    "证件号码",
    "唯一識別號碼",
    "唯一识别号码",
    "居留證號碼",
    "身分證字號",
)


@dataclass
class AnswerResult:
    """問答結果。needs_user=True 表示需交由使用者本人處理或確認。"""

    answer: str
    provider: str
    needs_user: bool = False
    reason: str = ""


class Answerer(ABC):
    """開放式問答後端抽象基底類別。"""

    name: str = ""

    @abstractmethod
    def is_available(self) -> bool:
        """回傳此後端目前是否可用。"""

    @abstractmethod
    def answer(
        self,
        question_text: str,
        job_info: dict | None = None,
        prompt: str = "",
    ) -> AnswerResult | None:
        """嘗試回答題目；不可用或失敗時回傳 None。"""


def try_import_answer_facts():
    """延遲匯入 answer_facts，避免尚未建立 profile.yaml 時於 import 期炸出 ProfileError。"""
    try:
        import answer_facts as af

        return af
    except Exception:
        return None


def _clean_label_fallback(s: str) -> str:
    s = (s or "").replace("\xa0", " ")
    s = re.sub(r"\s+", " ", s).strip()
    s = re.sub(r"\s*\b\d+\s*/\s*\d+\s*$", "", s)
    s = s.strip(" *:：")
    return "" if _JUNK_LABEL_RE.match(s) else s


def is_id_number_question(question_text: str) -> bool:
    """判斷題目是否要求填寫身分證／NRIC／FIN 等證件號碼。"""
    af = try_import_answer_facts()
    q = af.clean_label(question_text) if af is not None else _clean_label_fallback(question_text)
    ql = q.lower()
    if not ql:
        return False
    if _REFERRAL_RE.search(ql) or any(ex in ql for ex in _ID_EXCLUDE_KEYWORDS):
        return False
    return any(k in ql for k in _ID_KEYWORDS) or bool(re.search(r"\bfin\b", ql))


def clean_answer(raw_text: str, question_text: str) -> str:
    """優先使用 answer_facts.clean_open_answer() 清理輸出，並在無法匯入時安全降級。"""
    af = try_import_answer_facts()
    if af is not None:
        try:
            return af.clean_open_answer(raw_text, question_text)
        except Exception:
            pass

    ans = re.sub(r"<think>.*?</think>", "", raw_text or "", flags=re.S).strip().replace("**", "")
    paras = [p.strip() for p in re.split(r"\n\s*\n", ans) if p.strip()]
    has_cjk_q = bool(re.search(r"[\u3400-\u9fff]", question_text or ""))
    if not has_cjk_q:
        paras = [p for p in paras if not re.search(r"[\u3400-\u9fff]", p)]
    paras = [p for p in paras if not _META_RE.search(p)]
    return "\n\n".join(paras).strip()


def build_open_prompt(question_text: str, job_info: dict | None = None) -> str:
    """安全組裝開放式問答 prompt，保護 answer_facts.open_prompt 可能發生的 KeyError / ProfileError。"""
    job = dict(job_info or {})
    af = try_import_answer_facts()
    if af is not None:
        try:
            return af.open_prompt(question_text, job)
        except (KeyError, ProfileError, Exception):
            pass

    facts_str = ""
    try:
        facts_str = _profile_facts_block()
    except (ProfileError, Exception):
        facts_str = ""

    company = str(job.get("company") or "").strip()
    title = str(job.get("title") or "").strip()
    desc = str(job.get("description") or "")[:1200].strip()

    parts = ["你是求職申請表單的填寫助手。"]
    if company or title:
        parts.append(f"目前正在應徵「{company} - {title}」。")
    if desc:
        parts.append(f"職缺資訊如下：\n{desc}")
    if facts_str:
        parts.append(f"【候選人背景（標準答案）】：\n{facts_str}")
    parts.append(f"表單欄位題目：\n「{question_text}」")
    parts.append(
        "作答規則：\n"
        "- 用表單題目的語言作答：英文題目用英文答，中文題目用中文答。\n"
        "- 只輸出要填進欄位的值，不要解釋、不要加註解或 Markdown，不要開場白。\n"
        "- 如果是開放式問答，寫專業、具體、精簡的回答；如果其實是短欄位，只輸出那個值。\n"
        "- 事實表沒有的資訊不要編造。"
    )
    return "\n\n".join(parts)


__all__ = [
    "ASK_USER",
    "AnswerResult",
    "Answerer",
    "build_open_prompt",
    "clean_answer",
    "is_id_number_question",
    "try_import_answer_facts",
]
