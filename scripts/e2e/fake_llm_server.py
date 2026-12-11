"""Deterministic OpenAI-compatible stub for DocMind real-stack E2E.

This server is *not* a mock of DocMind's API. It only replaces the external
LLM / embedding provider so browser tests can run SSH-free and offline while
MySQL, Redis, Elasticsearch, MinIO and the real FastAPI backend stay real.

Endpoints
---------
POST /v1/chat/completions   streaming + non-streaming chat completions
POST /v1/embeddings         deterministic hash embeddings (default 64 dims)
GET  /v1/models             minimal model list
GET  /health                liveness for the harness

Deterministic behaviours used by tests
--------------------------------------
* RAG answer streaming is deliberately slow (~100ms/chunk) so the browser can
  exercise the stop button.
* A request whose text contains ``E2E_INTERRUPT`` streams a few chunks and
  then closes the socket, producing a real upstream stream interruption.
* An agent request whose text contains ``E2E_APPROVAL`` and which carries
  ``tools`` returns one ``search_knowledge_base`` tool call. Once a ``tool``
  message is present the same run returns a final answer, so the real HITL
  pause/approve flow can complete.
* Everything else returns a short deterministic Chinese answer with ``[1]``
  when retrieval context is present.

Usage:
    python scripts/e2e/fake_llm_server.py --port 8011
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

DEFAULT_DIM = 64
CHAT_MODEL = "fake-chat"
EMBED_MODEL = "hash-embed-v1"

ANSWER_WITH_CITATION = (
    "根据参考文档 [1]，付款条件为验收合格后 30 日内支付货款；"
    "预付款采购需要单独审批。以上结论均来自知识库检索结果。"
)
ANSWER_PLAIN = "这是 DocMind E2E 的确定性回答，用于验证流式链路与前端渲染。"


def hash_embedding(text: str, dim: int = DEFAULT_DIM) -> list[float]:
    """Stable char uni/bi-gram hashing embedding (no external deps)."""
    vec = [0.0] * dim
    cleaned = (text or "").strip()
    if not cleaned:
        return vec
    grams: list[str] = list(cleaned)
    grams.extend(cleaned[i : i + 2] for i in range(len(cleaned) - 1))
    for gram in grams:
        digest = hashlib.sha256(gram.encode("utf-8")).digest()
        idx = int.from_bytes(digest[:4], "big") % dim
        sign = 1.0 if digest[4] & 1 else -1.0
        vec[idx] += sign
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


def _text_of_messages(messages: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for message in messages:
        content = message.get("content")
        if isinstance(content, str):
            parts.append(content)
        elif isinstance(content, list):
            for item in content:
                if isinstance(item, dict) and isinstance(item.get("text"), str):
                    parts.append(item["text"])
    return "\n".join(parts)


def _latest_user_text(messages: list[dict[str, Any]]) -> str:
    """Only the newest user turn drives scenario markers.

    Chat history includes earlier E2E_INTERRUPT / E2E_APPROVAL queries; scanning
    the whole prompt would make later unrelated turns inherit those markers.
    """
    for message in reversed(messages):
        if message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return "\n".join(
                item["text"]
                for item in content
                if isinstance(item, dict) and isinstance(item.get("text"), str)
            )
        return ""
    return ""


def _completion(
    content: str | None,
    *,
    tool_call: dict[str, Any] | None = None,
    prompt_tokens: int = 120,
    completion_tokens: int = 32,
) -> dict[str, Any]:
    message: dict[str, Any] = {"role": "assistant", "content": content}
    finish_reason = "stop"
    if tool_call is not None:
        message["tool_calls"] = [tool_call]
        message["content"] = None
        finish_reason = "tool_calls"
    return {
        "id": f"chatcmpl-{uuid.uuid4().hex[:16]}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": CHAT_MODEL,
        "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        },
    }


class ThreadedServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class Handler(BaseHTTPRequestHandler):
    server_version = "DocMindFakeLLM/1.0"

    # ── plumbing ────────────────────────────────────────────────────────
    def log_message(self, fmt: str, *args: Any) -> None:
        print(f"[fake-llm] {self.address_string()} {fmt % args}", flush=True)

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return {}

    def _send_json(self, payload: dict[str, Any], status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_sse_chunk(self, payload: dict[str, Any]) -> None:
        body = f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode()
        self.wfile.write(body)
        self.wfile.flush()

    # ── routes ─────────────────────────────────────────────────────────
    def do_GET(self) -> None:
        if self.path in ("/health", "/healthz"):
            self._send_json({"status": "ok", "service": "fake-llm"})
            return
        if self.path.rstrip("/") == "/v1/models":
            self._send_json(
                {
                    "object": "list",
                    "data": [
                        {"id": CHAT_MODEL, "object": "model", "owned_by": "e2e"},
                        {"id": EMBED_MODEL, "object": "model", "owned_by": "e2e"},
                    ],
                }
            )
            return
        self._send_json({"error": "not found"}, status=404)

    def do_POST(self) -> None:
        path = self.path.split("?", 1)[0].rstrip("/")
        if path == "/v1/embeddings":
            self._handle_embeddings()
            return
        if path == "/v1/chat/completions":
            self._handle_chat()
            return
        self._send_json({"error": "not found"}, status=404)

    def _handle_embeddings(self) -> None:
        payload = self._read_json()
        inputs = payload.get("input")
        if isinstance(inputs, str):
            texts = [inputs]
        elif isinstance(inputs, list):
            texts = [str(item) for item in inputs]
        else:
            texts = []
        dim = payload.get("dimensions") or DEFAULT_DIM
        try:
            dim = int(dim)
        except (TypeError, ValueError):
            dim = DEFAULT_DIM
        data = [
            {
                "object": "embedding",
                "index": index,
                "embedding": hash_embedding(text, dim),
            }
            for index, text in enumerate(texts)
        ]
        self._send_json(
            {
                "object": "list",
                "data": data,
                "model": payload.get("model") or EMBED_MODEL,
                "usage": {"prompt_tokens": len(texts), "total_tokens": len(texts)},
            }
        )

    def _handle_chat(self) -> None:
        payload = self._read_json()
        messages = payload.get("messages") or []
        text = _text_of_messages(messages)
        latest_user = _latest_user_text(messages)
        tools = payload.get("tools") or []
        has_tool_result = any(m.get("role") == "tool" for m in messages)
        wants_interrupt = "E2E_INTERRUPT" in latest_user
        wants_approval = "E2E_APPROVAL" in latest_user

        if tools and wants_approval and not has_tool_result:
            tool_call = {
                "id": f"call_{uuid.uuid4().hex[:12]}",
                "type": "function",
                "function": {
                    "name": "search_knowledge_base",
                    "arguments": json.dumps(
                        {"query": "付款条件 审批", "top_k": 3}, ensure_ascii=False
                    ),
                },
            }
            self._send_json(_completion(None, tool_call=tool_call))
            return

        answer = (
            ANSWER_WITH_CITATION
            if "资料[1]" in text or "参考文档" in text
            else ANSWER_PLAIN
        )
        if payload.get("stream"):
            self._stream_answer(answer, interrupt=wants_interrupt)
            return
        self._send_json(_completion(answer))

    def _stream_answer(self, answer: str, *, interrupt: bool = False) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        if interrupt:
            # Announce a much larger body than we send, then drop the socket.
            # A clean EOF after partial data is indistinguishable from a normal
            # end-of-stream for httpx; a short body triggers the real
            # RemoteProtocolError / incomplete-read path in the OpenAI SDK.
            self.send_header("Content-Length", str(10_000_000))
        self.end_headers()
        base = {
            "id": f"chatcmpl-{uuid.uuid4().hex[:16]}",
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": CHAT_MODEL,
        }
        # Split into small chunks so stop/interrupt is observable in the browser.
        chunks = [answer[i : i + 6] for i in range(0, len(answer), 6)]
        for index, piece in enumerate(chunks):
            if interrupt and index >= 2:
                # Abrupt upstream close: no finish chunk, no [DONE].
                self.close_connection = True
                return
            self._send_sse_chunk(
                {
                    **base,
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"content": piece},
                            "finish_reason": None,
                        }
                    ],
                }
            )
            time.sleep(0.1)
        self._send_sse_chunk(
            {
                **base,
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                "usage": {
                    "prompt_tokens": 120,
                    "completion_tokens": len(chunks),
                    "total_tokens": 120 + len(chunks),
                },
            }
        )
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Deterministic OpenAI-compatible E2E stub"
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8011)
    args = parser.parse_args()
    server = ThreadedServer((args.host, args.port), Handler)
    print(f"[fake-llm] listening on http://{args.host}:{args.port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
