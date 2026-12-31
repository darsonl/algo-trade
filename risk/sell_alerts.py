"""Posting a sell alert whose recommendation already exists.

Shared by both sell rules. Nobody can answer an alert nobody saw, and one left
pending would block the stock until tomorrow, so a failed post is undone.
"""
from __future__ import annotations

import logging
import sqlite3
from typing import Literal

from database import queries

logger = logging.getLogger(__name__)


async def post_sell_alert(
    bot, db_path: str, *, rec_id: int, ticker: str, send
) -> Literal["posted", "answered", "failed"]:
    """Await `send()` for the message id and save it.

    'answered' means the operator clicked before the id could be saved, which
    settles the alert. 'failed' means it was expired and the operator told.
    """
    message_id = None
    try:
        message_id = await send()
        queries.set_discord_message_id(db_path, rec_id, message_id)
        return "posted"
    except Exception as exc:
        # Expire BEFORE removing any buttons: that waits on Discord, and a
        # click could land then.
        logger.error("Could not post the sell alert for %s: %s", ticker, exc)
        try:
            if not queries.claim_recommendation(db_path, rec_id, "expired"):
                logger.info("The sell alert for %s was already answered", ticker)
                return "answered"
        except sqlite3.Error as db_exc:
            # Still pending with no message id, which the next scan replaces.
            logger.error("Could not expire the sell alert for %s: %s", ticker, db_exc)
        if message_id:
            # Posted, but its id was not saved, so it will be posted again.
            await bot.retire_sell_message(message_id)
        await bot.send_ops_alert(
            f"The sell alert for {ticker} could not be posted ({type(exc).__name__}). "
            "The next stock scan will try again."
        )
        return "failed"
