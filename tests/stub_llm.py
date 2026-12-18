"""Stub OpenAI-compatible LLM server for tests (#15).

Speaks the chat-completions contract every provider in the spec's chain uses,
so tests run against a stub and never contact a real LLM provider. The stub
answers each call with the next canned response; tests own the JSON shape.
"""

import asyncio
import json
from typing import Optional

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse


class StubLlmState:
    """Mutable behavior knobs the tests set before running jobs."""

    def __init__(self):
        # Canned assistant answers, consumed one per call. A test sets exactly
        # what the LLM contract promises; the app parses it verbatim.
        self.responses: list[str] = []
        # First N calls answer HTTP 500 (retryable provider error).
        self.fail_times = 0
        self.calls: list[dict] = []
        # When true, answers 401 (expired provider key).
        self.auth_fail = False
        # When true, the model hangs past the client timeout.
        self.hang = False
        self.hang_sleep = 1.5

    def next_response(self) -> Optional[str]:
        return self.responses.pop(0) if self.responses else "{}"


def make_stub_llm_app(state: StubLlmState) -> FastAPI:
    app = FastAPI()

    @app.post("/v1/chat/completions")
    async def chat(request: Request):
        body = await request.json()
        state.calls.append(body)

        authorization = request.headers.get("authorization", "")
        if state.auth_fail:
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        if state.fail_times > 0:
            state.fail_times -= 1
            return JSONResponse({"error": "simulated provider error"}, status_code=500)
        if state.hang:
            await asyncio.sleep(state.hang_sleep)

        return {
            "id": "chatcmpl-stub",
            "choices": [
                {
                    "message": {"role": "assistant", "content": state.next_response()},
                    "finish_reason": "stop",
                }
            ],
        }

    return app
