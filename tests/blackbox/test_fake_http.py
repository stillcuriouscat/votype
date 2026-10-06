"""tests/fake_http.py: fake services that answer, answer late, or hold requests until released."""

import json
import threading
import time
import urllib.error
import urllib.request

import pytest

from tests.fake_http import asr_reply, models_reply, openai_endpoint


def post(url: str, body: bytes = b"{}") -> tuple[int, dict]:
    request = urllib.request.Request(url, data=body, method="POST", headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=30) as reply:
        return reply.status, json.load(reply)


def test_a_service_answers_and_records_the_request(fake_service):
    service = fake_service(asr_reply("text"))
    before = time.monotonic()

    status, reply = post(f"{service.base_url}/audio/transcriptions", b'{"a": 1}')

    assert (status, reply) == (200, {"text": "text"})
    [request] = service.requests
    assert (request.method, request.path, request.json()) == ("POST", "/v1/audio/transcriptions", {"a": 1})
    assert before <= request.received_at <= time.monotonic()


def test_one_endpoint_serves_models_and_chat(fake_service):
    service = fake_service(openai_endpoint("好。", ["m1"]))

    with urllib.request.urlopen(f"{service.base_url}/models", timeout=30) as reply:
        assert json.load(reply)["data"] == [{"id": "m1", "object": "model"}]
    assert post(f"{service.base_url}/chat/completions")[1]["choices"][0]["message"]["content"] == "好。"


def test_a_held_service_answers_only_after_release(held_service):
    service = held_service(models_reply(["m"]))
    replies = []
    client = threading.Thread(target=lambda: replies.append(post(f"{service.base_url}/models")))
    client.start()

    service.wait_for_requests(1)
    time.sleep(0.3)
    assert replies == [] and client.is_alive()

    service.release()
    client.join(timeout=10)
    assert replies == [(200, {"object": "list", "data": [{"id": "m", "object": "model"}]})]
    assert post(f"{service.base_url}/models")[0] == 200  # later requests are not held


def test_waiting_for_requests_that_never_come_fails(fake_service):
    with pytest.raises(AssertionError, match="0 of 1 requests"):
        fake_service(asr_reply("x")).wait_for_requests(1, timeout_s=0.2)


def test_closed_port_refuses(closed_port_url):
    with pytest.raises(urllib.error.URLError):
        post(f"{closed_port_url}/models")
