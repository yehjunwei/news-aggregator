import asyncio
import io
import json
import sys
from types import SimpleNamespace
from datetime import datetime

import httpx
import pytest

from news_aggregator import feedback
from news_aggregator.db.models import Item, Source
from news_aggregator.feedback import _parse, _handle_click, feedback_examples, record_feedback


def test_parse_valid_and_invalid():
    assert _parse("fb:42:up") == (42, 1)
    assert _parse("fb:7:down") == (7, -1)
    assert _parse("fb:7:sideways") is None
    assert _parse("nope") is None
    assert _parse("fb:x:up") is None
    assert _parse("") is None
    # gateway 轉文字會帶前綴，原文直接餵也要能解析
    assert _parse("callback_data: fb:15023:up") == (15023, 1)
    assert _parse("callback_data: fb:8:down") == (8, -1)
    assert _parse("fb:7:downtown") is None


def _item(session, ext, title, fb=None):
    src = session.query(Source).first()
    if src is None:
        src = Source(name="s", type="rss", config={})
        session.add(src)
        session.commit()
    it = Item(
        source_id=src.id, external_id=ext, canonical_url=f"https://e/{ext}",
        url=f"https://e/{ext}", title=title, content_hash=ext, feedback=fb,
    )
    session.add(it)
    session.commit()
    return it


class FakeTG:
    chat_id = "1"

    def __init__(self, fail_ui=False):
        self.calls, self.fail_ui = [], fail_ui

    async def call(self, method, payload):
        self.calls.append((method, payload))
        if self.fail_ui:
            raise httpx.ConnectError("x")


def _click(uid, data):
    return {"update_id": uid, "callback_query": {
        "id": f"cb{uid}", "data": data, "message": {"message_id": 5, "chat": {"id": 1}}}}


@pytest.fixture
def files(tmp_path, monkeypatch):
    monkeypatch.setattr(feedback, "_SURPRISE_FILE", tmp_path / "surprise")
    return tmp_path


def test_click_records_and_marks_button(session, files):
    it = _item(session, "1", "Some story")
    tg = FakeTG()
    assert asyncio.run(_handle_click(session, tg, _click(10, f"fb:{it.id}:up")["callback_query"]))
    assert it.feedback == 1
    assert tg.calls[0][0] == "answerCallbackQuery"
    row = next(p for m, p in tg.calls if m == "editMessageReplyMarkup")["reply_markup"]["inline_keyboard"][0]
    assert row[0]["text"].startswith("✅") and not row[1]["text"].startswith("✅")


def test_expired_callback_keeps_feedback(session, files):
    it = _item(session, "1", "Some story")
    cq = _click(1, f"fb:{it.id}:down")["callback_query"]
    assert asyncio.run(_handle_click(session, FakeTG(fail_ui=True), cq))
    session.expire_all()
    assert it.feedback == -1


def test_all_liked_sends_bonus_once(session, files):
    when = datetime(2026, 12, 22, 2, 30, 1, 5)
    a, b, spare = _item(session, "1", "A"), _item(session, "2", "B"), _item(session, "3", "Spare")
    a.delivered = b.delivered = True
    a.delivered_at = b.delivered_at = when
    spare.enriched, spare.final_score = True, 9.0
    session.commit()
    tg = FakeTG()
    for uid, item in enumerate([a, b, b]):
        asyncio.run(_handle_click(session, tg, _click(uid, f"fb:{item.id}:up")["callback_query"]))
    sent = [p["text"] for m, p in tg.calls if m == "sendMessage"]
    assert len(sent) == 1 and "Spare" in sent[0] and spare.delivered


@pytest.mark.parametrize("data", ["valid", "garbage", "fb:99999:down"])
def test_callback_cli(session, monkeypatch, data):
    from news_aggregator import cli
    from news_aggregator.delivery import telegram

    item = _item(session, "1", "Story")
    tg = FakeTG()
    settings = SimpleNamespace(resolved_database_url="sqlite://", telegram_bot_token="", telegram_chat_id="1")
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(cli, "make_engine", lambda url: session.get_bind())
    monkeypatch.setattr(telegram, "TelegramClient", lambda *a, **kw: tg)
    monkeypatch.setattr(sys, "argv", ["news", "handle-callback"])
    update = _click(4, f"fb:{item.id}:down" if data == "valid" else data)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(update)))
    cli.main()
    session.refresh(item)
    assert item.feedback == (-1 if data == "valid" else None)
    if data != "garbage":
        assert tg.calls[0][0] == "answerCallbackQuery"
        assert tg.calls[0][1]["callback_query_id"] == "cb4"


def test_record_feedback_up_and_down(session):
    it = _item(session, "10", "Story X")
    assert "👍" in record_feedback(session, f"fb:{it.id}:up")
    assert it.feedback == 1
    assert "👎" in record_feedback(session, f"fb:{it.id}:down")
    assert it.feedback == -1


def test_record_feedback_rejects_bad_input(session):
    with pytest.raises(ValueError):
        record_feedback(session, "garbage")
    with pytest.raises(LookupError):
        record_feedback(session, "fb:99999:up")


def test_feedback_examples_splits_liked_disliked(session):
    _item(session, "1", "Liked A", fb=1)
    _item(session, "2", "Disliked B", fb=-1)
    _item(session, "3", "No feedback", fb=None)
    ex = feedback_examples(session)
    assert ex["liked"] == ["Liked A"]
    assert ex["disliked"] == ["Disliked B"]
