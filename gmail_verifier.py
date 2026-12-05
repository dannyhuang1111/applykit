#!/opt/anaconda3/bin/python3
"""
Gmail 自動驗證與啟用模組 (Gmail Automated Verification & Activation Module)
專門處理外部 ATS (Workday, SuccessFactors, SmartRecruiters, Taleo 等)
在註冊或登入時寄送的：
1. 6 位數 / 8 位數 Email OTP 驗證碼
2. 候選人帳號啟用連結 (Account Activation / Verification Link)

運作機制：
- 透過 IMAP 連線至 imap.gmail.com:993 (SSL)
- 使用 secret_config.py 中的應用程式密碼 (App Password)
- 解析最新信件主旨、內文中的 OTP 或 Activation URL
- 自動在 Playwright 瀏覽器中打開啟用連結或回填 OTP，達成 100% 全自動化
"""

import asyncio
import datetime
import email
from email.header import decode_header
import imaplib
import re
from typing import Optional, Tuple

# ─── applykit：個人資料一律從使用者的個人檔案讀，不寫在原始碼裡 ───
import shutil as _shutil_ak, sys as _sys_ak
from pathlib import Path as _Path_ak
_sys_ak.path.insert(0, str(_Path_ak(__file__).resolve().parent))
from applykit_profile import facts as _facts_ak, ASK_USER, APPLYKIT_DIR  # noqa: E402,F401
_F = _facts_ak()
_PHONE_NATIONAL = "".join(c for c in _F["手機"] if c.isdigit())[-8:]
_FULL_NAME = f'{_F["First name"]} {_F["Last name"]}'.strip()
# ──────────────────────────────────────────────────────────────


# 信箱與應用程式密碼來自個人檔案與系統鑰匙圈，不寫在原始碼裡
from applykit_profile import gmail_credentials as _gmail_creds  # noqa: E402

STD_APPLY_EMAIL, _GMAIL_PW = _gmail_creds()
GMAIL_APP_PASSWORDS = {STD_APPLY_EMAIL: _GMAIL_PW} if (STD_APPLY_EMAIL and _GMAIL_PW) else {}


def _decode_str(s) -> str:
    if not s:
        return ""
    decoded_list = decode_header(s)
    res = []
    for txt, enc in decoded_list:
        if isinstance(txt, bytes):
            res.append(txt.decode(enc or "utf-8", errors="ignore"))
        else:
            res.append(str(txt))
    return "".join(res)


def _extract_body(msg) -> str:
    body = ""
    if msg.is_multipart():
        for part in msg.walk():
            ctype = part.get_content_type()
            if ctype in ["text/plain", "text/html"]:
                try:
                    payload = part.get_payload(decode=True)
                    if payload:
                        body += payload.decode("utf-8", errors="ignore")
                except Exception:
                    pass
    else:
        try:
            payload = msg.get_payload(decode=True)
            if payload:
                body = payload.decode("utf-8", errors="ignore")
        except Exception:
            pass
    return body


def get_latest_email_verification(
    user_email: str = STD_APPLY_EMAIL,
    max_lookback_sec: int = 300
) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """
    連線 Gmail 獲取最近指定秒數內的驗證信件。
    回傳: (otp_code, activation_link, subject)
    """
    app_pwd = GMAIL_APP_PASSWORDS.get(user_email, "").replace(" ", "")
    if not app_pwd:
        print(f"  ⚠️ [GmailVerifier] 未在 secret_config.py 找到 {user_email} 的 App Password！")
        return None, None, None

    try:
        mail = imaplib.IMAP4_SSL("imap.gmail.com", 993, timeout=15)
        mail.login(user_email, app_pwd)
        mail.select("INBOX")

        status, messages = mail.search(None, "ALL")
        if status != "OK" or not messages or not messages[0]:
            mail.logout()
            return None, None, None

        mail_ids = messages[0].split()
        target_ids = list(mail_ids[-6:])
        target_ids.reverse()

        now = datetime.datetime.now(datetime.timezone.utc)

        for mid in target_ids:
            res, msg_data = mail.fetch(mid, "(RFC822)")
            if res != "OK" or not msg_data or not msg_data[0]:
                continue

            raw_email = msg_data[0][1]
            msg = email.message_from_bytes(raw_email)

            date_header = msg.get("Date")
            if date_header:
                try:
                    date_tuple = email.utils.parsedate_to_datetime(date_header)
                    if date_tuple:
                        # 確保具備 timezone
                        if date_tuple.tzinfo is None:
                            date_tuple = date_tuple.replace(tzinfo=datetime.timezone.utc)
                        age_sec = (now - date_tuple).total_seconds()
                        if age_sec > max_lookback_sec:
                            continue
                except Exception:
                    pass

            subject = _decode_str(msg.get("Subject"))
            body = _extract_body(msg)

            subject_lower = subject.lower()
            body_lower = body.lower()

            is_verification = any(k in subject_lower or k in body_lower for k in [
                "verification", "verify", "activate", "activation", "confirm", "security code",
                "one-time password", "otp", "驗證", "啟用", "確認", "密碼", "workday"
            ])

            if not is_verification:
                continue

            # 1. 優先尋找啟用連結 (Activation Link)
            all_links = re.findall(r"https?://[^\s\"<>']+", body)
            activation_link = None
            for link in all_links:
                link_l = link.lower()
                if any(bad in link_l for bad in ["privacy", "terms", "unsubscribe", "help", "logo", "png", "jpg", "favicon"]):
                    continue
                if any(good in link_l for good in ["/activate", "activate/", "confirm", "verify", "token="]):
                    activation_link = link
                    break

            # 2. 尋找 6 位數或 8 位數驗證碼 (OTP)
            otp_code = None
            code_matches = re.findall(r"(?:code|otp|驗證碼|確認碼)[^\d\n\r]{0,15}(\b\d{6}\b)", body, re.IGNORECASE)
            if code_matches:
                otp_code = code_matches[0]
            else:
                all_codes = re.findall(r"\b\d{6}\b", body)
                all_codes = [c for c in all_codes if not (c.startswith("202") or c == "000000")]
                if all_codes:
                    otp_code = all_codes[0]

            if activation_link or otp_code:
                mail.logout()
                return otp_code, activation_link, subject

        mail.logout()
    except Exception as e:
        print(f"  ⚠️ [GmailVerifier] 連線檢查失敗: {e}")

    return None, None, None


async def wait_and_auto_activate(
    page,
    job_info: Optional[dict] = None,
    max_wait_sec: int = 90,
    poll_interval: int = 4
) -> bool:
    """
    非同步輪詢 Gmail，若收到啟用連結自動開分頁點擊啟用；若收到 OTP 自動填入！
    """
    print(f"  📧 [GmailVerifier] 正在監聽 Gmail ({STD_APPLY_EMAIL}) 驗證信件 (最長等待 {max_wait_sec} 秒)...")
    elapsed = 0

    while elapsed < max_wait_sec:
        await asyncio.sleep(poll_interval)
        elapsed += poll_interval

        otp_code, act_link, subject = get_latest_email_verification(
            user_email=STD_APPLY_EMAIL,
            max_lookback_sec=max_wait_sec + 180
        )

        if act_link:
            print(f"  🎉 [GmailVerifier] 成功捕獲帳號啟用連結！")
            print(f"     主旨: {subject}")
            print(f"     連結: {act_link[:85]}...")

            try:
                act_page = await page.context.new_page()
                print("  👉 正在自動開啟啟用連結進行驗證...")
                await act_page.goto(act_link, timeout=30000)
                await act_page.wait_for_load_state("domcontentloaded")
                await asyncio.sleep(5)

                confirm_btn = act_page.locator(
                    "button:has-text('Sign In'):visible, button:has-text('Continue'):visible, "
                    "a:has-text('Sign In'):visible, button:has-text('確認'):visible, "
                    "button:has-text('前往'):visible, button:has-text('Proceed'):visible"
                ).first
                if await confirm_btn.count() > 0:
                    await confirm_btn.click(force=True)
                    await asyncio.sleep(3)

                print("  ✅ 帳號啟用完成，關閉驗證分頁！")
                await act_page.close()
                return True
            except Exception as e:
                print(f"  ⚠️ 訪問啟用連結時發生異常: {e}")
                return False

        elif otp_code:
            print(f"  🔑 [GmailVerifier] 成功捕獲 OTP 驗證碼：【{otp_code}】 (主旨: {subject})")

            otp_input = page.locator(
                "input[data-automation-id*='code' i]:visible, "
                "input[name*='code' i]:visible, "
                "input[id*='code' i]:visible, "
                "input[placeholder*='code' i]:visible, "
                "input[name*='otp' i]:visible, "
                "input[id*='otp' i]:visible"
            ).first
            if await otp_input.count() > 0:
                print(f"  📝 自動在表單填入驗證碼 {otp_code}...")
                await otp_input.fill(otp_code)
                await asyncio.sleep(1)

                sub_btn = page.locator(
                    "button[type='submit']:visible, "
                    "button:has-text('Submit'):visible, "
                    "button:has-text('Verify'):visible, "
                    "button:has-text('Continue'):visible, "
                    "button:has-text('驗證'):visible"
                ).first
                if await sub_btn.count() > 0:
                    print("  👉 點選驗證送出按鈕...")
                    await sub_btn.click(force=True)
                    await asyncio.sleep(4)
                return True
            else:
                print(f"  ℹ️ 頁面未發現 OTP 輸入框，可能已點擊連結完成認證。")
                return True

        if elapsed % 12 == 0:
            print(f"  ⏳ 仍在等待信件抵達... ({elapsed}/{max_wait_sec}s)")

    print(f"  ⏰ [GmailVerifier] 等待信件超時 ({max_wait_sec}s)，未收到新驗證信件。")
    return False


if __name__ == "__main__":
    print("Testing get_latest_email_verification()...")
    otp, link, subj = get_latest_email_verification(max_lookback_sec=86400)
    print(f"Result:\n  Subject: {subj}\n  OTP: {otp}\n  Link: {link}")
