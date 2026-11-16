from __future__ import annotations

import httpx

from app.config import AppSettings, get_app_secret


def send_telegram_digest(summary_text: str, settings: AppSettings) -> tuple[bool, str]:
    """
    Push a concise One-Look briefing card to the user's private Telegram Bot chat
    so updates consolidated on a MacBook are readable on iPhone away from desk.
    """
    bot_token = get_app_secret("onelook-telegram-bot-token")
    chat_id = (settings.telegram_chat_id or "").strip()
    if not bot_token or not chat_id:
        return False, "Telegram digest skipped (bot token or chat_id not configured)"

    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    try:
        with httpx.Client(timeout=8.0) as client:
            resp = client.post(
                url,
                json={
                    "chat_id": chat_id,
                    "text": summary_text[:4000],
                    "disable_web_page_preview": True,
                },
            )
        if resp.status_code == 200:
            return True, "Pushed briefing digest to Telegram"
        return False, f"Telegram API HTTP {resp.status_code}"
    except Exception as exc:
        return False, f"Telegram push failed ({exc.__class__.__name__})"
