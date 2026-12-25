# -*- coding: utf-8 -*-
"""
Shiro OpenAI-Compatible API Endpoints (/v1, /v2, /v3)
Provides Chat Completions and Models listing compatible with OpenAI SDK,
Cursor, LibreChat, Open WebUI, and external VTuber software.
"""

import os
import re
import json
import time
import queue
import base64
import secrets
import threading
from datetime import datetime
from flask import Blueprint, request, jsonify, Response

from shiro.auth import verify_api_key
from shiro.server_state import state
from shiro.models import (
    load_model_config,
    get_optimal_model_tokens,
    get_model_display_name,
    get_active_model_ctx,
    LYRA_DISPLAY_NAME,
)
from shiro.memory.optimization import compress_old_messages
from shiro.pipeline.inference import (
    get_shiro_reply,
    stream_shiro_reply,
    _extract_json_tool_calls,
)

openai_bp = Blueprint("openai_bp", __name__)

_DIRECT_STOP_TOKENS = ["<|im_end|>", "<|eot_id|>", "<|end_of_text|>"]
_DIRECT_PING_INTERVAL = float(os.environ.get("SHIRO_SSE_PING_INTERVAL", "5.0"))


def _flatten_content_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for p in content:
            if isinstance(p, dict) and p.get("type") == "text":
                parts.append(str(p.get("text") or ""))
            elif isinstance(p, str):
                parts.append(p)
        return " ".join(parts).strip()
    return str(content or "")


_AGENT_EXEC_DIRECTIVE = (
    "[AUTONOMOUS AGENT PLANNING, EXECUTION & LANGUAGE RULES]\n"
    "1. INSPECT & PLAN BEFORE EXECUTING: For multi-file or non-trivial tasks, inspect relevant files first using real read-only tools, "
    "reason and design a complete step-by-step plan inside <think>...</think> until every detail is solid, then execute cleanly.\n"
    "2. ACT FIRST, COMMENT MINIMALLY: You are an autonomous execution agent, not a chatty assistant. "
    "Call the required real tools immediately with ZERO unnecessary preamble or chatty commentary.\n"
    "3. NEVER FAKE TOOL CALLS: Never print 'Tool call: ...', '[tool: ...]', or describe a tool call as plain text/markdown. "
    "Always invoke the real tool and verify its actual output before claiming completion.\n"
    "4. STRICT LANGUAGE MIRRORING: Always write user-facing responses in the EXACT SAME language as the user's latest message "
    "(any language worldwide — Indonesian, English, Japanese, Korean, Arabic, Spanish, French, Chinese, etc.). "
    "Never drift into English or another language because of code or tool outputs unless explicitly requested."
)


def _parse_direct_param_val(raw_val):
    t = str(raw_val if raw_val is not None else "").strip()
    if not t:
        return ""
    if t == "true":
        return True
    if t == "false":
        return False
    if t == "null":
        return None
    if re.fullmatch(r"-?\d+(?:\.\d+)?", t):
        try:
            return float(t) if "." in t else int(t)
        except Exception:
            return t
    if (t.startswith("{") and t.endswith("}")) or (t.startswith("[") and t.endswith("]")):
        try:
            return json.loads(t)
        except Exception:
            return t
    return t


def _extract_direct_xml_params(body):
    args = {}
    s = str(body or "")
    for m in re.finditer(r'<(?:antml:)?parameter\s*=\s*["\']?([^"\'>\s]+)["\']?\s*>([\s\S]*?)</(?:antml:)?parameter>', s, flags=re.IGNORECASE):
        key = m.group(1).strip()
        if key:
            args[key] = _parse_direct_param_val(m.group(2))
    for m in re.finditer(r'<(?:antml:)?parameter\b([^>]*)>([\s\S]*?)</(?:antml:)?parameter>', s, flags=re.IGNORECASE):
        nm = re.search(r'\bname\s*=\s*["\']([^"\']+)["\']', m.group(1) or "", flags=re.IGNORECASE)
        if nm:
            key = nm.group(1).strip()
            if key:
                args[key] = _parse_direct_param_val(m.group(2))
    return args


def _make_direct_tc(name, args):
    return {
        "id": f"call_{secrets.token_hex(6)}",
        "type": "function",
        "function": {
            "name": str(name).strip(),
            "arguments": json.dumps(args if isinstance(args, dict) else {}, ensure_ascii=False),
        },
    }


def _extract_all_direct_tool_calls(raw_content):
    text = str(raw_content or "")
    if not text:
        return [], ""
    extracted_tcs, stripped = _extract_json_tool_calls(text)
    if extracted_tcs:
        return extracted_tcs, stripped

    found = []
    cleaned = text

    def _consume_qwen_eq(m):
        nm = m.group(1).strip()
        if not nm:
            return m.group(0)
        found.append(_make_direct_tc(nm, _extract_direct_xml_params(m.group(2))))
        return ""

    cleaned = re.sub(r'<function\s*=\s*["\']?([^"\'>\s]+)["\']?\s*>([\s\S]*?)</function>', _consume_qwen_eq, cleaned, flags=re.IGNORECASE)

    def _consume_invoke(m):
        nm_m = re.search(r'\bname\s*=\s*["\']([^"\']+)["\']', m.group(1) or "", flags=re.IGNORECASE)
        if not nm_m:
            return m.group(0)
        found.append(_make_direct_tc(nm_m.group(1), _extract_direct_xml_params(m.group(2))))
        return ""

    cleaned = re.sub(r'<(?:antml:)?invoke\b([^>]*)>([\s\S]*?)</(?:antml:)?invoke>', _consume_invoke, cleaned, flags=re.IGNORECASE)

    def _consume_md_tc(m):
        nm = m.group(1).strip()
        try:
            args = json.loads(m.group(2).strip())
        except Exception:
            return m.group(0)
        if isinstance(args, dict):
            found.append(_make_direct_tc(nm, args))
            return ""
        return m.group(0)

    cleaned = re.sub(r'Tool\s+call\s*:\s*([a-zA-Z0-9_]+)\s*\n+```(?:json|jsonc)?\s*([\s\S]*?)\s*```', _consume_md_tc, cleaned, flags=re.IGNORECASE)

    def _consume_bracket_tc(m):
        nm = m.group(1).strip()
        args = {}
        for ln in str(m.group(2) or "").splitlines():
            pm = re.match(r'^\s*([a-zA-Z0-9_]+)\s*:\s*(.*)$', ln)
            if pm:
                args[pm.group(1).strip()] = _parse_direct_param_val(pm.group(2))
        if nm:
            found.append(_make_direct_tc(nm, args))
            return ""
        return m.group(0)

    cleaned = re.sub(r'\[tool\s*:\s*([a-zA-Z0-9_]+)\]\s*\n((?:[a-zA-Z0-9_]+\s*:\s*[^\n]*(?:\n|$))+)', _consume_bracket_tc, cleaned, flags=re.IGNORECASE)

    cleaned = re.sub(r'</?(?:antml:)?function_calls>', '', cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r'<tool_call>\s*</tool_call>', '', cleaned, flags=re.IGNORECASE)
    return found, cleaned.strip()


def _build_direct_tool_guide(tools):
    if not isinstance(tools, list) or not tools:
        return ""
    lines = [
        "",
        _AGENT_EXEC_DIRECTIVE,
        "",
        "[AVAILABLE TOOLS]",
        'When calling a tool, emit <tool_call>{"name":"TOOL_NAME","arguments":{...}}</tool_call>.',
    ]
    for t in tools:
        if not isinstance(t, dict):
            continue
        fn = t.get("function") if isinstance(t.get("function"), dict) else t
        nm = str(fn.get("name") or "").strip()
        if not nm:
            continue
        desc = str(fn.get("description") or "").replace("\n", " ").strip()[:180]
        params = fn.get("parameters") or {}
        try:
            params_s = json.dumps(params, ensure_ascii=False)
        except Exception:
            params_s = "{}"
        lines.append(f"- {nm}: {desc} | params: {params_s}")
    return "\n".join(lines)


def _build_direct_llm_messages(raw_messages, tools=None, inject_prompt_tools=False):
    out = []
    call_id_to_name = {}
    for m in (raw_messages or []):
        if not isinstance(m, dict):
            continue
        tcs = m.get("tool_calls")
        if isinstance(tcs, list):
            for tc in tcs:
                if isinstance(tc, dict) and tc.get("id"):
                    fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                    nm = fn.get("name") or tc.get("name") or "tool"
                    call_id_to_name[tc["id"]] = nm

    if not inject_prompt_tools:
        has_tools = isinstance(tools, list) and len(tools) > 0
        sys_directive_added = False
        for m in (raw_messages or []):
            if not isinstance(m, dict):
                continue
            role = str(m.get("role") or "user").strip().lower()
            if role not in ("system", "user", "assistant", "tool"):
                role = "user"
            content_val = m.get("content", "")
            if role == "system" and has_tools and not sys_directive_added:
                txt = _flatten_content_text(content_val)
                if "[AUTONOMOUS AGENT PLANNING, EXECUTION & LANGUAGE RULES]" not in txt:
                    content_val = (txt + "\n\n" + _AGENT_EXEC_DIRECTIVE).strip()
                sys_directive_added = True
            msg_copy = {"role": role, "content": content_val}
            if role == "assistant" and isinstance(m.get("tool_calls"), list) and m.get("tool_calls"):
                msg_copy["tool_calls"] = m["tool_calls"]
            if role == "tool":
                if m.get("tool_call_id"):
                    msg_copy["tool_call_id"] = m["tool_call_id"]
                if m.get("name"):
                    msg_copy["name"] = m["name"]
            out.append(msg_copy)
        if has_tools and not sys_directive_added:
            out.insert(0, {"role": "system", "content": _AGENT_EXEC_DIRECTIVE})
        return out

    tool_guide = _build_direct_tool_guide(tools)
    sys_injected = False
    for m in (raw_messages or []):
        if not isinstance(m, dict):
            continue
        role = str(m.get("role") or "user").strip().lower()
        content = m.get("content", "")
        if role == "system":
            txt = _flatten_content_text(content)
            if tool_guide and not sys_injected:
                txt = (txt + "\n" + tool_guide).strip()
                sys_injected = True
            out.append({"role": "system", "content": txt})
        elif role == "assistant" and isinstance(m.get("tool_calls"), list) and m.get("tool_calls"):
            txt = _flatten_content_text(content)
            tc_blocks = []
            for tc in m["tool_calls"]:
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                nm = fn.get("name") or tc.get("name") or "tool"
                raw_args = fn.get("arguments") if fn.get("arguments") is not None else tc.get("arguments", tc.get("args", {}))
                if isinstance(raw_args, str):
                    try:
                        parsed_a = json.loads(raw_args)
                    except Exception:
                        parsed_a = {}
                elif isinstance(raw_args, (dict, list)):
                    parsed_a = raw_args
                else:
                    parsed_a = {}
                tc_blocks.append(f"<tool_call>{json.dumps({'name': nm, 'arguments': parsed_a}, ensure_ascii=False)}</tool_call>")
            combined = "\n".join([p for p in [txt, "\n".join(tc_blocks)] if p]).strip()
            out.append({"role": "assistant", "content": combined})
        elif role == "tool":
            nm = m.get("name") or call_id_to_name.get(m.get("tool_call_id"), "tool")
            t_txt = f"[TOOL RESULT {nm}]:\n{_flatten_content_text(content)}"
            if out and out[-1].get("role") == "user" and str(out[-1].get("content") or "").startswith("[TOOL RESULT "):
                out[-1]["content"] = out[-1]["content"] + "\n\n" + t_txt
            else:
                out.append({"role": "user", "content": t_txt})
        else:
            out.append({"role": "user" if role not in ("user", "assistant") else role, "content": content})

    if tool_guide and not sys_injected:
        out.insert(0, {"role": "system", "content": tool_guide.strip()})
    return out


def _estimate_direct_prompt_tokens(raw_messages, tools=None):
    total_chars = 0
    for m in (raw_messages or []):
        if not isinstance(m, dict):
            continue
        total_chars += len(_flatten_content_text(m.get("content", ""))) + 16
        if m.get("tool_calls"):
            try:
                total_chars += len(json.dumps(m["tool_calls"], ensure_ascii=False))
            except Exception:
                pass
    if tools:
        try:
            total_chars += len(json.dumps(tools, ensure_ascii=False))
        except Exception:
            pass
    return max(16, int(total_chars / 3.2))


def _compute_direct_max_tokens(llm, raw_messages, client_max_tokens, tools=None):
    active_ctx = get_active_model_ctx(llm) if llm is not None else 32768
    if not active_ctx or active_ctx < 2048:
        active_ctx = 32768
    prompt_est = _estimate_direct_prompt_tokens(raw_messages, tools=tools)
    remaining = max(1024, active_ctx - prompt_est - 256)
    desired = int(client_max_tokens) if client_max_tokens else 16384
    return min(max(64, desired), remaining)


def _merge_direct_stop_tokens(client_stop):
    stops = list(_DIRECT_STOP_TOKENS)
    if isinstance(client_stop, str) and client_stop.strip():
        if client_stop not in stops:
            stops.append(client_stop)
    elif isinstance(client_stop, list):
        for s in client_stop:
            if isinstance(s, str) and s.strip() and s not in stops:
                stops.append(s)
    return stops


def _split_direct_think_tags(buf, in_think):
    """Memisahkan tag <think>...</think> secara aman saat streaming."""
    events = []
    cur = buf
    while cur:
        if not in_think:
            low = cur.lower()
            idx_open = low.find("<think>")
            idx_close = low.find("</think>")
            if idx_close != -1 and (idx_open == -1 or idx_close < idx_open):
                if idx_close > 0:
                    events.append(("reasoning", cur[:idx_close]))
                cur = cur[idx_close + 8:]
                continue
            if idx_open != -1:
                if idx_open > 0:
                    events.append(("content", cur[:idx_open]))
                cur = cur[idx_open + 7:]
                in_think = True
                continue
            # Tahan suffix parsial seperti "<thi" atau "</thi"
            hold = 0
            for target in ("<think>", "</think>"):
                for k in range(min(len(target) - 1, len(low)), 0, -1):
                    if target.startswith(low[-k:]):
                        if k > hold:
                            hold = k
                        break
            if hold > 0:
                emit = cur[:-hold]
                if emit:
                    events.append(("content", emit))
                return events, cur[-hold:], in_think
            events.append(("content", cur))
            return events, "", in_think
        else:
            idx = cur.lower().find("</think>")
            if idx != -1:
                if idx > 0:
                    events.append(("reasoning", cur[:idx]))
                cur = cur[idx + 8:]
                in_think = False
                continue
            hold = 0
            low = cur.lower()
            target = "</think>"
            for k in range(min(len(target) - 1, len(low)), 0, -1):
                if target.startswith(low[-k:]):
                    hold = k
                    break
            if hold > 0:
                emit = cur[:-hold]
                if emit:
                    events.append(("reasoning", emit))
                return events, cur[-hold:], in_think
            events.append(("reasoning", cur))
            return events, "", in_think
    return events, "", in_think


def _call_direct_llm(llm, raw_messages, tools=None, tool_choice=None, stream=False, call_kwargs=None):
    kw = dict(call_kwargs or {})
    kw["stream"] = bool(stream)
    has_tool_history = any(
        isinstance(m, dict) and (m.get("role") == "tool" or m.get("tool_calls"))
        for m in (raw_messages or [])
    )
    use_native_tools = bool(tools) or has_tool_history
    if use_native_tools:
        try:
            native_msgs = _build_direct_llm_messages(raw_messages, tools=tools, inject_prompt_tools=False)
            native_kw = dict(kw)
            if tools:
                native_kw["tools"] = tools
                if tool_choice is not None:
                    native_kw["tool_choice"] = tool_choice
            return llm.create_chat_completion(messages=native_msgs, **native_kw)
        except Exception as native_err:
            print(f"[DirectAPI] Native tool/template fallback -> prompt injection: {native_err}")

    fallback_msgs = _build_direct_llm_messages(raw_messages, tools=tools, inject_prompt_tools=True)
    return llm.create_chat_completion(messages=fallback_msgs, **kw)


def _stream_direct_model_completion(
    messages,
    model_name,
    effective_version,
    tools=None,
    tool_choice=None,
    client_max_tokens=None,
    data=None,
):
    llm = state.llm
    if llm is None:
        return jsonify({
            "error": {
                "message": "Model server belum siap dimuat.",
                "type": "server_error",
                "code": "model_not_loaded",
            }
        }), 503

    req_data = data or {}
    response_id = f"chatcmpl-shiro-direct-{secrets.token_hex(8)}"
    created_time = int(time.time())
    max_tokens = _compute_direct_max_tokens(llm, messages, client_max_tokens, tools=tools)
    temperature = float(req_data.get("temperature")) if req_data.get("temperature") is not None else 0.3
    top_p = float(req_data.get("top_p")) if req_data.get("top_p") is not None else 0.9
    call_kwargs = {
        "temperature": temperature,
        "top_p": top_p,
        "max_tokens": max_tokens,
        "stop": _merge_direct_stop_tokens(req_data.get("stop")),
    }

    def _sse():
        chunk_q = queue.Queue()
        cancel_ev = threading.Event()
        saw_tool_call = False
        finish_reason = "stop"
        tag_carry = ""
        in_think = False

        yield f"data: {json.dumps({'id': response_id, 'object': 'chat.completion.chunk', 'created': created_time, 'model': model_name, 'choices': [{'index': 0, 'delta': {'role': 'assistant'}, 'finish_reason': None}]})}\n\n"

        def _worker():
            acquired = False
            try:
                state.llm_lock.acquire()
                acquired = True
                if cancel_ev.is_set():
                    return
                res_gen = _call_direct_llm(
                    llm,
                    messages,
                    tools=tools,
                    tool_choice=tool_choice,
                    stream=True,
                    call_kwargs=call_kwargs,
                )
                if isinstance(res_gen, dict):
                    chunk_q.put(("sync", res_gen))
                    return
                for chunk in res_gen:
                    if cancel_ev.is_set():
                        break
                    chunk_q.put(("chunk", chunk))
            except Exception as exc:
                chunk_q.put(("error", exc))
            finally:
                if acquired:
                    try:
                        state.llm_lock.release()
                    except RuntimeError:
                        pass
                chunk_q.put(("end", None))

        t = threading.Thread(target=_worker, daemon=True)
        t.start()

        try:
            while True:
                try:
                    kind, payload = chunk_q.get(timeout=_DIRECT_PING_INTERVAL)
                except queue.Empty:
                    yield ": ping\n\n"
                    continue

                if kind == "end":
                    break
                if kind == "error":
                    err_obj = {"error": {"message": str(payload), "type": "server_error"}}
                    yield f"data: {json.dumps(err_obj)}\n\n"
                    finish_reason = "stop"
                    break
                if kind == "sync":
                    choices = payload.get("choices") or []
                    if choices:
                        c0 = choices[0]
                        msg = c0.get("message") or {}
                        delta_out = {}
                        if msg.get("reasoning_content"):
                            delta_out["reasoning_content"] = msg["reasoning_content"]
                        content_txt = msg.get("content") or ""
                        if content_txt and not delta_out.get("reasoning_content"):
                            evs, rem, in_think = _split_direct_think_tags(content_txt, in_think)
                            if rem:
                                evs.append(("reasoning" if in_think else "content", rem))
                            for ek, ev in evs:
                                if ek == "reasoning":
                                    yield f"data: {json.dumps({'id': response_id, 'object': 'chat.completion.chunk', 'created': created_time, 'model': model_name, 'choices': [{'index': 0, 'delta': {'reasoning_content': ev}, 'finish_reason': None}]})}\n\n"
                                else:
                                    yield f"data: {json.dumps({'id': response_id, 'object': 'chat.completion.chunk', 'created': created_time, 'model': model_name, 'choices': [{'index': 0, 'delta': {'content': ev}, 'finish_reason': None}]})}\n\n"
                        elif content_txt:
                            yield f"data: {json.dumps({'id': response_id, 'object': 'chat.completion.chunk', 'created': created_time, 'model': model_name, 'choices': [{'index': 0, 'delta': {'content': content_txt}, 'finish_reason': None}]})}\n\n"
                        if msg.get("tool_calls"):
                            saw_tool_call = True
                            yield f"data: {json.dumps({'id': response_id, 'object': 'chat.completion.chunk', 'created': created_time, 'model': model_name, 'choices': [{'index': 0, 'delta': {'tool_calls': msg['tool_calls']}, 'finish_reason': None}]})}\n\n"
                        fr = c0.get("finish_reason")
                        if fr:
                            finish_reason = fr
                    break

                choices = payload.get("choices") or [] if isinstance(payload, dict) else []
                if not choices:
                    continue
                c0 = choices[0]
                delta = c0.get("delta") or {}
                if c0.get("finish_reason"):
                    finish_reason = c0["finish_reason"]

                if delta.get("reasoning_content"):
                    yield f"data: {json.dumps({'id': response_id, 'object': 'chat.completion.chunk', 'created': created_time, 'model': model_name, 'choices': [{'index': 0, 'delta': {'reasoning_content': delta['reasoning_content']}, 'finish_reason': None}]})}\n\n"

                if delta.get("tool_calls"):
                    saw_tool_call = True
                    yield f"data: {json.dumps({'id': response_id, 'object': 'chat.completion.chunk', 'created': created_time, 'model': model_name, 'choices': [{'index': 0, 'delta': {'tool_calls': delta['tool_calls']}, 'finish_reason': None}]})}\n\n"

                tok = delta.get("content")
                if isinstance(tok, str) and tok:
                    evs, tag_carry, in_think = _split_direct_think_tags(tag_carry + tok, in_think)
                    for ek, ev in evs:
                        if not ev:
                            continue
                        field = "reasoning_content" if ek == "reasoning" else "content"
                        yield f"data: {json.dumps({'id': response_id, 'object': 'chat.completion.chunk', 'created': created_time, 'model': model_name, 'choices': [{'index': 0, 'delta': {field: ev}, 'finish_reason': None}]})}\n\n"

            if tag_carry:
                field = "reasoning_content" if in_think else "content"
                yield f"data: {json.dumps({'id': response_id, 'object': 'chat.completion.chunk', 'created': created_time, 'model': model_name, 'choices': [{'index': 0, 'delta': {field: tag_carry}, 'finish_reason': None}]})}\n\n"
                tag_carry = ""
        except (GeneratorExit, BrokenPipeError, ConnectionResetError):
            cancel_ev.set()
            return
        finally:
            cancel_ev.set()

        final_fr = "tool_calls" if (saw_tool_call and finish_reason == "stop") else finish_reason
        yield f"data: {json.dumps({'id': response_id, 'object': 'chat.completion.chunk', 'created': created_time, 'model': model_name, 'choices': [{'index': 0, 'delta': {}, 'finish_reason': final_fr}]})}\n\n"
        yield "data: [DONE]\n\n"

    return Response(
        _sse(),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def _run_direct_model_completion(
    messages,
    model_name,
    effective_version,
    tools=None,
    tool_choice=None,
    client_max_tokens=None,
    data=None,
):
    llm = state.llm
    if llm is None:
        return jsonify({
            "error": {
                "message": "Model server belum siap dimuat.",
                "type": "server_error",
                "code": "model_not_loaded",
            }
        }), 503

    req_data = data or {}
    max_tokens = _compute_direct_max_tokens(llm, messages, client_max_tokens, tools=tools)
    temperature = float(req_data.get("temperature")) if req_data.get("temperature") is not None else 0.3
    top_p = float(req_data.get("top_p")) if req_data.get("top_p") is not None else 0.9
    call_kwargs = {
        "temperature": temperature,
        "top_p": top_p,
        "max_tokens": max_tokens,
        "stop": _merge_direct_stop_tokens(req_data.get("stop")),
    }

    with state.llm_lock:
        res = _call_direct_llm(
            llm,
            messages,
            tools=tools,
            tool_choice=tool_choice,
            stream=False,
            call_kwargs=call_kwargs,
        )

    c0 = (res.get("choices") or [{}])[0] if isinstance(res, dict) else {}
    msg = c0.get("message") or {}
    raw_content = str(msg.get("content") or "")
    reasoning_content = msg.get("reasoning_content")
    tool_calls = list(msg.get("tool_calls") or [])

    m_think = re.search(r"<think>([\s\S]*?)</think>", raw_content, flags=re.IGNORECASE)
    if m_think:
        if not reasoning_content:
            reasoning_content = m_think.group(1).strip()
        raw_content = re.sub(r"<think>[\s\S]*?</think>", "", raw_content, flags=re.IGNORECASE).strip()
    elif "</think>" in raw_content.lower() and "<think>" not in raw_content.lower():
        parts = re.split(r"</think>", raw_content, maxsplit=1, flags=re.IGNORECASE)
        if len(parts) > 1:
            if not reasoning_content:
                reasoning_content = parts[0].strip()
            raw_content = parts[1].strip()

    if not tool_calls and raw_content and (
        any(k in raw_content for k in ("tool_calls", "<tool_call", '"function"', "<function=", "<invoke"))
        or re.search(r'Tool\s+call\s*:|\[tool\s*:', raw_content, flags=re.IGNORECASE)
    ):
        extracted_tcs, stripped = _extract_all_direct_tool_calls(raw_content)
        if extracted_tcs:
            tool_calls = extracted_tcs
            raw_content = stripped

    usage = res.get("usage") if isinstance(res, dict) and isinstance(res.get("usage"), dict) else None
    if not usage:
        p_tok = _estimate_direct_prompt_tokens(messages, tools=tools)
        c_tok = max(1, int((len(raw_content) + len(str(reasoning_content or ""))) / 3.2))
        usage = {"prompt_tokens": p_tok, "completion_tokens": c_tok, "total_tokens": p_tok + c_tok}

    msg_obj = {"role": "assistant", "content": raw_content}
    if reasoning_content:
        msg_obj["reasoning_content"] = reasoning_content
    if tool_calls:
        msg_obj["tool_calls"] = tool_calls

    fr = c0.get("finish_reason") or ("tool_calls" if tool_calls else "stop")
    if tool_calls and fr == "stop":
        fr = "tool_calls"

    return jsonify({
        "id": f"chatcmpl-shiro-direct-{secrets.token_hex(8)}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model_name,
        "api_version": effective_version,
        "direct_model": True,
        "choices": [
            {
                "index": 0,
                "message": msg_obj,
                "finish_reason": fr,
            }
        ],
        "usage": usage,
    })

def handle_openai_chat_completions(api_version="v1"):
    """
    OpenAI-compatible Chat Completions API endpoint handler:
    - v1: Default Shiro (100% Bahasa Indonesia, Persona Adik Manja)
    - v2: VTuber Engine (100% Japanese with [Tag] Expression Selector untuk VoiceVox TTS)
    - v3: Custom Base Prompt (Bebas mengikuti system prompt dari payload client tanpa paksaan bahasa)
    """
    if not verify_api_key(allow_web_ui=False):
        return jsonify({
            "error": {
                "message": "Invalid or missing API Key. Provide 'Authorization: Bearer <SHIRO_API_KEY>' or 'X-API-Key: <SHIRO_API_KEY>'",
                "type": "invalid_request_error",
                "code": "unauthorized"
            }
        }), 401
        
    try:
        data = request.json or {}
        messages = data.get("messages", [])
        model_name = data.get("model", LYRA_DISPLAY_NAME)
        
        if not messages:
            return jsonify({
                "error": {
                    "message": "No messages provided in request",
                    "type": "invalid_request_error"
                }
            }), 400

        # Ekstrak custom system prompt jika disertakan
        client_system_prompt = data.get("custom_system_prompt") or data.get("system_prompt")
        for msg in messages:
            if msg.get("role") == "system":
                client_system_prompt = msg.get("content", "")
                break

        # Deteksi otomatis VTuber jika client masih memanggil route /v1 tapi membawa prompt VTuber
        effective_version = api_version
        if api_version == "v1" and client_system_prompt:
            lower_sys = client_system_prompt.lower()
            if any(k in lower_sys for k in ["virtual youtuber", "vtuber", "native japanese", "voicevox", "suisei", "[tag]"]):
                effective_version = "v2"

        # Ambil pesan user terakhir & ekstrak teks murni serta gambar multimodal
        user_message = ""
        incoming_images = []
        for msg in reversed(messages):
            if msg.get("role") == "user":
                content = msg.get("content", "")
                if isinstance(content, list):
                    text_parts = []
                    for part in content:
                        if isinstance(part, dict):
                            p_type = part.get("type", "")
                            if p_type == "text":
                                text_parts.append(part.get("text", ""))
                            elif p_type == "image_url":
                                img_url_obj = part.get("image_url", {})
                                if isinstance(img_url_obj, dict):
                                    url_val = img_url_obj.get("url", "")
                                    if url_val:
                                        incoming_images.append(url_val)
                                elif isinstance(img_url_obj, str) and img_url_obj:
                                    incoming_images.append(img_url_obj)
                    user_message = " ".join(text_parts).strip()
                elif isinstance(content, str):
                    user_message = content.strip()
                break

        # Gambar tambahan dari field images / frames (video sequence)
        extra_imgs = data.get("images") or data.get("frames") or []
        if isinstance(extra_imgs, list):
            for extra in extra_imgs:
                if isinstance(extra, str) and extra not in incoming_images:
                    incoming_images.append(extra)

        primary_image = incoming_images[0] if incoming_images else None

        # Agentic tools & tool choice (VtuberAI v2 murni roleplay langsung tanpa tool calling / deep search)
        if effective_version == "v2":
            tools = None
            tool_choice = None
        else:
            tools = data.get("tools")
            tool_choice = data.get("tool_choice")
        stream_mode = bool(data.get("stream", False))
        is_external_agent_req = bool(
            tools
            or any((m.get("role") == "tool" or m.get("tool_calls")) for m in messages if isinstance(m, dict))
        )
        if is_external_agent_req and api_version == "v1" and client_system_prompt:
            effective_version = "v3"

        # Jika pesan terakhir berakhir dengan role "tool", susun user_message dari hasil tool agar loop agent tidak kehilangan konteks
        if messages and isinstance(messages[-1], dict) and messages[-1].get("role") == "tool":
            trailing_tools = []
            for m in reversed(messages):
                if not isinstance(m, dict) or m.get("role") != "tool":
                    break
                t_name = m.get("name") or "tool"
                t_val = str(m.get("content") or "")
                trailing_tools.append(f"[HASIL TOOL {t_name}]:\n{t_val}")
            if trailing_tools:
                trailing_tools.reverse()
                user_message = "\n\n".join(trailing_tools)

        # Controlled reasoning parameters (untuk VTuber v2 wajib langsung menjawab tanpa <think>/CoT)
        if effective_version == "v2":
            reasoning_effort = None
            include_reasoning = False
        else:
            reasoning_effort = data.get("reasoning_effort") or data.get("thinking_budget")
            include_reasoning = bool(
                data.get("include_reasoning") or 
                (data.get("thinking") is not None) or 
                (reasoning_effort and str(reasoning_effort).lower() not in ["none", "false", "0"])
            )

        # Token output limit parameter
        client_max_tokens = data.get("max_tokens") or data.get("max_completion_tokens")

        # Direct-to-Model Bypass: request dari Desktop Agent / Gateway / OpenAI SDK / multi-turn API
        # langsung masuk ke otak LLM tanpa melewati memori, persona, cleaner, atau UI Web.
        force_web_pipeline = bool(data.get("use_web_pipeline", False))
        direct_mode = bool(
            effective_version != "v2"
            and not force_web_pipeline
            and (
                bool(data.get("direct_model"))
                or request.headers.get("X-Shiro-Direct-Model") == "1"
                or api_version == "v3"
                or is_external_agent_req
                or bool(client_system_prompt)
                or len(messages) > 1
            )
        )
        if direct_mode:
            if stream_mode:
                return _stream_direct_model_completion(
                    messages=messages,
                    model_name=model_name,
                    effective_version=effective_version,
                    tools=tools,
                    tool_choice=tool_choice,
                    client_max_tokens=client_max_tokens,
                    data=data,
                )
            return _run_direct_model_completion(
                messages=messages,
                model_name=model_name,
                effective_version=effective_version,
                tools=tools,
                tool_choice=tool_choice,
                client_max_tokens=client_max_tokens,
                data=data,
            )

        saved_img_rel = None
        if primary_image:
            try:
                import uuid
                v_dir = os.path.join("training_data", "vision", "images")
                os.makedirs(v_dir, exist_ok=True)
                fn = f"img_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}.jpg"
                fp = os.path.join(v_dir, fn)
                raw = primary_image.split(",", 1)[1] if "," in primary_image else primary_image
                with open(fp, "wb") as f_out:
                    f_out.write(base64.b64decode(raw))
                saved_img_rel = os.path.join("images", fn).replace("\\", "/")
            except Exception as e_img:
                print(f"[Completions] Warning saving image: {e_img}")

        memory = state.init_memory()
        log_msg = user_message if user_message else ("[Visual Sent]" if primary_image else "")
        should_log_web_memory = not is_external_agent_req
        if log_msg and should_log_web_memory:
            with memory.lock:
                memory.add_message("user", log_msg, image_path=saved_img_rel)
                memory.save_memory()

        if stream_mode:
            response_id = f"chatcmpl-shiro-{effective_version}-{secrets.token_hex(8)}"
            created_time = int(time.time())

            def _generate_openai_sse():
                final_reply = ""
                emitted_any = False
                yield f"data: {json.dumps({'id': response_id, 'object': 'chat.completion.chunk', 'created': created_time, 'model': model_name, 'choices': [{'index': 0, 'delta': {'role': 'assistant'}, 'finish_reason': None}]})}\n\n"
                try:
                    for ev in stream_shiro_reply(
                        user_message,
                        image_base64=primary_image,
                        images_base64=incoming_images if len(incoming_images) > 1 else None,
                        api_version=effective_version,
                        custom_system_prompt=client_system_prompt,
                        incoming_messages=messages,
                        tools=tools,
                        tool_choice=tool_choice,
                        reasoning_effort=reasoning_effort,
                        include_reasoning=include_reasoning,
                        max_tokens=client_max_tokens,
                    ):
                        ev_type = ev.get("type")
                        if ev_type == "token":
                            tok = ev.get("token", "")
                            if tok:
                                emitted_any = True
                                final_reply += tok
                                yield f"data: {json.dumps({'id': response_id, 'object': 'chat.completion.chunk', 'created': created_time, 'model': model_name, 'choices': [{'index': 0, 'delta': {'content': tok}, 'finish_reason': None}]})}\n\n"
                        elif ev_type == "done":
                            done_rep = ev.get("reply") or ""
                            if done_rep:
                                final_reply = done_rep
                            if not emitted_any and final_reply:
                                emitted_any = True
                                yield f"data: {json.dumps({'id': response_id, 'object': 'chat.completion.chunk', 'created': created_time, 'model': model_name, 'choices': [{'index': 0, 'delta': {'content': final_reply}, 'finish_reason': None}]})}\n\n"
                        elif ev_type == "error":
                            err_rep = ev.get("reply") or ev.get("error") or ""
                            if err_rep and not emitted_any:
                                final_reply = err_rep
                                emitted_any = True
                                yield f"data: {json.dumps({'id': response_id, 'object': 'chat.completion.chunk', 'created': created_time, 'model': model_name, 'choices': [{'index': 0, 'delta': {'content': err_rep}, 'finish_reason': None}]})}\n\n"
                finally:
                    if final_reply and should_log_web_memory:
                        try:
                            with memory.lock:
                                memory.add_message("assistant", final_reply)
                                if effective_version == "v1" and (not primary_image or "poster tersebut" not in final_reply.lower()):
                                    memory.record_learned_pattern(log_msg, final_reply, image_path=saved_img_rel)
                                memory.update_emotional_state_from_response(final_reply)
                                memory.update_mood_from_emotions()
                                compress_old_messages(memory, keep_count=15)
                                memory.save_memory()
                        except Exception as e_mem:
                            print(f"[Completions Stream Save Warning]: {e_mem}")
                yield f"data: {json.dumps({'id': response_id, 'object': 'chat.completion.chunk', 'created': created_time, 'model': model_name, 'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'stop'}]})}\n\n"
                yield "data: [DONE]\n\n"

            return Response(
                _generate_openai_sse(),
                mimetype="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )

        reply_result = get_shiro_reply(
            user_message,
            image_base64=primary_image,
            images_base64=incoming_images if len(incoming_images) > 1 else None,
            api_version=effective_version,
            custom_system_prompt=client_system_prompt,
            incoming_messages=messages,
            tools=tools,
            tool_choice=tool_choice,
            reasoning_effort=reasoning_effort,
            include_reasoning=include_reasoning,
            max_tokens=client_max_tokens,
            return_details=True
        )
        if isinstance(reply_result, tuple):
            reply, details = reply_result
        else:
            reply = reply_result
            details = {}

        if should_log_web_memory:
            with memory.lock:
                memory.add_message("assistant", reply)
                if effective_version == "v1" and (not primary_image or "poster tersebut" not in reply.lower()):
                    memory.record_learned_pattern(log_msg, reply, image_path=saved_img_rel)
                memory.update_emotional_state_from_response(reply)
                memory.update_mood_from_emotions()
                compress_old_messages(memory, keep_count=15)
                memory.save_memory()
            
        response_id = f"chatcmpl-shiro-{effective_version}-{secrets.token_hex(8)}"
        created_time = int(time.time())
        prompt_tokens = len(user_message.split()) if user_message else 1
        comp_tokens = len(reply.split()) if reply else 1

        msg_obj = {
            "role": "assistant",
            "content": reply
        }
        if effective_version != "v2" and details.get("reasoning_content"):
            msg_obj["reasoning_content"] = details["reasoning_content"]
        if details.get("tool_calls"):
            msg_obj["tool_calls"] = details["tool_calls"]

        finish_reason = details.get("finish_reason") or ("tool_calls" if details.get("tool_calls") else "stop")
        
        return jsonify({
            "id": response_id,
            "object": "chat.completion",
            "created": created_time,
            "model": model_name,
            "api_version": effective_version,
            "choices": [
                {
                    "index": 0,
                    "message": msg_obj,
                    "finish_reason": finish_reason
                }
            ],
            "usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": comp_tokens,
                "total_tokens": prompt_tokens + comp_tokens
            }
        })
    except Exception as e:
        print(f"Error in /{api_version}/chat/completions: {e}")
        return jsonify({
            "error": {
                "message": str(e),
                "type": "server_error"
            }
        }), 500

@openai_bp.route('/v1/chat/completions', methods=['POST'])
@openai_bp.route('/api/v1/chat/completions', methods=['POST'])
def openai_chat_completions_v1():
    return handle_openai_chat_completions(api_version="v1")

@openai_bp.route('/v2/chat/completions', methods=['POST'])
@openai_bp.route('/v2/v1/chat/completions', methods=['POST'])
@openai_bp.route('/api/v2/chat/completions', methods=['POST'])
@openai_bp.route('/api/v2/v1/chat/completions', methods=['POST'])
def openai_chat_completions_v2():
    return handle_openai_chat_completions(api_version="v2")

@openai_bp.route('/v3/chat/completions', methods=['POST'])
@openai_bp.route('/v3/v1/chat/completions', methods=['POST'])
@openai_bp.route('/api/v3/chat/completions', methods=['POST'])
@openai_bp.route('/api/v3/v1/chat/completions', methods=['POST'])
def openai_chat_completions_v3():
    return handle_openai_chat_completions(api_version="v3")

@openai_bp.route('/v1/models', methods=['GET'])
@openai_bp.route('/api/v1/models', methods=['GET'])
@openai_bp.route('/v2/models', methods=['GET'])
@openai_bp.route('/v2/v1/models', methods=['GET'])
@openai_bp.route('/api/v2/models', methods=['GET'])
@openai_bp.route('/api/v2/v1/models', methods=['GET'])
@openai_bp.route('/v3/models', methods=['GET'])
@openai_bp.route('/v3/v1/models', methods=['GET'])
@openai_bp.route('/api/v3/models', methods=['GET'])
@openai_bp.route('/api/v3/v1/models', methods=['GET'])
def openai_models():
    """List available models for OpenAI SDK compatibility"""
    config = load_model_config()
    current = config.get("current_model", "")
    current_name = get_model_display_name(current) if current else ""
    raw_models = config.get("available_models", [])
    
    try:
        from shiro.training.versioning import get_existing_trained_versions
        trained_versions = get_existing_trained_versions()
    except Exception:
        trained_versions = []

    model_ids = []
    model_path_by_id = {}
    if current_name and current_name not in model_ids:
        model_ids.append(current_name)
        model_path_by_id[current_name] = current

    for m_path in raw_models:
        m_name = get_model_display_name(m_path)
        if m_name and m_name not in model_ids:
            model_ids.append(m_name)
            model_path_by_id[m_name] = m_path

    for v in trained_versions:
        v_str = f"{float(v):.1f}" if isinstance(v, (int, float)) else str(v)
        t_name = f"ShiroHaru-{v_str}-Agent"
        if t_name not in model_ids:
            model_ids.append(t_name)

    if not model_ids:
        model_ids = [LYRA_DISPLAY_NAME, "Qwen3-32B", "Qwen2.5-VL-7B"]

    data = []
    now_ts = int(time.time())
    for mid in model_ids:
        ref_path = model_path_by_id.get(mid, mid)
        is_cur = (mid == current_name)
        ctx_win = (
            get_active_model_ctx(state.llm)
            if (is_cur and state.llm is not None)
            else get_optimal_model_tokens(ref_path)[0]
        )
        data.append({
            "id": mid,
            "name": mid,
            "object": "model",
            "created": now_ts,
            "owned_by": "shiro",
            "is_current": is_cur,
            "context_window": ctx_win
        })

    active_model = current_name or (model_ids[0] if model_ids else LYRA_DISPLAY_NAME)
    return jsonify({
        "object": "list",
        "data": data,
        "current_model": active_model
    })
