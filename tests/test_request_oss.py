"""Cold turn bodies stay recoverable through the normal save paths."""

from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from frx import archive_requests, card_backup, request_oss
from frx.auth import LOCAL_USER_ID
from frx.card_backup import export_backup, read_backup
from frx.card_store import CardRequest, CardStore
from frx.card_timeline import CardTimeline
from frx.play_turns import turn_requests
from frx.storage import Store


class ObjectStore:
    def __init__(self):
        self.objects = {}
        self.corrupt = False
        self.after_put = None
        self.reads = 0

    def put(self, user, request, digest, data):
        self.objects[user, request, digest] = data
        if self.after_put:
            self.after_put()

    def get(self, user, request, digest, size):
        self.reads += 1
        return b"damaged" if self.corrupt else self.objects[user, request, digest][:size + 1]


@pytest.fixture(params=["sqlite", "postgresql"])
def cards(request, tmp_path, monkeypatch):
    monkeypatch.setenv("FRX_DATA_DIR", str(tmp_path))
    if request.param == "postgresql":
        roles = request.getfixturevalue("pg_server_role")
        store = Store(roles.server)
        store.initialize(roles.owner)
    else:
        store = Store(f"sqlite:///{tmp_path}/requests.db")
        store.initialize()
    bucket = ObjectStore()
    monkeypatch.setattr(request_oss, "oss_store", lambda: bucket)
    monkeypatch.setattr(archive_requests, "oss_store", lambda: bucket)
    yield CardStore(LOCAL_USER_ID, store.sessions), bucket
    store.engine.dispose()


def record_turns(cards):
    request_id, recent_id, pending_id = (str(uuid4()) for _ in range(3))
    opening = {"id": "begin", "type": "ai", "content": "起程"}
    logs = [opening, {"id": "player", "type": "user", "content": "继续"}, {
        "id": "turn", "type": "ai", "content": "抵达坊市", "frxRequestId": request_id,
    }]
    before = {"currentState": {"0": {}}, "history": "雪中赶路" * 4000}
    after = {"currentState": {"0": {}}, "worldMap": {"points_of_interest": []}}
    value = {
        "name": "long",
        "data": {"archiveId": str(uuid4()), "state": after, "logs": logs},
    }
    cards.write("archives", "long", value, 0)
    context = {
        "state": before, "historyIds": ["begin"], "userLogId": "player",
        "pilotPlan": {"filler": "行" * 5000}, "blockIds": [["b1", "narration"]],
        "playRequest": {"input": "继续"},
    }
    result = {"worldMap": after["worldMap"], "receipts": [{"kind": "event"}], "state": after}
    stamp = datetime.now(UTC)
    with cards.sessions.begin() as session:
        for index, (identity, status) in enumerate([
            (request_id, "committed"), (recent_id, "committed"), (pending_id, "pending"),
        ]):
            session.add(CardRequest(
                user_id=cards.user_id, id=identity, archive="long", status=status, seed="seed",
                context=context, settlement=result, response="旧事",
                created_at=(stamp + timedelta(seconds=index)).isoformat(),
            ))
    return request_id, recent_id, pending_id, before


def test_cold_turn_history_backup_undo_and_restore(cards):
    records, bucket = cards
    request_id, recent_id, pending_id, before = record_turns(records)
    old_request = records.request(request_id)
    assert archive_requests.transfer(records, keep_recent=1, min_age_hours=24)["eligible"] == 0
    original = records.get("archives", "long")
    preview = archive_requests.transfer(records, keep_recent=1)
    assert preview["eligible"] == 1 and preview["oss_bytes"] > 0
    assert bucket.objects == {} and records.request(request_id) == old_request
    assert archive_requests.transfer(records, keep_recent=1, apply=True)["updated"] == 1
    assert archive_requests.transfer(records, keep_recent=1, apply=True)["eligible"] == 0
    with records.sessions() as session:
        row = records.attempt(session, request_id)
        assert request_oss.reference_of(row.context)
        assert "state" not in row.context and "worldMap" not in row.settlement
        recent = records.attempt(session, recent_id)
        assert not request_oss.reference_of(recent.context)
        recent.status = "undone"
        pending = records.attempt(session, pending_id)
        assert "state" in pending.context
        pending.status = "cancelled"
        session.commit()

    reads = bucket.reads
    entry = turn_requests(records, "long", {request_id})[request_id]
    assert entry["settlement"]["receipts"] == old_request["settlement"]["receipts"]
    assert entry["played"]["input"] == "继续"
    assert entry["blockIds"] == old_request["context"]["blockIds"]
    assert bucket.reads == reads
    assert records.request(request_id, include_cold=False)["context"]["playRequest"] == {
        "input": "继续",
    }
    assert bucket.reads == reads
    assert archive_requests.transfer(records, verify=True, jobs=2)["eligible"] == 1
    assert records.request(request_id) == old_request
    assert records.get("archives", "long") == original

    raw = export_backup(records, "long")
    payload, _ = read_backup(records, raw)
    exported = next(row for row in payload["archives"][0]["requests"] if row["id"] == request_id)
    assert exported["context"] == old_request["context"]
    assert exported["settlement"] == old_request["settlement"]

    undone = CardTimeline(records).undo("long", original["version"])
    assert undone["value"]["data"]["state"] == before
    assert records.request(request_id)["status"] == "undone"
    assert archive_requests.transfer(records, restore=True, apply=True)["updated"] == 1
    with records.sessions() as session:
        row = records.attempt(session, request_id)
        assert not request_oss.reference_of(row.context)
        assert row.context["state"] == before and "undo" in row.context
        assert row.settlement == old_request["settlement"]


def test_upload_validation_or_concurrent_update_keeps_the_inline_body(cards):
    records, bucket = cards
    request_id, *_ = record_turns(records)
    original = records.request(request_id)
    bucket.corrupt = True
    with pytest.raises(HTTPException) as failure:
        archive_requests.transfer(records, keep_recent=1, apply=True)
    assert failure.value.status_code == 503
    assert records.request(request_id) == original

    def update():
        with records.sessions.begin() as session:
            row = records.attempt(session, request_id, lock=True)
            row.context = {**row.context, "blockIds": [["new", "narration"]]}

    bucket.corrupt = False
    bucket.after_put = update
    report = archive_requests.transfer(records, keep_recent=1, apply=True)
    assert report["updated"] == 0 and report["changed_during_transfer"] == 1
    with records.sessions() as session:
        row = records.attempt(session, request_id)
        assert not request_oss.reference_of(row.context)
        assert row.context["blockIds"] == [["new", "narration"]]
        assert row.context["state"] == original["context"]["state"]


def test_oversized_cold_backup_stops_before_downloading_objects(cards, monkeypatch):
    records, bucket = cards
    record_turns(records)
    assert archive_requests.transfer(records, keep_recent=1, apply=True)["updated"] == 1
    monkeypatch.setattr(card_backup, "LIMIT", 1000)
    reads = bucket.reads
    with pytest.raises(HTTPException) as failure:
        export_backup(records, "long")
    assert failure.value.status_code == 413 and bucket.reads == reads



def test_oss_get_uses_the_sdk_chunk_iterator_and_bounds_the_read():
    class Stream:
        def iter_bytes(self, *, block_size):
            assert block_size == 64 * 1024
            yield b"one"
            yield b"two"

    store = request_oss.RequestOSS.__new__(request_oss.RequestOSS)
    store.prefix, store.bucket = "test", "test-bucket"
    store.sdk = SimpleNamespace(GetObjectRequest=SimpleNamespace)
    result = SimpleNamespace(content_length=6, body=nullcontext(Stream()))
    store.client = SimpleNamespace(get_object=lambda request: result)
    assert store.get("player", "turn", "digest", 6) == b"onetwo"
    result.content_length = 4
    with pytest.raises(HTTPException) as failure:
        store.get("player", "turn", "digest", 4)
    assert failure.value.status_code == 503
