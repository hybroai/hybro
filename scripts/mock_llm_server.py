#!/usr/bin/env python3
"""Lightweight mock OpenAI-compatible server for CI and automated testing.

Requires 0 third-party packages (uses Python standard library http.server).
Simulates responses for:
- Supervisor multi-agent delegation & synthesis
- Agent HITL questionnaires (AskUserForClarification)
- Agent completion itineraries
- Streaming (SSE) and non-streaming responses
- Embeddings and model listing
- Image generation and edits (one 1x1 PNG)
"""

from __future__ import annotations

import json
import logging
import sys
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

logging.basicConfig(level=logging.INFO, format="[mock-llm] %(asctime)s - %(message)s")
logger = logging.getLogger("mock_llm")

# A valid 1x1 transparent PNG, returned for every image request.
MOCK_PNG_BASE64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA"
    "60e6kgAAAABJRU5ErkJggg=="
)


# A user message with this text gets its answer late, so that a test can stop it.
SLOW_MARKER = "[mock: answer slowly]"
SLOW_SECONDS = 20


def _message_content_text(content) -> str:
    if isinstance(content, list):
        text_parts = []
        for part in content:
            if isinstance(part, dict) and part.get("type") in {
                "text",
                "input_text",
                "output_text",
            }:
                text_parts.append(part.get("text", ""))
            elif isinstance(part, str):
                text_parts.append(part)
        return " ".join(text_parts)
    if isinstance(content, str):
        return content
    return str(content or "")


def _responses_to_chat_messages(payload: dict) -> list[dict]:
    """Translate OpenAI Responses API input/instructions to chat messages."""
    messages: list[dict] = []
    instructions = payload.get("instructions")
    if isinstance(instructions, str) and instructions:
        messages.append({"role": "system", "content": instructions})
    raw_input = payload.get("input", [])
    if isinstance(raw_input, str):
        messages.append({"role": "user", "content": raw_input})
        return messages
    if not isinstance(raw_input, list):
        return messages
    for item in raw_input:
        if isinstance(item, str):
            messages.append({"role": "user", "content": item})
            continue
        if not isinstance(item, dict):
            continue
        item_type = item.get("type")
        if item_type == "function_call":
            call = {
                "id": item.get("call_id", ""),
                "type": "function",
                "function": {
                    "name": item.get("name", ""),
                    "arguments": item.get("arguments", "{}"),
                },
            }
            if messages and messages[-1].get("role") == "assistant":
                messages[-1].setdefault("tool_calls", []).append(call)
            else:
                messages.append(
                    {"role": "assistant", "content": None, "tool_calls": [call]}
                )
        elif item_type == "function_call_output":
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": item.get("call_id", ""),
                    "content": _message_content_text(item.get("output")),
                }
            )
        elif item.get("role"):
            messages.append(
                {
                    "role": item["role"],
                    "content": _message_content_text(item.get("content")),
                }
            )
    return messages


def _responses_to_chat_tools(tools: list[dict]) -> list[dict]:
    """Normalize Responses API function tool definitions to chat-completions shape."""
    normalized: list[dict] = []
    for tool in tools:
        if (
            isinstance(tool, dict)
            and "function" not in tool
            and tool.get("type") == "function"
        ):
            normalized.append(
                {
                    "type": "function",
                    "function": {
                        "name": tool.get("name"),
                        "description": tool.get("description", ""),
                        "parameters": tool.get("parameters", {}),
                    },
                }
            )
        else:
            normalized.append(tool)
    return normalized


def extract_last_user_and_tool_info(messages: list[dict]) -> tuple[str, list[dict], bool]:
    """Inspects messages for the latest user prompt, tool responses, and whether tools are present."""
    last_user_text = ""
    tool_results = []
    has_tool_results = False

    for msg in messages:
        role = msg.get("role")
        content_str = _message_content_text(msg.get("content"))
        tool_call_id = msg.get("tool_call_id")

        if role == "user":
            last_user_text = content_str
        elif role == "tool" or tool_call_id:
            has_tool_results = True
            tool_results.append(content_str)

    return last_user_text, tool_results, has_tool_results


def collect_user_text(messages: list[dict]) -> str:
    """Aggregate user-role text for travel planner routing."""
    chunks: list[str] = []
    for msg in messages:
        if msg.get("role") != "user":
            continue
        content_str = _message_content_text(msg.get("content"))
        if content_str.strip():
            chunks.append(content_str)
    return " ".join(chunks).lower()


def collect_conversation_text(messages: list[dict]) -> str:
    """Aggregate user and tool text so resumed HITL answers affect routing."""
    chunks: list[str] = []
    for msg in messages:
        role = msg.get("role")
        content_str = _message_content_text(msg.get("content"))
        if not content_str.strip():
            continue
        if role in {"user", "tool"} or msg.get("tool_call_id"):
            chunks.append(content_str)
    return " ".join(chunks).lower()


def _supervisor_observations(
    messages: list[dict], agent_tools: list[str]
) -> tuple[list[str], bool]:
    """Read canonical private observations, not user text or surface results.

    Transcript conversion folds all interaction rounds and the eventual terminal
    result into one tool message. Only the latest request per call is pending;
    a terminal observation supersedes every historical request for that call.
    """
    call_names = {
        call["id"]: call.get("function", {}).get("name")
        for message in messages
        if message.get("role") == "assistant"
        for call in message.get("tool_calls", [])
    }
    pending: dict[str, str] = {}
    completed = False
    marker = "[agent input request; answer it from existing evidence, or ask the user]"
    for message in messages:
        call_id = message.get("tool_call_id")
        if message.get("role") != "tool" or call_names.get(call_id) not in agent_tools:
            continue
        lines = _message_content_text(message.get("content")).splitlines()
        for index, line in enumerate(lines):
            if line.startswith("[agent observation:"):
                pending.pop(call_id, None)
                completed |= line == (
                    "[agent observation: verified completed result; usable as evidence]"
                )
            elif line == marker and index + 1 < len(lines):
                try:
                    observation = json.loads(lines[index + 1])
                except json.JSONDecodeError:
                    continue
                if not isinstance(observation, dict):
                    continue
                presentation_id = observation.get("presentation_id")
                if isinstance(presentation_id, str) and presentation_id:
                    pending[call_id] = presentation_id
    return list(pending.values()), completed


def _surface_call(pending: list[str], tools: list[dict]) -> dict | None:
    surface_tool = next(
        (
            tool["function"]
            for tool in tools
            if tool.get("function", {}).get("name") == "surface_agent_questions"
        ),
        None,
    )
    if surface_tool is None:
        return None
    target_schema = (
        surface_tool["parameters"].get("properties", {}).get("presentation_id")
    )
    for presentation_id in pending:
        if target_schema is not None and presentation_id not in target_schema["enum"]:
            continue
        # The singleton schema forbids arguments; multiple targets require
        # the exact private presentation ID from the tool observation.
        arguments = (
            {} if target_schema is None else {"presentation_id": presentation_id}
        )
        return {
            "id": f"call_surface_{uuid.uuid4().hex[:8]}",
            "type": "function",
            "function": {
                "name": "surface_agent_questions",
                "arguments": json.dumps(arguments),
            },
        }
    return None


class MockLLMHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        if self.path in {"/health", "/healthz"}:
            self._send_json({"status": "ok", "service": "mock-llm-server"})
            return
        if self.path.endswith("/models") or self.path.endswith("/v1/models"):
            self._send_json({
                "object": "list",
                "data": [
                    {"id": "gpt-6-luna", "object": "model", "owned_by": "mock"},
                    {"id": "gpt-6.1-terra", "object": "model", "owned_by": "mock"},
                    {"id": "text-embedding-3-small", "object": "model", "owned_by": "mock"},
                ],
            })
            return
        self.send_error(404, "Endpoint not found")

    def do_POST(self):
        normalized_path = self.path.split("?")[0].rstrip("/")
        if normalized_path.endswith("/embeddings"):
            self._handle_embeddings()
            return
        if normalized_path.endswith("/chat/completions"):
            self._handle_chat_completions()
            return
        if normalized_path.endswith("/responses"):
            self._handle_responses()
            return
        if normalized_path.endswith(("/images/generations", "/images/edits")):
            self._handle_images()
            return
        self.send_error(404, f"Unknown POST endpoint: {self.path}")

    def _send_json(self, data: dict, status: int = 200):
        body = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _handle_embeddings(self):
        try:
            length = int(self.headers.get("Content-Length", 0))
            payload = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
            input_val = payload.get("input", "")
            items = [input_val] if isinstance(input_val, str) else list(input_val)
            data = [
                {"object": "embedding", "embedding": [0.01 * (i % 10)] * 1536, "index": i}
                for i in range(len(items))
            ]
            self._send_json({
                "object": "list",
                "data": data,
                "model": payload.get("model", "text-embedding-3-small"),
                "usage": {"prompt_tokens": 10, "total_tokens": 10},
            })
        except Exception as exc:
            logger.exception("Error handling embeddings: %s", exc)
            self.send_error(500, str(exc))

    def _handle_images(self):
        # Generations send JSON and edits send multipart; neither body matters.
        length = int(self.headers.get("Content-Length", 0))
        if length > 0:
            self.rfile.read(length)
        logger.info("Image: %s", self.path)
        self._send_json({
            "created": int(time.time()),
            "data": [{"b64_json": MOCK_PNG_BASE64}],
            "output_format": "png",
        })

    def _handle_chat_completions(self):
        try:
            length = int(self.headers.get("Content-Length", 0))
            body_bytes = self.rfile.read(length) if length > 0 else b"{}"
            payload = json.loads(body_bytes.decode("utf-8"))
            stream = payload.get("stream", False)
            messages = payload.get("messages", [])
            tools = payload.get("tools", [])
            model = payload.get("model", "gpt-6-luna")

            tool_calls, text_content, finish_reason = self._decide_response(messages, tools, payload)
            logger.info("Chat: model=%s, stream=%s, tools=%d, msgs=%d => finish=%s, has_tools=%s, tool_calls=%s",
                        model, stream, len(tools), len(messages), finish_reason, bool(tool_calls),
                        [tc.get("function", {}).get("name") for tc in (tool_calls or [])])
            logger.info("Chat messages roles: %s", [m.get("role") for m in messages])

            if stream:
                self._stream_response(model, tool_calls, text_content, finish_reason)
            else:
                self._send_non_streaming_response(model, tool_calls, text_content, finish_reason)
        except Exception as exc:
            logger.exception("Error handling chat completions: %s", exc)
            self.send_error(500, str(exc))

    def _handle_responses(self):
        try:
            length = int(self.headers.get("Content-Length", 0))
            body_bytes = self.rfile.read(length) if length > 0 else b"{}"
            payload = json.loads(body_bytes.decode("utf-8"))
            stream = payload.get("stream", False)
            messages = _responses_to_chat_messages(payload)
            tools = _responses_to_chat_tools(payload.get("tools", []))
            model = payload.get("model", "gpt-6-luna")

            tool_calls, text_content, finish_reason = self._decide_response(
                messages, tools, payload
            )
            logger.info(
                "Responses: model=%s, stream=%s, tools=%d, msgs=%d => finish=%s, has_tools=%s, tool_calls=%s",
                model,
                stream,
                len(tools),
                len(messages),
                finish_reason,
                bool(tool_calls),
                [tc.get("function", {}).get("name") for tc in (tool_calls or [])],
            )
            if stream:
                self._stream_responses_response(model, tool_calls, text_content)
            else:
                self._send_non_streaming_responses_response(
                    model, tool_calls, text_content
                )
        except Exception as exc:
            logger.exception("Error handling responses: %s", exc)
            self.send_error(500, str(exc))

    def _decide_response(self, messages: list[dict], tools: list[dict], payload: dict) -> tuple[list[dict] | None, str, str]:
        last_user_text, tool_results, has_tool_results = extract_last_user_and_tool_info(messages)
        if SLOW_MARKER in last_user_text:
            time.sleep(SLOW_SECONDS)
        tool_names = [t.get("function", {}).get("name") or t.get("name") for t in tools]

        # Case 0: Structured JSON request (response_format provided)
        response_format = payload.get("response_format")
        if response_format:
            data = {
                "message_type": "text",
                "original_text": last_user_text,
                "needs_decomposition": False,
                "decomposition_reason": "Single cohesive task",
                "task_steps": [{
                    "step_id": "step_1",
                    "agent_id": None,
                    "agent_name": None,
                    "task_content": last_user_text,
                    "dependencies": [],
                }],
                "selected_agents": [],
                "summary": last_user_text,
                "key_points": [last_user_text],
            }
            return None, json.dumps(data), "stop"

        # Case 1: Supervisor continuation (private questions precede synthesis).
        agent_tools = [name for name in tool_names if name and name.startswith("agent_")]
        if has_tool_results and agent_tools:
            pending, completed = _supervisor_observations(messages, agent_tools)
            surface_call = _surface_call(pending, tools)
            if surface_call is not None:
                return [surface_call], "", "tool_calls"
            if pending or not completed:
                return None, "No completed agent result is available yet.", "stop"
            synthesis_text = (
                "### Final Synthesized Trip Plan & Itinerary\n\n"
                "Here is the complete trip plan compiled from our specialist agents:\n\n"
                "**1. Destination & Overview:** Comprehensive itinerary prepared.\n"
                "**2. Day-by-Day Schedule:**\n"
                "- **Day 1:** Arrival, check-in, orientation, and evening local exploration.\n"
                "- **Day 2:** Major landmarks, cultural attractions, and dining highlights.\n"
                "- **Day 3:** Scenic excursions, shopping, and smooth departure.\n\n"
                "**3. Weather & Tips:** Clear skies and pleasant conditions expected. Safe travels!"
            )
            return None, synthesis_text, "stop"

        # Case 2: Supervisor Turn 1 (Has agent delegation tools like agent_*)
        if agent_tools and not has_tool_results:
            selected_tool = agent_tools[0]
            call_id = f"call_{uuid.uuid4().hex[:12]}"
            arguments = json.dumps({"task": last_user_text or "Plan trip based on user preferences"})
            tool_calls = [{
                "id": call_id,
                "type": "function",
                "function": {"name": selected_tool, "arguments": arguments},
            }]
            return tool_calls, "", "tool_calls"

        # Case 4: Weather Agent (get_weather / get_forecast)
        weather_tools = [name for name in tool_names if name in {"get_weather", "get_forecast"}]
        if weather_tools and not has_tool_results:
            call_id = f"call_weather_{uuid.uuid4().hex[:8]}"
            args = json.dumps({"city": "San Francisco", "days": 3})
            tool_calls = [{
                "id": call_id,
                "type": "function",
                "function": {"name": weather_tools[0], "arguments": args},
            }]
            return tool_calls, "", "tool_calls"
        elif weather_tools and has_tool_results:
            return None, "The weather is currently clear and sunny with highs around 22°C (72°F).", "stop"

        # Case 3: Travel Planner Agent (LangChain tool AskUserForClarification or direct)
        if "AskUserForClarification" in tool_names:
            conversation_text = collect_conversation_text(messages)
            has_details = any(
                kw in conversation_text
                for kw in [
                    "kyoto",
                    "san francisco",
                    "tokyo",
                    "japan",
                    "3 days",
                    "3-day",
                    "sept",
                    "budget",
                ]
            )
            if not has_details and len(messages) <= 2:
                call_id = f"call_clarify_{uuid.uuid4().hex[:8]}"
                args = json.dumps(
                    {"question": "Where would you like to travel, and for how many days?"}
                )
                tool_calls = [{
                    "id": call_id,
                    "type": "function",
                    "function": {"name": "AskUserForClarification", "arguments": args},
                }]
                return tool_calls, "", "tool_calls"

            itinerary_text = (
                "### Custom Travel Plan\n\n"
                "**Day 1:** Arrival, city center exploration, and local dining.\n"
                "**Day 2:** Iconic historical sights and scenic viewpoints.\n"
                "**Day 3:** Local markets, cultural activities, and departure.\n\n"
                "Have a wonderful trip!"
            )
            return None, itinerary_text, "stop"

        # Default fallback
        fallback_text = "I have processed your request and completed the task successfully."
        return None, fallback_text, "stop"

    def _stream_response(self, model: str, tool_calls: list[dict] | None, text_content: str, finish_reason: str):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

        req_id = f"chatcmpl-mock-{uuid.uuid4().hex[:8]}"
        created = int(time.time())

        if tool_calls:
            for idx, tc in enumerate(tool_calls):
                # Chunk 1: ID and Name
                chunk_meta = {
                    "id": req_id,
                    "object": "chat.completion.chunk",
                    "created": created,
                    "model": model,
                    "choices": [{
                        "index": 0,
                        "delta": {
                            "role": "assistant",
                            "tool_calls": [{
                                "index": idx,
                                "id": tc["id"],
                                "type": "function",
                                "function": {
                                    "name": tc["function"]["name"],
                                    "arguments": "",
                                },
                            }],
                        },
                        "finish_reason": None,
                    }],
                }
                self.wfile.write(f"data: {json.dumps(chunk_meta)}\n\n".encode("utf-8"))
                self.wfile.flush()

                # Chunk 2: Arguments
                chunk_args = {
                    "id": req_id,
                    "object": "chat.completion.chunk",
                    "created": created,
                    "model": model,
                    "choices": [{
                        "index": 0,
                        "delta": {
                            "tool_calls": [{
                                "index": idx,
                                "function": {
                                    "arguments": tc["function"]["arguments"],
                                },
                            }],
                        },
                        "finish_reason": None,
                    }],
                }
                self.wfile.write(f"data: {json.dumps(chunk_args)}\n\n".encode("utf-8"))
                self.wfile.flush()

            terminal_chunk = {
                "id": req_id,
                "object": "chat.completion.chunk",
                "created": created,
                "model": model,
                "choices": [{
                    "index": 0,
                    "delta": {},
                    "finish_reason": "tool_calls",
                }],
            }
            self.wfile.write(f"data: {json.dumps(terminal_chunk)}\n\n".encode("utf-8"))
            self.wfile.flush()
        else:
            words = text_content.split(" ")
            for i in range(0, len(words), 4):
                chunk_text = " ".join(words[i:i + 4]) + (" " if i + 4 < len(words) else "")
                chunk = {
                    "id": req_id,
                    "object": "chat.completion.chunk",
                    "created": created,
                    "model": model,
                    "choices": [{
                        "index": 0,
                        "delta": {"role": "assistant", "content": chunk_text},
                        "finish_reason": None,
                    }],
                }
                self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode("utf-8"))
                self.wfile.flush()

            terminal_chunk = {
                "id": req_id,
                "object": "chat.completion.chunk",
                "created": created,
                "model": model,
                "choices": [{
                    "index": 0,
                    "delta": {},
                    "finish_reason": finish_reason or "stop",
                }],
            }
            self.wfile.write(f"data: {json.dumps(terminal_chunk)}\n\n".encode("utf-8"))
            self.wfile.flush()

        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()

    def _send_non_streaming_response(self, model: str, tool_calls: list[dict] | None, text_content: str, finish_reason: str):
        message: dict = {"role": "assistant"}
        if tool_calls:
            message["tool_calls"] = tool_calls
            message["content"] = None
        else:
            message["content"] = text_content

        response = {
            "id": f"chatcmpl-mock-{uuid.uuid4().hex[:8]}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": model,
            "choices": [{
                "index": 0,
                "message": message,
                "finish_reason": finish_reason or ("tool_calls" if tool_calls else "stop"),
            }],
            "usage": {
                "prompt_tokens": 15,
                "completion_tokens": 25,
                "total_tokens": 40,
            },
        }
        self._send_json(response)

    def _responses_envelope(
        self, model: str, output: list[dict], *, response_id: str | None = None
    ) -> dict:
        return {
            "id": response_id or f"resp_mock_{uuid.uuid4().hex[:8]}",
            "object": "response",
            "created_at": int(time.time()),
            "status": "completed",
            "model": model,
            "output": output,
            "parallel_tool_calls": True,
            "tool_choice": "auto",
            "tools": [],
            "usage": {
                "input_tokens": 15,
                "output_tokens": 25,
                "total_tokens": 40,
                "input_tokens_details": {"cached_tokens": 0},
                "output_tokens_details": {"reasoning_tokens": 0},
            },
        }

    def _write_sse_event(self, event: dict) -> None:
        line = f"event: {event['type']}\ndata: {json.dumps(event)}\n\n"
        self.wfile.write(line.encode("utf-8"))
        self.wfile.flush()

    def _stream_responses_response(
        self, model: str, tool_calls: list[dict] | None, text_content: str
    ) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

        response_id = f"resp_mock_{uuid.uuid4().hex[:8]}"
        sequence = 1
        output: list[dict] = []

        if tool_calls:
            for idx, tc in enumerate(tool_calls):
                item_id = f"fc_{uuid.uuid4().hex[:8]}"
                call_id = tc["id"]
                name = tc["function"]["name"]
                arguments = tc["function"]["arguments"]
                in_progress = {
                    "id": item_id,
                    "type": "function_call",
                    "call_id": call_id,
                    "name": name,
                    "arguments": "",
                    "status": "in_progress",
                }
                self._write_sse_event(
                    {
                        "type": "response.output_item.added",
                        "sequence_number": sequence,
                        "output_index": idx,
                        "item": in_progress,
                    }
                )
                sequence += 1
                self._write_sse_event(
                    {
                        "type": "response.function_call_arguments.delta",
                        "sequence_number": sequence,
                        "item_id": item_id,
                        "output_index": idx,
                        "delta": arguments,
                    }
                )
                sequence += 1
                completed_item = {
                    "id": item_id,
                    "type": "function_call",
                    "call_id": call_id,
                    "name": name,
                    "arguments": arguments,
                    "status": "completed",
                }
                output.append(completed_item)
                self._write_sse_event(
                    {
                        "type": "response.output_item.done",
                        "sequence_number": sequence,
                        "output_index": idx,
                        "item": completed_item,
                    }
                )
                sequence += 1
        else:
            msg_id = f"msg_{uuid.uuid4().hex[:8]}"
            words = text_content.split(" ")
            for i in range(0, len(words), 4):
                chunk_text = " ".join(words[i : i + 4]) + (
                    " " if i + 4 < len(words) else ""
                )
                self._write_sse_event(
                    {
                        "type": "response.output_text.delta",
                        "sequence_number": sequence,
                        "item_id": msg_id,
                        "output_index": 0,
                        "content_index": 0,
                        "delta": chunk_text,
                        "logprobs": [],
                    }
                )
                sequence += 1
            output.append(
                {
                    "id": msg_id,
                    "type": "message",
                    "role": "assistant",
                    "status": "completed",
                    "content": [
                        {
                            "type": "output_text",
                            "text": text_content,
                            "annotations": [],
                        }
                    ],
                }
            )

        self._write_sse_event(
            {
                "type": "response.completed",
                "sequence_number": sequence,
                "response": self._responses_envelope(
                    model, output, response_id=response_id
                ),
            }
        )

    def _send_non_streaming_responses_response(
        self, model: str, tool_calls: list[dict] | None, text_content: str
    ) -> None:
        output: list[dict] = []
        if tool_calls:
            for tc in tool_calls:
                output.append(
                    {
                        "id": f"fc_{uuid.uuid4().hex[:8]}",
                        "type": "function_call",
                        "call_id": tc["id"],
                        "name": tc["function"]["name"],
                        "arguments": tc["function"]["arguments"],
                        "status": "completed",
                    }
                )
        else:
            output.append(
                {
                    "id": f"msg_{uuid.uuid4().hex[:8]}",
                    "type": "message",
                    "role": "assistant",
                    "status": "completed",
                    "content": [
                        {
                            "type": "output_text",
                            "text": text_content,
                            "annotations": [],
                        }
                    ],
                }
            )
        self._send_json(self._responses_envelope(model, output))

    def log_message(self, format, *args):
        logger.info("%s - %s", self.address_string(), format % args)


def run_server(port: int = 8080):
    server = ThreadingHTTPServer(("0.0.0.0", port), MockLLMHandler)
    logger.info("Mock LLM Server running on port %d ...", port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logger.info("Shutting down mock server.")
        server.shutdown()


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8080
    run_server(port)
