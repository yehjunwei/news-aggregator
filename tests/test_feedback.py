import asyncio
from datetime import datetime

import httpx
import pytest

from news_aggregator import feedback
from news_aggregator.db.models import Item, Source
from news_aggregator.feedback import _parse, feedback_examples, listen_feedback, record_feedback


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

    def __init__(self, updates=(), fail_ui=False):
        self.batches, self.calls, self.fail_ui = [list(updates)], [], fail_ui

    async def get_updates(self, offset=None, timeout=0):
        if self.batches:
            return self.batches.pop()
        await asyncio.sleep(0.05)
        return []

    async def call(self, method, payload):
        self.calls.append((method, payload))
        if self.fail_ui:
            raise httpx.ConnectError("x")


def _click(uid, data):
    return {"update_id": uid, "callback_query": {
        "id": f"cb{uid}", "data": data, "message": {"message_id": 5, "chat": {"id": 1}}}}


@pytest.fixture
def files(tmp_path, monkeypatch):
    monkeypatch.setattr(feedback, "_OFFSET_FILE", tmp_path / "offset")
    monkeypatch.setattr(feedback, "_SURPRISE_FILE", tmp_path / "surprise")
    return tmp_path


def test_listen_records_marks_button_and_advances_offset(session, files):
    it = _item(session, "1", "Some story")
    tg = FakeTG([_click(10, f"fb:{it.id}:up"), _click(11, "garbage"), _click(12, "fb:99999:down")])
    assert asyncio.run(listen_feedback(session, tg, 0.1)) == 1
    assert it.feedback == 1 and (files / "offset").read_text() == "13"
    row = next(p for m, p in tg.calls if m == "editMessageReplyMarkup")["reply_markup"]["inline_keyboard"][0]
    assert row[0]["text"].startswith("✅") and not row[1]["text"].startswith("✅")


def test_expired_callback_keeps_feedback(session, files):
    it = _item(session, "1", "Some story")
    assert asyncio.run(listen_feedback(session, FakeTG([_click(1, f"fb:{it.id}:down")], fail_ui=True), 0.1)) == 1
    session.expire_all()
    assert it.feedback == -1


def test_all_liked_sends_bonus_once(session, files):
    when = datetime(2026, 12, 22, 2, 30, 1, 5)
    a, b, spare = _item(session, "1", "A"), _item(session, "2", "B"), _item(session, "3", "Spare")
    a.delivered = b.delivered = True
    a.delivered_at = b.delivered_at = when
    spare.enriched, spare.final_score = True, 9.0
    session.commit()
    tg = FakeTG([_click(1, f"fb:{a.id}:up"), _click(2, f"fb:{b.id}:up"), _click(3, f"fb:{b.id}:up")])
    asyncio.run(listen_feedback(session, tg, 0.1))
    sent = [p["text"] for m, p in tg.calls if m == "sendMessage"]
    assert len(sent) == 1 and "Spare" in sent[0] and spare.delivered


def test_listen_raises_without_leaking_token(session, files):
    class Down(FakeTG):
        async def get_updates(self, offset=None, timeout=0):
            raise httpx.ConnectError("https://api.telegram.org/botSECRET/getUpdates")

    with pytest.raises(RuntimeError) as e:
        asyncio.run(listen_feedback(session, Down(), 0.1))
    assert "SECRET" not in str(e.value)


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
