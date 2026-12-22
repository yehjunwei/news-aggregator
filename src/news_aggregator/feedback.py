"""使用者回饋迴圈：收 Telegram 👍/👎 按鈕點擊，寫回 items.feedback，並把最近的
讚/倒讚標題彙整成範例餵回排序 prompt（few-shot，不訓練模型、不用 embedding）。
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import datetime, timezone

import httpx
from sqlalchemy import select

from .config import DATA_DIR
from .db.models import Item
from .delivery.digest import item_keyboard
from .delivery.telegram import TelegramClient

logger = logging.getLogger(__name__)

_OFFSET_FILE = DATA_DIR / "tg_offset.txt"
_SURPRISE_FILE = DATA_DIR / "last_surprise.txt"  # 「整批全讚」慶祝只發一次


def _read_offset() -> int | None:
    try:
        return int(_OFFSET_FILE.read_text().strip())
    except (FileNotFoundError, ValueError):
        return None


def _write_offset(n: int) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    _OFFSET_FILE.write_text(str(n))


def _parse(data: str) -> tuple[int, int] | None:
    """從字串擷取 'fb:<item_id>:up|down' -> (item_id, +1|-1)；找不到回 None。

    用 search 而非全字串比對：gateway 把按鈕 callback 轉成文字給 agent 時
    會帶前綴（如 'callback_data: fb:123:up'），原文直接餵進來也要能解析。
    """
    m = re.search(r"fb:(\d+):(up|down)\b", data or "")
    if m is None:
        return None
    return int(m.group(1)), 1 if m.group(2) == "up" else -1


def record_feedback(session, data: str) -> str:
    """記錄單筆回饋（給 CLI 用，callback 被 gateway 轉成文字時的補救路徑）。

    格式不符 raise ValueError、查無 item raise LookupError；成功回傳單行結果訊息。
    """
    parsed = _parse(data)
    if parsed is None:
        raise ValueError(f"格式不符（需 fb:<item_id>:up|down）：{data!r}")
    item_id, signal = parsed
    item = session.get(Item, item_id)
    if item is None:
        raise LookupError(f"查無新聞 item {item_id}")
    item.feedback = signal
    session.commit()
    emoji = "👍" if signal > 0 else "👎"
    return f"已記錄 {emoji}：{item.title_zh or item.title}"


def _marked_buttons(item_id: int, signal: int) -> dict:
    """記錄後的鍵盤：選中那顆打勾，另一顆留著讓 Tony 反悔。"""
    row = item_keyboard(item_id)["inline_keyboard"][0]
    chosen = 0 if signal > 0 else 1
    return {"inline_keyboard": [[{**b, "text": f"✅ {b['text']}"} if i == chosen else b for i, b in enumerate(row)]]}


def _liked_batch(session, item: Item) -> str | None:
    """這則所屬批次（同一個 delivered_at）是否整批都按讚；是就回時間戳當去重 key。
    至少 2 則才算整批——加碼那則自己一批，不會反過來觸發下一次。"""
    if item.delivered_at is None:
        return None
    signals = session.scalars(select(Item.feedback).where(Item.delivered_at == item.delivered_at)).all()
    return str(item.delivered_at) if len(signals) >= 2 and all(s == 1 for s in signals) else None


def _claim_bonus(session) -> Item | None:
    """備取第一名當加碼，順手標成 delivered 免得明天又送一次。"""
    item = session.scalars(
        select(Item)
        .where(Item.delivered.is_(False), Item.enriched.is_(True), Item.final_score > 0)
        .order_by(Item.final_score.desc())
        .limit(1)
    ).first()
    if item is not None:
        item.delivered = True
        item.delivered_at = datetime.now(timezone.utc).replace(tzinfo=None)  # DB 存 naive UTC
        session.commit()
    return item


def _surprise_text(bonus: Item | None) -> str:
    head = "🎉 全壘打！今天這份精選全按了讚，口味我記下來了。"
    if bonus is None:
        return f"{head}\n\n備取名單今天沒有夠格的，明天照這個方向挑。"
    lines = [head, "", "🎁 加碼一則差一點就入選的：", bonus.title_zh or bonus.title]
    if bonus.why_relevant:
        lines.append(f"👉 {bonus.why_relevant}")
    if bonus.url:
        lines.append(bonus.url)
    return "\n".join(lines)


async def _handle_click(session, tg: TelegramClient, cq: dict) -> bool:
    """處理一次按鈕點擊。先寫 DB 再碰 Telegram：callback 過期之類的失敗不會丟掉回饋。"""
    parsed = _parse(cq.get("data", ""))
    if parsed is None:
        return False
    item_id, signal = parsed
    item = session.get(Item, item_id)
    if item is not None:
        item.feedback = signal
        session.commit()

    async def ui(method: str, payload: dict) -> None:
        try:
            await tg.call(method, payload)
        except Exception as exc:  # noqa: BLE001 - 介面更新失敗不影響已寫入的回饋；只印型別，訊息含 token
            logger.info("%s 失敗：%s", method, type(exc).__name__)

    ack = "查無這則新聞" if item is None else "已記錄 👍" if signal > 0 else "已記錄 👎"
    await ui("answerCallbackQuery", {"callback_query_id": cq.get("id", ""), "text": ack})
    if item is None:
        return False
    if msg := cq.get("message"):
        await ui("editMessageReplyMarkup", {
            "chat_id": msg["chat"]["id"], "message_id": msg["message_id"],
            "reply_markup": _marked_buttons(item_id, signal),
        })
    batch = _liked_batch(session, item) if signal > 0 else None
    if batch and not (_SURPRISE_FILE.exists() and _SURPRISE_FILE.read_text().strip() == batch):
        _SURPRISE_FILE.write_text(batch)  # 先寫旗標，送失敗也不重送
        await ui("sendMessage", {"chat_id": tg.chat_id, "text": _surprise_text(_claim_bonus(session))})
    return True


async def listen_feedback(session, tg: TelegramClient, seconds: float = 50) -> int:
    """長輪詢 getUpdates 約 seconds 秒，點擊即時處理。整段都連不上才 raise（交給 cron_run 通知）。"""
    applied, ok, error = 0, False, ""
    deadline = time.monotonic() + seconds
    while (left := deadline - time.monotonic()) > 0:
        try:
            updates = await tg.get_updates(_read_offset(), timeout=min(25, max(1, int(left))))
            ok = True
        except httpx.HTTPError as exc:  # 不印 exc 本文：網址裡有 bot token
            status = getattr(getattr(exc, "response", None), "status_code", "")
            error = f"{type(exc).__name__} {status}".strip()
            await asyncio.sleep(min(5, left))
            continue
        for u in updates:
            applied += await _handle_click(session, tg, u.get("callback_query") or {})
            _write_offset(u["update_id"] + 1)
    if not ok:
        raise RuntimeError(f"getUpdates 整段連不上：{error}")
    return applied


def feedback_examples(session, limit: int = 12) -> dict:
    """撈最近被讚/倒讚的標題，當排序 prompt 的 few-shot 範例。"""
    def _titles(signal: int) -> list[str]:
        rows = session.scalars(
            select(Item)
            .where(Item.feedback == signal)
            .order_by(Item.delivered_at.desc().nullslast())
            .limit(limit)
        ).all()
        return [(it.title_zh or it.title) for it in rows if (it.title_zh or it.title)]

    return {"liked": _titles(1), "disliked": _titles(-1)}
