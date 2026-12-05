#!/usr/bin/env python3
"""
地端 Gmail 求職信件自動分類與貼標籤器 (0-Token 本地自動化).

1. 透過 Gmail IMAP (應用程式密碼) 讀取求職信件。
2. 嚴格過濾無關雜訊：
   - 僅處理來自各大招募 ATS 系統 (Workday, Greenhouse, Lever, Ashby, Fuku, Shopee...)
   - 或精準匹配已投遞職缺公司名單
   - 絕不誤判科技電子報、行銷信、驗證碼
3. 本地智慧分類引擎：自動套用「求職申請/」8 大階層標籤。
4. 關聯已投遞清單：透過 tracker.py 自動向前推進投遞階段 (已投遞 -> 已讀 -> 測驗/面試 -> 錄取/未錄取)。
5. 透過 tracker.py 產生追蹤表與選配通知摘要。
"""

import email
from email.header import decode_header
import imaplib
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import time
from datetime import datetime, timedelta

# ─── applykit：個人資料一律從使用者的個人檔案讀，不寫在原始碼裡 ───
import shutil as _shutil_ak, sys as _sys_ak
from pathlib import Path as _Path_ak
_sys_ak.path.insert(0, str(_Path_ak(__file__).resolve().parent))
from applykit_profile import (  # noqa: E402,F401
    ASK_USER,
    APPLYKIT_DIR,
    ProfileError as _ProfileError_ak,
    facts as _facts_ak,
    gmail_credentials as _gmail_creds,
)


def _safe_facts() -> dict:
    """無 profile.yaml 或離線測試時安全降級為空 dict。"""
    try:
        return _facts_ak()
    except _ProfileError_ak:
        return {}


def _safe_gmail_credentials():
    """無 profile.yaml 或離線測試時安全降級，不阻斷 import 與 --help。"""
    try:
        return _gmail_creds()
    except _ProfileError_ak:
        return "", None


_F = _safe_facts()
_PHONE_NATIONAL = "".join(c for c in _F.get("手機", "") if c.isdigit())[-8:]
_FULL_NAME = f'{_F.get("First name", "")} {_F.get("Last name", "")}'.strip()
# ──────────────────────────────────────────────────────────────


# 設定全域 socket 逾時為 30 秒，防止網路中斷時 IMAP 無限卡死
socket.setdefaulttimeout(30)

BASE_DIR = Path(__file__).resolve().parent
JOBS_TG_PY = BASE_DIR / "tracker.py"
PYTHON_BIN = sys.executable

# 信箱與應用程式密碼來自個人檔案與系統鑰匙圈
_ADDR, _PW = _safe_gmail_credentials()
GMAIL_APP_PASSWORDS = {_ADDR: _PW} if (_ADDR and _PW) else {}

# 8 大標準求職標籤及其對應的 Gmail IMAP Modified UTF-7 編碼
LABEL_TO_UTF7 = {
    "求職申請/已讀": "&bEKAd3Uziss-/&XfKLgA-",
    "求職申請/招募聯繫": "&bEKAd3Uziss-/&YttS34Bvfms-",
    "求職申請/收件確認": "&bEKAd3Uziss-/&ZTZO9ni6io0-",
    "求職申請/未完成": "&bEKAd3Uziss-/&ZypbjGIQ-",
    "求職申請/未錄取": "&bEKAd3Uziss-/&ZyqTBFPW-",
    "求職申請/測驗": "&bEKAd3Uziss-/&biyaVw-",
    "求職申請/錄取": "&bEKAd3Uziss-/&kwRT1g-",
    "求職申請/面試": "&bEKAd3Uziss-/&l2KKZg-",
}

LABELS = list(LABEL_TO_UTF7.keys())

# 常見招募 ATS 系統域名白名單
KNOWN_ATS_DOMAINS = [
    "myworkday.com", "myworkdayjobs.com", "successfactors.com", "sapsf.com",
    "greenhouse.io", "greenhouse-mail.io", "lever.co", "smartrecruiters.com",
    "ashbyhq.com", "icims.com", "bamboohr.com", "workable.com", "fuku.ai",
    "darwinbox.in", "yello.co", "careers.tiktok.com", "shopee.com",
    "jobs-noreply@linkedin.com", "hackerrank.com", "codility.com",
    "hirevue.com", "talogy.com", "shl.com", "pymetrics.ai", "glints.com",
    "bwoffshore.csod.com", "talent.com", "ripplehire.com"
]

# 純粹的招募系統供應商（網域不屬於任何一家雇主）。
# 公司名只出現在正文時，只有這些寄件者才可信；shopee.com、careers.tiktok.com
# 之類的雇主自有網域不在內，否則一封 Shopee 招募信會配到內文剛好提到的別家公司。
NEUTRAL_ATS_DOMAINS = [
    "myworkday.com", "myworkdayjobs.com", "successfactors.com", "sapsf.com",
    "greenhouse.io", "greenhouse-mail.io", "lever.co", "smartrecruiters.com",
    "ashbyhq.com", "icims.com", "bamboohr.com", "workable.com", "darwinbox.in",
    "yello.co", "ripplehire.com", "csod.com", "glints.com", "talent.com",
    "hackerrank.com", "codility.com", "hirevue.com", "talogy.com", "shl.com",
    "pymetrics.ai", "mokahr.com", "breezy.hr", "jobs-noreply@linkedin.com",
]

# 標題字詞頻（第一次用到時用整份 applied-list 算）。
_TITLE_FREQ = None
_TITLE_TOKENS = {}
RARE_MAX = 3  # 出現在 <= 3 筆職缺標題裡才算稀有字


def _tokens(text):
    return {w for w in re.findall(r"[a-z0-9]+", (text or "").lower()) if len(w) > 3}


def _build_title_index(applied_jobs):
    """算出每筆職缺標題的字，以及這些字在整份清單裡的出現次數."""
    global _TITLE_FREQ, _TITLE_TOKENS
    if _TITLE_FREQ is not None:
        return
    freq = {}
    _TITLE_TOKENS = {}
    for j in applied_jobs:
        toks = _tokens(j.get("title"))
        _TITLE_TOKENS[j.get("jobId")] = toks
        for t in toks:
            freq[t] = freq.get(t, 0) + 1
    _TITLE_FREQ = freq


def _rare_hits(job, haystack):
    """這封信命中了幾個該職缺的稀有標題字。
    operations、business、software 這種到處都有的字會被詞頻擋掉."""
    toks = _TITLE_TOKENS.get(job.get("jobId")) or _tokens(job.get("title"))
    rare = [t for t in toks if (_TITLE_FREQ or {}).get(t, 0) <= RARE_MAX]
    return [t for t in rare if re.search(r"(?<!\w)" + re.escape(t) + r"(?!\w)", haystack)]


def strip_quoted(body: str) -> str:
    """砍掉引用的舊信與頁尾，只留這封信自己寫的部分."""
    cut = len(body)
    for pat in [r"\nOn .{0,80}wrote:", r"-----\s*Original Message", r"\n-{3,}\s*\n",
                r"\nFrom:\s", r"\n寄件者[:：]", r"\nUnsubscribe", r"\n取消訂閱",
                r"This email and any files transmitted"]:
        m = re.search(pat, body, re.IGNORECASE)
        if m and m.start() < cut:
            cut = m.start()
    return body[:cut]


# 絕對排除的寄件者與電子報/系統推播/在線課程平台
IGNORE_SENDERS = [
    "jobalerts-noreply@linkedin.com",
    "updates-noreply@linkedin.com",
    "invitations@linkedin.com",
    "newsletters-noreply@linkedin.com",
    "messages-noreply@linkedin.com",
    "educative.io",
    "coursera.org",
    "udemy.com",
    "datacamp.com",
    "edx.org",
    "codecademy.com",
    "kaggle.com",
    "theinformation.com",
    "substack.com",
    "medium.com",
    "tldr.tech",
    "beehiiv.com",
    "github.com",
    "googlealerts",
    "eventbrite",
    "meetup.com",
    "notifications@github.com",
    "digest"
]

IGNORE_SUBJECTS = [
    "立即應徵", "職缺將", "到期", "類似的新職缺", "正在招募",
    "看看還有誰在應徵", "驗證碼", "security code", "verification code",
    "reset your password", "confirm your email", "newsletter", "buyouts", "weekly digest",
    "course", "curriculum", "tutorial", "bootcamp", "webinar", "masterclass",
    "interview prep", "prep course", "interview questions"
]


def decode_str(header_val) -> str:
    """解碼郵件標頭 (Subject / From)."""
    if not header_val:
        return ""
    decoded_fragments = decode_header(header_val)
    parts = []
    for frag, enc in decoded_fragments:
        if isinstance(frag, bytes):
            try:
                parts.append(frag.decode(enc or "utf-8", errors="ignore"))
            except Exception:
                parts.append(frag.decode("utf-8", errors="ignore"))
        else:
            parts.append(str(frag))
    return "".join(parts).strip()


def extract_body(msg) -> str:
    """提取郵件正文文字."""
    body_parts = []
    if msg.is_multipart():
        for part in msg.walk():
            ctype = part.get_content_type()
            cdispo = str(part.get("Content-Disposition"))
            if ctype in ["text/plain", "text/html"] and "attachment" not in cdispo:
                payload = part.get_payload(decode=True)
                if payload:
                    charset = part.get_content_charset() or "utf-8"
                    try:
                        text = payload.decode(charset, errors="ignore")
                        body_parts.append(text)
                    except Exception:
                        pass
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            charset = msg.get_content_charset() or "utf-8"
            try:
                text = payload.decode(charset, errors="ignore")
                body_parts.append(text)
            except Exception:
                pass

    full_text = " ".join(body_parts)
    cleaned = re.sub(r"<[^>]+>", " ", full_text)
    return re.sub(r"\s+", " ", cleaned).strip()


def is_job_related(subject: str, sender: str, body: str, matched_job: dict) -> bool:
    """
    第一道防護牆：判定該信件是否【真正屬於求職相關】.
    排除所有科技電子報、新聞、會議活動邀請。
    """
    sender_lower = sender.lower()
    subj_lower = subject.lower()

    if any(ig in sender_lower for ig in IGNORE_SENDERS):
        return False
    if any(ig in subj_lower for ig in IGNORE_SUBJECTS):
        return False

    # 1. 寄件者來自已知招募系統
    if any(domain in sender_lower for domain in KNOWN_ATS_DOMAINS):
        return True

    # 2. 比對到已投遞職缺，而且公司訊號來自主旨或寄件者。
    #    只在正文命中（_matchSrc == "body"）的不算，否則促銷信會靠自己的誤配取得通行證。
    if matched_job and str(matched_job.get("_matchSrc", "")).startswith(("subject", "sender")):
        return True

    # 3. 主旨明確為求職應徵 (而非正文裡偶爾提到一個單詞)
    explicit_job_subjects = [
        "application", "applied", "applying", "internship application",
        "candidacy", "interview with", "assessment invitation",
        "應徵", "面試", "錄取", "感謝應徵", "求職"
    ]
    if any(term in subj_lower for term in explicit_job_subjects):
        return True

    return False


def classify_email(subject: str, sender: str, body: str, matched_job: dict) -> str:
    """
    第二道分類器：在確認為求職信後，細分至 8 大求職標籤之一.
    """
    if not is_job_related(subject, sender, body, matched_job):
        return None

    text_lower = f"{subject} {sender} {body[:2500]}".lower()
    # 判斷面試／拒信只看這封信自己寫的開頭，不看引用的舊信、免責聲明與頁尾
    head_lower = f"{subject} {strip_quoted(body)[:800]}".lower()

    # 排除面試準備課程、教學與模擬題
    if any(k in text_lower for k in ["interview prep", "prep course", "interview questions", "acing the interview", "course on", "new interview prep"]):
        return None

    # 判斷是否為申請收件確認中的假設語句 (如 "if there is a good match, we will be in touch to schedule an interview")
    is_conditional_interview = any(k in text_lower for k in [
        "in touch to schedule an interview", "contact you for an interview",
        "if shortlisted", "shortlisted candidates", "if there is a good match",
        "will be in touch if", "if selected, we will", "if your qualifications match"
    ])
    has_received_subject = any(k in subject.lower() for k in [
        "received your application", "thank you for applying", "thanks for applying",
        "application confirmation", "acknowledgement", "已傳送到", "確認收到", "submitted successfully",
        "application was sent to", "your application was sent"
    ])

    # 1. 面試 (最高優先，需為真正的雇主面試邀請)
    real_interview_invites = [
        "invitation to interview", "invite you to an interview", "invited to interview",
        "like to invite you for an interview", "pleased to invite you to an interview",
        "schedule your interview", "interview confirmation", "面試邀約", "面試時間", "安排面試"
    ]
    # "interview for" / "interview with" 太弱：收件確認信裡常寫
    # "we will arrange an interview with the hiring manager"，所以降級到一般訊號
    general_interview_signals = [
        "interview", "chat with", "schedule a call", "first round", "virtual interview",
        "interview for", "interview with"
    ]

    is_real_interview = False
    if any(sig in head_lower for sig in real_interview_invites):
        is_real_interview = True
    elif any(sig in head_lower for sig in general_interview_signals) and not is_conditional_interview and not has_received_subject:
        is_real_interview = True

    if is_real_interview:
        if "unfortunately" not in head_lower and "not moving forward" not in head_lower:
            return "求職申請/面試"

    # 2. 測驗 (線上測試/Code Assessment)
    assessment_signals = [
        "assessment", "hackerrank", "codility", "hirevue", "shl", "pymetrics",
        "online test", "coding challenge", "take-home assessment", "online assessment"
    ]
    if any(sig in text_lower for sig in assessment_signals):
        return "求職申請/測驗"

    # 3. 錄取 (Offer)
    offer_signals = ["congratulations", "offer letter", "job offer", "formal offer", "錄取通知", "實習錄取"]
    if any(sig in text_lower for sig in offer_signals) and "offer" in text_lower:
        return "求職申請/錄取"

    # 4. 未錄取 (拒信)
    rejection_signals = [
        "unfortunately", "not moving forward", "other candidates", "will not be progressing",
        "decided not to proceed", "pursuing other candidates", "regret to inform",
        "email_jobs_application_rejected", "很遺憾", "未錄取", "遺憾地通知"
    ]
    is_rejection = False
    if has_received_subject:
        # 收件確認信內常有 "while we appreciate every application, unfortunately we cannot respond..." 等免責條款
        strict_rejection_signals = [
            "not moving forward with your", "will not be progressing with",
            "decided not to proceed with", "pursuing other candidates", "regret to inform you",
            "unable to offer you an interview", "not selected for an interview"
        ]
        if any(sig in head_lower for sig in strict_rejection_signals):
            is_rejection = True
    else:
        if any(sig in head_lower for sig in rejection_signals):
            is_rejection = True

    # 拒信一定要配到具體職缺，而且公司訊號不能只來自正文。
    # 「某處出現 unfortunately」不足以把一筆投遞判死。
    if is_rejection and not (matched_job and str(matched_job.get("_matchSrc", "")).startswith(("subject", "sender"))):
        is_rejection = False

    if is_rejection:
        return "求職申請/未錄取"

    # 5. 已讀 (被查看履歷)
    viewed_signals = [
        "application was viewed", "resume downloaded", "application viewed",
        "已查看您的應徵資料", "已下載履歷", "已查看應徵資料"
    ]
    if any(sig in text_lower for sig in viewed_signals):
        return "求職申請/已讀"

    # 6. 收件確認 (最常見)
    received_signals = [
        "application received", "thank you for applying", "we've received your application",
        "we have received your application", "acknowledgement of job application",
        "application confirmation", "thanks for applying", "your application has been received",
        "您的應徵資料已傳送到", "確認收到您的應徵", "感謝您的申請", "submitted your application",
        "application has been submitted successfully", "your application was sent to", "application was sent to"
    ]
    if any(sig in text_lower for sig in received_signals) or has_received_subject:
        return "求職申請/收件確認"

    # 7. 未完成 (申請未送出提醒)
    incomplete_signals = ["incomplete application", "finish your application", "complete your application", "未完成申請"]
    if any(sig in text_lower for sig in incomplete_signals):
        return "求職申請/未完成"

    # 8. 招募聯繫 (HR / 獵頭主動來信)
    recruiting_signals = [
        "came across your profile", "interested in your background", "recruitment team",
        "talent acquisition", "詢問意願", "internship availability", "next steps",
        "internship opportunity"
    ]
    if any(sig in text_lower for sig in recruiting_signals):
        return "求職申請/招募聯繫"

    return None


def get_applied_jobs() -> list:
    """呼叫 tracker.py applied-list 取得已投遞的追蹤清單."""
    try:
        res = subprocess.run([PYTHON_BIN, str(JOBS_TG_PY), "applied-list"], capture_output=True, text=True, check=True)
        return json.loads(res.stdout)
    except Exception as e:
        print(f"取得 applied-list 失敗: {e}")
        return []


def match_applied_job(subject: str, sender: str, body: str, applied_jobs: list):
    """
    把郵件對應到 applied-list 中的特定職缺。

    公司訊號只有三種來源，依可信度排序；都沒有就不配，不猜：
      1. 主旨出現公司名        -> src="subject"
      2. 寄件者網域出現公司名  -> src="sender"
      3. 寄件者是中立 ATS 供應商，公司名出現在（去掉引用與頁尾的）正文
         -> src="body"，且必須再命中該職缺的稀有標題字

    同一家公司有多筆職缺時，用稀有標題字挑出最像的那一筆。
    """
    _build_title_index(applied_jobs)

    subj_lower = (subject or "").lower()
    sender_lower = (sender or "").lower()

    # 寄件者去掉 ATS 系統網域，避免 Seagate.SAPSuccessFactors@sap.com 誤配到 SAP
    clean_sender = sender_lower
    for ats in KNOWN_ATS_DOMAINS:
        clean_sender = clean_sender.replace(ats, "")

    body_head = strip_quoted(body or "")[:2500].lower()
    haystack = f"{subj_lower} {clean_sender} {body_head}"
    neutral = any(d in sender_lower for d in NEUTRAL_ATS_DOMAINS)

    def aliases(raw_company: str) -> list:
        if not raw_company:
            return []
        out = [raw_company.lower().strip()]
        eng = re.sub(r"[\u4e00-\u9fa5（\(\)）\/\-]", " ", raw_company).strip().lower()
        if len(eng) >= 3 and eng not in out:
            out.append(eng)
        return [a for a in out if len(a) >= 3 and a not in ("the", "and", "ltd", "inc")]

    def hit(alias, text, is_sender=False):
        if not text:
            return False
        if alias == "univers" and "university" in text:
            text = re.sub(r"\buniversity\b", "", text)
        if re.search(r"(?<!\w)" + re.escape(alias) + r"(?!\w)", text):
            return True
        # LinkedIn 中文模板「您的<公司><職稱>應徵進度」會把公司名和職稱黏成一串，
        # 右邊的字界永遠對不上。只在認出這個模板時才放寬。
        if re.search(r"應徵進度|您的|感謝您應徵", text) and \
           re.search(r"(?<![0-9a-z])" + re.escape(alias), text):
            return True
        # 寄件者網域：公司名當網域標籤的前綴（certis -> certisgroup.com）。
        # 限 5 字以上，避免 ey、sap 這種短名把別家公司吃掉。
        if is_sender and len(alias) >= 5:
            for tok in re.split(r"[^0-9a-z]+", text):
                if tok.startswith(alias):
                    return True
        return False

    def title_score(job):
        """標題字命中度，用詞頻倒數加權：稀有字權重大，operations 這種字幾乎沒分."""
        toks = _TITLE_TOKENS.get(job.get("jobId")) or _tokens(job.get("title"))
        s = 0.0
        for t in toks:
            if re.search(r"(?<!\w)" + re.escape(t) + r"(?!\w)", haystack):
                s += 1.0 / max(1, (_TITLE_FREQ or {}).get(t, 1))
        return s

    def pick(cands, src):
        """同一輪裡挑最像的那一筆職缺."""
        if not cands:
            return None
        if len(cands) == 1:
            only = cands[0]
            # 公司名只在正文時，一定要有稀有標題字背書
            if src == "body" and not _rare_hits(only, haystack):
                return None
            only["_matchSrc"] = src
            return only

        scored = sorted(cands, key=title_score, reverse=True)
        best, top = scored[0], title_score(scored[0])
        runner = title_score(scored[1])

        if top > 0 and top > runner:
            best["_matchSrc"] = src
            return best

        # 分數為 0 或並列：公司對但分不出職缺。
        if src == "body":
            return None
        best = sorted([j for j in scored if title_score(j) >= top],
                      key=lambda j: j.get("appliedAt") or "", reverse=True)[0]
        best["_matchSrc"] = src + "-weak"
        return best

    for how, text in (("subject", subj_lower), ("sender", clean_sender)):
        cands = [j for j in applied_jobs
                 if any(hit(a, text, is_sender=(how == "sender"))
                        for a in aliases((j.get("company") or "").strip()))]
        got = pick(cands, how)
        if got:
            return got

    if neutral:
        cands = [j for j in applied_jobs
                 if any(hit(a, body_head) for a in aliases((j.get("company") or "").strip()))]
        got = pick(cands, "body")
        if got:
            return got

    return None


def sync_stage_to_tracker(job: dict, label: str, subject: str):
    """如果信件代表階段推進，更新追蹤紀錄."""
    stage_mapping = {
        "求職申請/已讀": "已讀",
        "求職申請/測驗": "測驗",
        "求職申請/面試": "面試",
        "求職申請/錄取": "錄取",
        "求職申請/未錄取": "未錄取"
    }
    new_stage = stage_mapping.get(label)
    if not new_stage:
        return

    curr_stage = job.get("stage") or "已投遞"
    stages_order = ["已投遞", "已讀", "測驗", "面試", "錄取", "未錄取", "撤回"]

    try:
        curr_idx = stages_order.index(curr_stage)
    except ValueError:
        curr_idx = 0

    try:
        new_idx = stages_order.index(new_stage)
    except ValueError:
        new_idx = 0

    # 已經走到測驗／面試／錄取的職缺，不接受一封信直接降級成未錄取。
    # 真的被拒也可能是其中一個職缺而不是這一筆，交給人工確認。
    if new_stage == "未錄取" and curr_stage in ("測驗", "面試", "錄取"):
        print(f"  !! 跳過降級：{job.get('company')} - {job.get('title')} 現在是【{curr_stage}】，"
              f"收到看似拒信的「{subject[:40]}」，需人工確認")
        return

    if new_stage == "未錄取" or new_idx > curr_idx:
        jid = job.get("jobId")
        note = f"Gmail 收到「{label.split('/')[-1]}」通知信：{subject[:40]}"
        print(f"  -> 推進職缺 {job.get('company')} - {job.get('title')} 至 【{new_stage}】")
        for attempt in range(2):
            try:
                subprocess.run([PYTHON_BIN, str(JOBS_TG_PY), "track", str(jid), new_stage, note], check=False, timeout=15)
                break
            except Exception:
                time.sleep(2)


def ensure_labels_exist(mail):
    """確保信箱中存在所有 8 大標籤."""
    try:
        res, mailboxes = mail.list()
        existing = [mb.decode("utf-8", errors="ignore") for mb in mailboxes]
        for label, utf7_name in LABEL_TO_UTF7.items():
            if utf7_name not in str(existing):
                try:
                    mail.create(f'"{utf7_name}"')
                except Exception:
                    pass
    except Exception:
        pass


def process_account(email_addr: str, password: str, applied_jobs: list) -> dict:
    """處理單一 Gmail 帳號的郵件分類與貼標籤."""
    clean_pwd = password.strip().replace(" ", "")
    print(f"\n==================================================")
    print(f"開始處理信箱: {email_addr}")
    print(f"==================================================")

    stats = {label: 0 for label in LABELS}
    action_items = []

    mail = None
    # 預防休眠喚醒時 Wi-Fi / DNS 尚未連線，最多重試 12 次 (每次間隔 4 秒，共緩衝約 50 秒)
    for attempt in range(1, 13):
        try:
            mail = imaplib.IMAP4_SSL("imap.gmail.com", 993)
            mail.login(email_addr, clean_pwd)
            print("  -> 成功登入 Gmail IMAP！")
            break
        except Exception as e:
            if attempt < 12:
                print(f"  [連線等待] 嘗試 {attempt}/12 失敗 ({e})，等待網路與 DNS 就緒 (4秒後重試)...")
                time.sleep(4)
            else:
                print(f"  ❌ 登入失敗: {e}")
                return {"stats": stats, "actions": action_items, "error": str(e)}

    ensure_labels_exist(mail)
    mail.select("INBOX")

    # 搜尋近 14 天所有信件 (不分已讀/未讀)，避免因使用者在手機或網頁已點開而漏掉
    since_date = (datetime.now() - timedelta(days=14)).strftime("%d-%b-%Y")
    status, data = mail.search(None, f'(SINCE "{since_date}")')
    if status != "OK" or not data[0]:
        print("  -> 近 14 天內無信件。")
        mail.logout()
        return {"stats": stats, "actions": action_items}

    msg_ids = data[0].split()
    print(f"  -> 找到 {len(msg_ids)} 封近 14 天信件，批次檢查標籤狀態...")

    # 批次快速抓取 X-GM-LABELS，秒級略過已貼過「求職申請/」標籤之歷史信件
    unlabeled_mids = []
    try:
        res, label_data = mail.fetch(b",".join(msg_ids), "(X-GM-LABELS)")
        if res == "OK":
            for item in label_data:
                text = item.decode("utf-8", errors="ignore") if isinstance(item, bytes) else (item[0].decode("utf-8", errors="ignore") if isinstance(item, tuple) else "")
                if not text:
                    continue
                mid = text.split()[0]
                if any(utf7 in text for utf7 in LABEL_TO_UTF7.values()) or "&bEKAd3Uziss-" in text:
                    continue
                unlabeled_mids.append(mid.encode("ascii"))
        else:
            unlabeled_mids = msg_ids
    except Exception as e:
        print(f"  [提示] 批次讀取標籤異常 ({e})，切換為逐筆檢查...")
        unlabeled_mids = msg_ids

    print(f"  -> 排除已貼標信件後，尚有 {len(unlabeled_mids)} 封待檢查信件，開始分析分類...")

    for mid in unlabeled_mids:
        try:
            # 抓取信件標頭、正文與標籤
            res, fetch_data = mail.fetch(mid, "(X-GM-LABELS RFC822.HEADER BODY.PEEK[TEXT])")
            if res != "OK":
                continue

            raw_header = b""
            raw_body = b""
            existing_labels = ""

            for item in fetch_data:
                if isinstance(item, tuple):
                    if len(item) > 0 and isinstance(item[0], bytes):
                        existing_labels += item[0].decode("utf-8", errors="ignore")
                    if b"HEADER" in item[0]:
                        raw_header = item[1]
                    elif b"BODY" in item[0] or b"TEXT" in item[0]:
                        raw_body = item[1]
                elif isinstance(item, bytes):
                    existing_labels += item.decode("utf-8", errors="ignore")

            # 再次檢查是否已貼過任何「求職申請/」標籤
            if any(utf7 in existing_labels for utf7 in LABEL_TO_UTF7.values()) or "&bEKAd3Uziss-" in existing_labels:
                continue

            msg = email.message_from_bytes(raw_header)
            subject = decode_str(msg.get("Subject", ""))
            sender = decode_str(msg.get("From", ""))
            body = raw_body.decode("utf-8", errors="ignore")[:3000]

            # 比對已投遞清單
            matched_job = match_applied_job(subject, sender, body, applied_jobs)

            # 嚴格智慧分類
            label = classify_email(subject, sender, body, matched_job)
            if not label:
                continue

            print(f"  [分類命中] 「{subject[:40]}」 => 【{label}】")
            
            # 使用 Gmail IMAP 原生指令加上標籤
            utf7_label = LABEL_TO_UTF7[label]
            mail.store(mid, "+X-GM-LABELS", f"({utf7_label})")
            stats[label] += 1

            # 更新進度
            if matched_job:
                sync_stage_to_tracker(matched_job, label, subject)

            # 需本人處理的重大通知列入提醒 (面試、測驗、錄取、未完成)
            if label in ["求職申請/面試", "求職申請/測驗", "求職申請/錄取", "求職申請/未完成"]:
                action_items.append(f"{label.split('/')[-1]}: {subject[:40]} (寄件者: {sender[:20]})")

        except Exception as e:
            pass

    mail.logout()
    return {"stats": stats, "actions": action_items}


def main():
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] 啟動地端 Gmail 求職信件自動分類與貼標籤...")

    applied_jobs = get_applied_jobs()
    print(f"目前追蹤中的已投遞職缺數: {len(applied_jobs)} 筆")

    total_stats = {label: 0 for label in LABELS}
    all_actions = []

    for email_addr, pwd in GMAIL_APP_PASSWORDS.items():
        if not pwd or pwd.strip() == "":
            print(f"略過尚未配置密碼的信箱: {email_addr}")
            continue
        res = process_account(email_addr.strip(), pwd.strip(), applied_jobs)
        for k, v in res.get("stats", {}).items():
            total_stats[k] += v
        all_actions.extend(res.get("actions", []))

    # 更新本地追蹤表
    try:
        subprocess.run([PYTHON_BIN, str(JOBS_TG_PY), "tracker"], check=False)
    except Exception:
        pass

    # 發送選配通知統計報告 (若有貼標籤)
    labeled_summary = [f"{k.split('/')[-1]} {v}" for k, v in total_stats.items() if v > 0]
    if labeled_summary:
        summary_msg = f"信箱標籤：{ '、'.join(labeled_summary) }"
        if all_actions:
            summary_msg += f"；要你處理：{ ' | '.join(all_actions[:3]) }"
        print(f"\n通知摘要: {summary_msg}")
        subprocess.run([PYTHON_BIN, str(JOBS_TG_PY), "say", summary_msg], check=False)
    else:
        print("\n本輪巡查無新增需貼標籤之信件。")

    print(f"\n[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] 地端信件貼標籤與追蹤流程完畢！")


if __name__ == "__main__":
    import argparse

    argparse.ArgumentParser(description="地端 Gmail 求職信件自動分類與貼標籤器").parse_args()
    main()
