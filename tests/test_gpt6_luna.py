"""Luna uses the same streaming connection for speech and tool admission."""

import asyncio
import json
from types import SimpleNamespace

import pytest
from frx.card_turns import admission, admission_key
from frx.gateway import ModelConfig
from frx.play_errors import PlayError
from frx.play_settings import check_model
from frx.tool_admission import follow_through
from mock_provider import Handler, provider

MODEL = "gpt-6-luna"


def send_stream(handler, message, *parts):
    rows = []
    for delta, reason in parts:
        row = {
            "id": "chatcmpl-qwen-test",
            "model": message["model"],
            "created": 1,
            "object": "chat.completion.chunk",
            "choices": [{"index": 0, "delta": delta, "finish_reason": reason}],
        }
        rows.append("data: " + json.dumps(row, ensure_ascii=False) + "\n\n")
    body = ("".join(rows) + "data: [DONE]\n\n").encode()
    handler.send_response(200)
    handler.send_header("Content-Type", "text/event-stream")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def config_for(server):
    return ModelConfig(base_url=f"http://127.0.0.1:{server.server_port}/v1", model=MODEL)


def test_luna_tool_admission_uses_live_tool_id_and_omits_temperature(monkeypatch):
    requests = []

    def answer(handler):
        payload = json.loads(handler.rfile.read(int(handler.headers["Content-Length"])))
        requests.append(payload)
        if len(requests) == 1:
            call = {"index": 0, "id": "luna_use_7", "type": "function", "function": {
                "name": "use_item", "arguments": '{"item_id":"I1","quantity":1}',
            }}
            return send_stream(handler, payload, ({"tool_calls": [call]}, None), ({}, "tool_calls"))
        text = "<content>你服下补气丸，药力缓缓化开。</content>"
        return send_stream(handler, payload, ({"content": text}, None), ({}, "stop"))

    monkeypatch.setattr(Handler, "do_POST", answer)
    with provider() as mock:
        report = asyncio.run(follow_through(config_for(mock)))

    assert report["ok"] is True and len(requests) == 2
    first, second = requests
    for request in requests:
        assert request["model"] == MODEL and request["stream"] is True
        assert request["stream_options"] == {"include_usage": True}
        assert request["max_completion_tokens"] == 6000
        assert "temperature" not in request
    assert first["tool_choice"] == "required" and second["tool_choice"] == "none"
    assistant, receipt = second["messages"][-2:]
    assert receipt["tool_call_id"] == assistant["tool_calls"][0]["id"] == "luna_use_7"
    assert json.loads(receipt["content"])["ok"] is True


@pytest.mark.parametrize("finish", ["stop", "length"])
def test_luna_settings_check_requires_a_finished_stream(monkeypatch, finish):
    seen = []

    def answer(handler):
        payload = json.loads(handler.rfile.read(int(handler.headers["Content-Length"])))
        seen.append(payload)
        return send_stream(handler, payload, ({"content": "好"}, None), ({}, finish))

    monkeypatch.setattr(Handler, "do_POST", answer)
    with provider() as mock:
        profiles = SimpleNamespace(load=lambda _: config_for(mock))
        if finish == "stop":
            assert asyncio.run(check_model(profiles, "default", MODEL))["answers"] is True
        else:
            with pytest.raises(PlayError, match="未通过连接测试"):
                asyncio.run(check_model(profiles, "default", MODEL))
    assert len(seen) == 1 and seen[0]["stream"] is True


def test_luna_admission_is_scoped_to_its_endpoint(tmp_path, monkeypatch):
    monkeypatch.setenv("FRX_DATA_DIR", str(tmp_path))
    config = ModelConfig(base_url="https://first.example/v1", model=MODEL)
    group, key = admission_key(config)
    (tmp_path / "tool-admission.json").write_text(json.dumps({
        group: {key: {"passed": True}}, "models": {MODEL: {"passed": True}},
    }))

    assert group == "routes" and admission(config)["passed"] is True
    assert not admission(config.model_copy(update={"base_url": "https://other.example/v1"}))
