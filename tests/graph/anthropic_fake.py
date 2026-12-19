"""An in-memory Anthropic Messages API: the only "network" the SPEC-003.3 adapter tests have. No socket is opened."""

import json
import threading
import time

import httpx2

MODEL = "claude-test-1"
KEY = "sk-ant-test-0000"


def stream(
    text="",
    *,
    stop="end_turn",
    input_tokens=120,
    output_tokens=30,
    model=MODEL,
    request_id="req_test_1",
    blocks=None,
    cut_after=None,
    eof_after=None,
    extra_usage=None,
    delay=0.0,
):
    """A Messages server-sent-event stream. `blocks` replaces the one text block; `cut_after` drops the connection."""
    usage = {"input_tokens": input_tokens, "output_tokens": 1} | (extra_usage or {})
    events = [
        ("message_start", {"type": "message_start", "message": {
            "id": "msg_1", "type": "message", "role": "assistant", "model": model, "content": [],
            "stop_reason": None, "stop_sequence": None, "usage": usage}}),
    ]  # fmt: skip
    for index, block in enumerate(blocks if blocks is not None else [text]):
        shown = block if isinstance(block, dict) else {"type": "text", "text": block}
        start = shown | ({"text": ""} if shown["type"] == "text" else {})
        events += [
            ("content_block_start", {"type": "content_block_start", "index": index, "content_block": start}),
            ("content_block_delta", {"type": "content_block_delta", "index": index, "delta": {"type": "text_delta", "text": shown.get("text", "")}}),
            ("content_block_stop", {"type": "content_block_stop", "index": index}),
        ]  # fmt: skip
    events += [
        ("message_delta", {"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None}, "usage": {"output_tokens": output_tokens}}),
        ("message_stop", {"type": "message_stop"}),
    ]  # fmt: skip
    chunks = [
        f"event: {name}\ndata: {json.dumps(data)}\n\n".encode() for name, data in events
    ]

    def body():
        for number, chunk in enumerate(chunks):
            if eof_after is not None and number >= eof_after:
                return  # a clean end of stream, without the closing events
            if cut_after is not None and number >= cut_after:
                raise httpx2.RemoteProtocolError("peer closed the stream")
            time.sleep(delay)
            yield chunk

    return httpx2.Response(
        200,
        headers={"content-type": "text/event-stream", "request-id": request_id},
        stream=_Iter(body()),
    )


class _Iter(httpx2.SyncByteStream):
    def __init__(self, chunks):
        self.chunks = chunks

    def __iter__(self):
        yield from self.chunks


def counted(tokens=77):
    return httpx2.Response(200, json={"input_tokens": tokens})


def error(status, *, headers=None):
    return httpx2.Response(
        status,
        headers=headers or {},
        json={
            "type": "error",
            "error": {"type": "api_error", "message": "no"},
            "request_id": "req_err",
        },
    )


class Transport(httpx2.BaseTransport):
    """Answers each request from `script` (the last item repeats) and keeps what was sent.

    An item is a response, an exception to raise, or a function of the request returning either.
    """

    def __init__(self, *script):
        self.script, self.requests, self.closed = list(script), [], 0
        self.entered = threading.Event()

    def handle_request(self, request):
        request.read()
        self.requests.append(request)
        self.entered.set()
        item = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        item = item(request) if callable(item) else item
        if isinstance(item, BaseException):
            raise item
        return item

    def close(self):
        self.closed += 1

    @property
    def bodies(self):
        return [
            json.loads(r.content)
            for r in self.requests
            if not r.url.path.endswith("count_tokens")
        ]
