#!/usr/bin/env python3
"""Anthropic Messages API ↔ MiMo free API proxy with full tool call translation."""
import sys; sys.dont_write_bytecode = True
import argparse, json, gzip, os, uuid, hashlib, time
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
import requests as reqs
from requests.adapters import HTTPAdapter

def _parse_args():
    p = argparse.ArgumentParser(description="MiMo API proxy")
    p.add_argument("--host", default=os.environ.get("MIMO_PROXY_HOST", "0.0.0.0"))
    p.add_argument("--port", type=int, default=int(os.environ.get("MIMO_PROXY_PORT", "8081")))
    p.add_argument("--api-base", default=os.environ.get("MIMO_API_BASE", "https://api.xiaomimimo.com"))
    p.add_argument("--proxy", default=os.environ.get("MIMO_UPSTREAM_PROXY"), help="Upstream proxy, e.g. http://127.0.0.1:7890")
    return p.parse_args()

_args = _parse_args()
HOST = _args.host
PORT = _args.port
API_BASE = _args.api_base

MEMORY_SYSTEM = "You have a persistent file-based memory system with project memory, session checkpoint, per-task progress, and global memory files."

_jwt_cache = {"token": None, "expires": 0.0}
_session = reqs.Session()
_adapter = HTTPAdapter(pool_connections=20, pool_maxsize=20)
_session.mount("http://", _adapter)
_session.mount("https://", _adapter)
if _args.proxy:
    _session.proxies = {"http": _args.proxy, "https": _args.proxy}
    print(f"  Upstream proxy: {_args.proxy}", file=sys.stderr)

def _fingerprint():
    raw = os.environ.get("MIMO_CLIENT_ID") or f"{os.uname().nodename}|{os.uname().sysname}|{os.uname().machine}|{os.environ.get('USER', 'unknown')}"
    return hashlib.sha256(raw.encode()).hexdigest()

def _bootstrap():
    resp = _session.post(f"{API_BASE}/api/free-ai/bootstrap", json={"client": _fingerprint()}, headers={"Content-Type": "application/json"}, timeout=15)
    resp.raise_for_status()
    data = resp.json()
    _jwt_cache["token"] = data["jwt"]
    _jwt_cache["expires"] = time.time() + 3000
    return data["jwt"]

def _jwt():
    if time.time() > _jwt_cache["expires"]:
        return _bootstrap()
    return _jwt_cache["token"]

def _mimo_request(body):
    jwt = _jwt()
    headers = {
        "Authorization": f"Bearer {jwt}",
        "Content-Type": "application/json",
        "User-Agent": "mimocode/0.1.3 ai-sdk/provider-utils/4.0.23 runtime/python",
        "X-Mimo-Source": "mimocode-cli-free",
        "x-session-affinity": "ses_" + uuid.uuid4().hex[:24],
        "Accept-Encoding": "gzip",
    }
    stream = body.get("stream", False)
    resp = _session.post(f"{API_BASE}/api/free-ai/openai/chat", json=body, headers=headers, timeout=(10, 300), stream=stream)
    if resp.status_code in (401, 403, 429):
        resp.close()
        _bootstrap()
        headers["Authorization"] = f"Bearer {_jwt_cache['token']}"
        resp = _session.post(f"{API_BASE}/api/free-ai/openai/chat", json=body, headers=headers, timeout=(10, 300), stream=stream)
    resp.raise_for_status()
    resp.encoding = 'utf-8'
    return resp

def _mimo_chat(body):
    resp = _mimo_request(body)
    try:
        data = resp.content
        try:
            data = gzip.decompress(data)
        except (OSError, gzip.BadGzipFile):
            pass
        if isinstance(data, bytes):
            try:
                return json.loads(data)
            except (json.JSONDecodeError, ValueError):
                return data.decode("utf-8", errors="replace")
        return data
    finally:
        resp.close()

def _mimo_chat_stream(body):
    return _mimo_request(body)

# ── Tool format translation ─────────────────────────────────────────────────

def _anthropic_tool_to_openai(t):
    return {"type": "function", "function": {
        "name": t.get("name", ""),
        "description": t.get("description", ""),
        "parameters": t.get("input_schema", {"type": "object", "properties": {}}),
    }}

def _oai_tool_call_to_anthropic(tc, idx):
    args = tc.get("function", {}).get("arguments", "{}")
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except (json.JSONDecodeError, ValueError):
            args = {"raw": args}
    return {
        "type": "tool_use",
        "id": tc.get("id", f"toolu_{uuid.uuid4().hex[:16]}"),
        "name": tc.get("function", {}).get("name", ""),
        "input": args,
    }

def _anthropic_tool_use_to_oai(tu):
    args = tu.get("input", {})
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [{
            "id": tu.get("id", f"call_{uuid.uuid4().hex[:16]}"),
            "type": "function",
            "function": {"name": tu.get("name", ""), "arguments": json.dumps(args, separators=(",", ":"))},
        }],
    }

def _anthropic_tool_result_to_oai(block):
    content = block.get("content", "")
    if isinstance(content, list):
        content = " ".join(b.get("text", "") for b in content if b.get("type") == "text")
    if block.get("is_error"):
        content = f"[Tool error]: {content}"
    return {"role": "tool", "tool_call_id": block.get("tool_use_id", ""), "content": content}

# ── Message translation ─────────────────────────────────────────────────────

def _build_mimo_messages(anthropic_msgs, system, tools):
    known_tool_use_ids = set()
    for m in anthropic_msgs:
        if m.get("role") != "assistant":
            continue
        content = m.get("content", "")
        if not isinstance(content, list):
            continue
        for block in content:
            if block.get("type") == "tool_use":
                known_tool_use_ids.add(block.get("id", ""))

    mio = []
    sys_content = system or "You are a helpful assistant."
    mio.append({"role": "system", "content": sys_content})
    mio.append({"role": "system", "content": MEMORY_SYSTEM})

    for m in anthropic_msgs:
        role = m.get("role", "user")
        content = m.get("content", "")
        if not isinstance(content, list):
            mio.append({"role": role, "content": content})
            continue

        texts = []
        tool_uses = []
        tool_results = []
        for block in content:
            t = block.get("type", "")
            if t == "text":
                texts.append(block.get("text", ""))
            elif t == "tool_use":
                tool_uses.append(block)
            elif t == "tool_result":
                tu_id = block.get("tool_use_id", "")
                if tu_id in known_tool_use_ids:
                    tool_results.append(block)

        if role == "assistant":
            parts = {}
            full_text = " ".join(texts) if texts else None
            if full_text:
                parts["content"] = full_text
            else:
                parts["content"] = None
            if tool_uses:
                parts["tool_calls"] = []
                for tu in tool_uses:
                    args = tu.get("input", {})
                    parts["tool_calls"].append({
                        "id": tu.get("id", f"call_{uuid.uuid4().hex[:16]}"),
                        "type": "function",
                        "function": {"name": tu.get("name", ""), "arguments": json.dumps(args, separators=(",", ":"))},
                    })
            msg = {"role": "assistant"}
            msg.update(parts)
            mio.append(msg)
        elif role == "user":
            for tr in tool_results:
                mio.append(_anthropic_tool_result_to_oai(tr))
            if texts:
                mio.append({"role": "user", "content": " ".join(texts)})

    oai_tools = [_anthropic_tool_to_openai(t) for t in (tools or [])]
    return mio, oai_tools

def _oai_to_anthropic_nostream(oai_resp, model):
    choices = oai_resp.get("choices") or [{}]
    choice = choices[0] if choices else {}
    msg = choice.get("message") or {}
    content = msg.get("content") or ""
    finish = choice.get("finish_reason") or "stop"
    usage = oai_resp.get("usage") or {}
    tool_calls = msg.get("tool_calls")

    anthropic_content = []
    if content:
        anthropic_content.append({"type": "text", "text": content})
    if tool_calls:
        for i, tc in enumerate(tool_calls):
            anthropic_content.append(_oai_tool_call_to_anthropic(tc, i))

    if not anthropic_content:
        anthropic_content.append({"type": "text", "text": ""})

    return {
        "id": "msg_" + oai_resp.get("id", uuid.uuid4().hex),
        "type": "message",
        "role": "assistant",
        "content": anthropic_content,
        "stop_reason": "tool_use" if (finish == "tool_calls" and tool_calls) else ("end_turn" if finish == "stop" else finish),
        "stop_sequence": None,
        "usage": {
            "input_tokens": usage.get("prompt_tokens", 0),
            "output_tokens": usage.get("completion_tokens", 0),
        },
    }

# ── SSE parsing ─────────────────────────────────────────────────────────────

def _iter_sse_events(resp):
    event_type = None
    event_data = []
    for line in resp.iter_lines(decode_unicode=True):
        if line is None:
            break
        if not line:
            if event_data:
                data = "\n".join(event_data)
                if data != "[DONE]":
                    yield event_type, data
                event_type = None
                event_data = []
            continue
        if line.startswith(":"):
            continue
        if line.startswith("event: "):
            event_type = line[7:]
        elif line.startswith("data: "):
            event_data.append(line[6:])
    if event_data:
        data = "\n".join(event_data)
        if data != "[DONE]":
            yield event_type, data

def _oai_sse_to_anthropic_sse(events):
    tool_buffers = {}
    started = False
    next_idx = 0
    text_idx = None
    tool_anthropic_idx = {}

    for event_type, data_str in events:
        try:
            chunk = json.loads(data_str)
        except (json.JSONDecodeError, ValueError):
            continue

        choices = chunk.get("choices") or [{}]
        c0 = choices[0] if choices else {}
        delta = c0.get("delta") or {}
        finish = c0.get("finish_reason")

        text = delta.get("content") or ""
        tool_calls = delta.get("tool_calls")

        if not started:
            msg_id = "msg_" + chunk.get("id", uuid.uuid4().hex)
            yield ("message_start", {
                "type": "message_start",
                "message": {
                    "id": msg_id, "type": "message", "role": "assistant",
                    "content": [], "model": "mimo-auto",
                    "stop_reason": None, "stop_sequence": None,
                    "usage": {"input_tokens": 0, "output_tokens": 0},
                },
            })
            started = True

        if text:
            if text_idx is None:
                text_idx = next_idx
                next_idx += 1
                yield ("content_block_start", {
                    "type": "content_block_start", "index": text_idx,
                    "content_block": {"type": "text", "text": ""},
                })
            yield ("content_block_delta", {
                "type": "content_block_delta", "index": text_idx,
                "delta": {"type": "text_delta", "text": text},
            })

        if tool_calls:
            for tc in tool_calls:
                oai_idx = tc.get("index", 0)
                fn = tc.get("function", {})
                name = fn.get("name", "")
                args = fn.get("arguments", "")

                if oai_idx not in tool_anthropic_idx:
                    tool_anthropic_idx[oai_idx] = next_idx
                    next_idx += 1
                    anth_idx = tool_anthropic_idx[oai_idx]
                    tool_buffers[oai_idx] = {"name": name, "args": "", "anth_idx": anth_idx}
                    yield ("content_block_start", {
                        "type": "content_block_start",
                        "index": anth_idx,
                        "content_block": {
                            "type": "tool_use",
                            "id": tc.get("id", f"toolu_{uuid.uuid4().hex[:16]}"),
                            "name": name,
                            "input": {},
                        },
                    })
                if args:
                    anth_idx = tool_anthropic_idx[oai_idx]
                    tool_buffers[oai_idx]["args"] += args
                    yield ("content_block_delta", {
                        "type": "content_block_delta",
                        "index": anth_idx,
                        "delta": {"type": "input_json_delta", "partial_json": args},
                    })

        if finish:
            if text_idx is not None:
                yield ("content_block_stop", {"type": "content_block_stop", "index": text_idx})
            for oai_idx in sorted(tool_buffers.keys()):
                anth_idx = tool_buffers[oai_idx]["anth_idx"]
                yield ("content_block_stop", {"type": "content_block_stop", "index": anth_idx})
            stop = "end_turn"
            if finish == "tool_calls":
                stop = "tool_use"
            elif finish not in ("stop", "end_turn"):
                stop = finish
            yield ("message_delta", {
                "type": "message_delta",
                "delta": {"stop_reason": stop, "stop_sequence": None},
                "usage": {"output_tokens": 0},
            })
            yield ("message_stop", {"type": "message_stop"})

# ── HTTP Handler ────────────────────────────────────────────────────────────

class Handler(BaseHTTPRequestHandler):
    def safe_write(self, data):
        try:
            self.wfile.write(data)
            self.wfile.flush()
            return True
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            return False

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, x-api-key, anthropic-version")

    def do_OPTIONS(self):
        self.send_response(204); self._cors(); self.end_headers()

    def _json(self, code, data):
        self.send_response(code); self._cors()
        self.send_header("Content-Type", "application/json"); self.end_headers()
        self.safe_write(json.dumps(data, ensure_ascii=False).encode())

    def _err(self, code, msg):
        self._json(code, {"type": "error", "error": {"type": "invalid_request_error", "message": msg}})

    def do_GET(self):
        p = self.path.split("?")[0]
        if p in ("/v1/models", "/v1/models/"):
            models = [
                {"id": "mimo-auto", "object": "model", "created": 1700000000, "owned_by": "xiaomi"},
            ]
            self._json(200, {"object": "list", "data": models})
        elif p.startswith("/v1/models/"):
            model_id = p.split("/")[-1]
            if model_id == "mimo-auto":
                self._json(200, {"id": "mimo-auto", "object": "model", "created": 1700000000, "owned_by": "xiaomi"})
            else:
                self._err(404, f"model not found: {model_id}")
        else:
            self._err(404, "not found")

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        try:
            req = json.loads(self.rfile.read(length))
        except (json.JSONDecodeError, ValueError):
            self._err(400, "invalid json"); return
        p = self.path.split("?")[0]
        if p in ("/v1/messages", "/v1/messages/", "/messages", "/messages/"):
            self._handle_anthropic(req)
        elif p in ("/v1/chat/completions", "/v1/chat/completions/"):
            self._handle_openai(req)
        else:
            self._err(404, f"unknown: {p}")

    def _handle_anthropic(self, req):
        stream = req.get("stream", False)
        max_tokens = req.get("max_tokens", 128000)
        tools = req.get("tools") or req.get("functions")
        system = req.get("system", "")
        msgs = req.get("messages", [])

        mimo_msgs, oai_tools = _build_mimo_messages(msgs, system, tools)
        mimo_body = {
            "model": "mimo-auto", "max_tokens": max_tokens, "temperature": 1,
            "messages": mimo_msgs, "stream": stream,
            "stream_options": {"include_usage": True},
        }
        if oai_tools:
            mimo_body["tools"] = oai_tools
            mimo_body["tool_choice"] = "auto"

        upstream_resp = None
        try:
            if stream:
                upstream_resp = _mimo_chat_stream(mimo_body)
                self.send_response(200); self._cors()
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("anthropic-version", "2023-06-01")
                self.end_headers()
                for event, data in _oai_sse_to_anthropic_sse(_iter_sse_events(upstream_resp)):
                    payload = (
                        f"event: {event}\n"
                        f"data: {json.dumps(data, ensure_ascii=False)}\n\n"
                    ).encode()
                    if not self.safe_write(payload):
                        break
            else:
                result = _mimo_chat(mimo_body)
                if not isinstance(result, dict):
                    try:
                        result = json.loads(result)
                    except (json.JSONDecodeError, ValueError):
                        pass
                resp = _oai_to_anthropic_nostream(result, "mimo-auto")
                self._json(200, resp)

        except reqs.exceptions.HTTPError as e:
            status = e.response.status_code if e.response is not None else 502
            print(f"[mimo] API error: {status}", file=sys.stderr)
            self._err(502, f"MiMo {status}")

        except reqs.exceptions.Timeout:
            print("[mimo] timeout", file=sys.stderr)
            self._err(504, "upstream timeout")

        except reqs.exceptions.ConnectionError as e:
            print(f"[mimo] connection error: {e}", file=sys.stderr)
            self._err(502, "upstream connection error")

        except reqs.exceptions.RequestException as e:
            print(f"[mimo] request error: {e}", file=sys.stderr)
            self._err(502, str(e))

        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

        except Exception as e:
            print(f"[mimo] unexpected error: {e}", file=sys.stderr)
            self._err(502, str(e))

        finally:
            if upstream_resp is not None:
                upstream_resp.close()

    def _handle_openai(self, req):
        stream = req.get("stream", False)
        temperature = req.get("temperature", 1)
        oai_msgs = list(req.get("messages", []))
        tools = req.get("tools") or req.get("functions")

        has_sys = any(m.get("role") == "system" for m in oai_msgs)
        if not has_sys:
            oai_msgs.insert(0, {"role": "system", "content": "You are a helpful assistant."})
        oai_msgs.insert(1, {"role": "system", "content": MEMORY_SYSTEM})

        mimo_body = {
            "model": "mimo-auto", "max_tokens": 128000, "temperature": temperature,
            "messages": oai_msgs, "stream": stream,
            "stream_options": {"include_usage": True},
        }
        if tools:
            mimo_body["tools"] = tools
            mimo_body["tool_choice"] = "auto"

        upstream_resp = None
        try:
            if stream:
                upstream_resp = _mimo_chat_stream(mimo_body)
                self.send_response(200); self._cors()
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                for event_type, data_str in _iter_sse_events(upstream_resp):
                    line = f"data: {data_str}\n\n"
                    if not self.safe_write(line.encode()):
                        break
                self.safe_write(b"data: [DONE]\n\n")
            else:
                result = _mimo_chat(mimo_body)
                if not isinstance(result, dict):
                    try:
                        result = json.loads(result)
                    except (json.JSONDecodeError, ValueError):
                        pass
                resp = {
                    "id": result.get("id", "chatcmpl-" + uuid.uuid4().hex),
                    "object": "chat.completion",
                    "created": result.get("created", int(time.time())),
                    "model": "mimo-auto",
                    "choices": result.get("choices", []),
                    "usage": result.get("usage"),
                }
                self._json(200, resp)

        except reqs.exceptions.HTTPError as e:
            status = e.response.status_code if e.response is not None else 502
            print(f"[mimo] API error: {status}", file=sys.stderr)
            self._err(502, f"MiMo {status}")

        except reqs.exceptions.Timeout:
            print("[mimo] timeout", file=sys.stderr)
            self._err(504, "upstream timeout")

        except reqs.exceptions.ConnectionError as e:
            print(f"[mimo] connection error: {e}", file=sys.stderr)
            self._err(502, "upstream connection error")

        except reqs.exceptions.RequestException as e:
            print(f"[mimo] request error: {e}", file=sys.stderr)
            self._err(502, str(e))

        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

        except Exception as e:
            print(f"[mimo] unexpected error: {e}", file=sys.stderr)
            self._err(502, str(e))

        finally:
            if upstream_resp is not None:
                upstream_resp.close()

    def log_message(self, fmt, *args):
        print(f"[mimo] {fmt % args}", file=sys.stderr)


if __name__ == "__main__":
    Handler.allow_reuse_address = True
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    server.daemon_threads = True
    print(f"MiMo proxy on http://{HOST}:{PORT}", file=sys.stderr)
    print(f"  Anthropic /v1/messages", file=sys.stderr)
    print(f"  OpenAI   /v1/chat/completions", file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n✕", file=sys.stderr); server.server_close()
