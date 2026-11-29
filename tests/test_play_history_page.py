import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from frx import play_blocks, play_turns, save_schema
from frx.auth import LOCAL_USER_ID
from frx.card_snapshots import REFERENCE, is_kept, pack_snapshot
from frx.card_store import CardStore
from frx.life import new_life
from frx.play_saves import find_history
from frx.play_state import Save
from frx.storage import Store


def test_history_page_loads_only_its_requests_and_renders_its_turns(monkeypatch):
    logs = []
    for number in range(1, 5):
        logs.extend([
            {"id": f"u{number}", "type": "user", "content": "到山径上走走"},
            {"id": f"a{number}", "type": "ai", "content": f"<content>走到第{number}段山径。</content>",
             "frxRequestId": f"request-{number}", "frxKind": "interrupted",
             "frxChronicle": [{"date": f"正月初{number}", "text": "山间起风。"}]},
        ])
    value = {"data": {"archiveId": "mountain-path", "logs": logs, "state": {
        "currentState": {"0": {"B1": {"0": "B1", "1": "旅人"}}}, "frxPlay": new_life("0001-01"),
    }}}
    save = Save("山径", 9, value)
    full = play_blocks.history(save.name, value)
    assert full[-1]["blocks"][0]["now"] is True
    assert "now" not in full[1]["blocks"][0]

    fetched, rendered = [], []
    original = play_blocks.turn_blocks

    def fetch(records, name, ids):
        fetched.append(ids)
        return {}

    def format_turn(**kwargs):
        rendered.append(kwargs["story"])
        return original(**kwargs)

    monkeypatch.setattr(play_turns, "turn_requests", fetch)
    monkeypatch.setattr(play_turns, "places_of", lambda *args, **kwargs: {})
    monkeypatch.setattr(play_blocks, "turn_blocks", format_turn)
    desk = play_turns.TurnDesk(SimpleNamespace(profiles=None))
    ws = SimpleNamespace(records=object())
    assert desk.page(ws, save, before=3, limit=1) == {"turns": full[1:2], "more": True}
    assert desk.page(ws, save, limit=1) == {"turns": full[-1:], "more": True}
    assert desk.page(ws, save, limit=0) == {"turns": [], "more": True}
    assert fetched == [{"request-2"}, {"request-4"}]
    assert len(rendered) == 2


@pytest.mark.parametrize("backend", ["sqlite", "postgresql"])
def test_long_history_reads_only_the_page_and_reservation_needs_no_snapshots(
    backend, request, tmp_path, monkeypatch,
):
    monkeypatch.setenv("FRX_DATA_DIR", str(tmp_path / "media"))
    url = (request.getfixturevalue("pg_url") if backend == "postgresql"
           else f"sqlite:///{tmp_path}/history.db")
    store = Store(url)
    store.initialize()
    records = CardStore(LOCAL_USER_ID, store.sessions)
    state = {"currentState": {"0": {"B1": {"0": "B1", "1": "旅人"}}},
             "frxPlay": new_life("0001-01")}
    logs = []
    for number in range(1, 65):
        snapshot = pack_snapshot({"state": state, "filler": "旧事" * 6000, "turn": number})
        logs.append({"id": f"turn-{number}", "type": "ai", "content": "深山有雾。",
                     "stateSnapshot": json.dumps(state["currentState"]),
                     "frxStateSnapshot": snapshot})
    logs[2].update(frxBeforeSnapshot={
        "codec": REFERENCE, "log": "turn-1", "field": "frxStateSnapshot",
    }, frxRequestId="replay-3")
    records.write("archives", "long", {"name": "long", "data": {
        "archiveId": "long-history", "state": state, "logs": logs,
    }}, 0)
    expected = play_blocks.history("long", records.get("archives", "long")["value"],
                                   numbers=range(3, 4))

    def unexpected(*args, **kwargs):
        pytest.fail("turn reservation attempted to load historical snapshots")

    with monkeypatch.context() as patch:
        patch.setattr(save_schema, "snapshot_payloads", unexpected)
        reserved = records.begin_request(str(uuid4()), "long", {})
    assert reserved["context"]["state"] == state
    assert reserved["context"]["historyIds"] == [log["id"] for log in logs]

    save, numbers = find_history(records, "long-history", request_id="replay-3")
    assert numbers == range(3, 4)
    replies = save.data["logs"]
    assert all(not is_kept(log["frxStateSnapshot"]) for log in replies[:3])
    assert all(is_kept(log["frxStateSnapshot"]) for log in replies[3:])
    assert play_blocks.history(save.name, save.value, numbers=numbers) == expected
    store.engine.dispose()
