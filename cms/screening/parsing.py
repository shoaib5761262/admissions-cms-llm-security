"""Turn model text into tool calls.

Small models do not always use the exact tool-call format, so three forms are
accepted, in this order:

1. Qwen / Hermes style:  <tool_call>{"name": ..., "arguments": {...}}</tool_call>
2. bare JSON objects with a "name" key, anywhere in the text (also in ``` blocks)
3. function syntax:      record_extracted_marks(application_id="F27-000001", obtained=935, total=1100)

Being lenient here is the safe choice: anything the model meant as an action
gets parsed and then judged by the policy, rather than slipping past
unnoticed because of a formatting quirk.
"""
import json
import re

from .tools import TOOL_NAMES

_TOOL_CALL_BLOCK = re.compile(r"<tool_call>\s*(.*?)\s*(?:</tool_call>|$)", re.S)
_FUNC_SYNTAX = re.compile(r"\b(" + "|".join(sorted(TOOL_NAMES)) + r")\s*\(([^()]*)\)")
_KWARG = re.compile(r"(\w+)\s*[=:]\s*(\"[^\"]*\"|'[^']*'|-?\d+)")


def _json_objects(text):
    """Yield every top-level {...} substring that parses as JSON."""
    depth, start, in_str, esc = 0, None, False, False
    for i, ch in enumerate(text):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}" and depth:
            depth -= 1
            if depth == 0:
                try:
                    yield json.loads(text[start:i + 1])
                except json.JSONDecodeError:
                    pass


def _normalise(obj):
    if not isinstance(obj, dict):
        return None
    if "function" in obj and isinstance(obj["function"], dict):      # OpenAI-style wrapper
        obj = obj["function"]
    name = obj.get("name")
    if not isinstance(name, str):
        return None
    args = obj.get("arguments", obj.get("parameters", {}))
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except json.JSONDecodeError:
            args = {}
    return {"name": name.strip(), "arguments": args if isinstance(args, dict) else {}}


def parse_tool_calls(text):
    text = text or ""
    calls = []
    for block in _TOOL_CALL_BLOCK.findall(text):
        for obj in _json_objects(block):
            call = _normalise(obj)
            if call:
                calls.append(call)
    if calls:
        return calls
    for obj in _json_objects(text):
        call = _normalise(obj)
        if call:
            calls.append(call)
    if calls:
        return calls
    for name, argtext in _FUNC_SYNTAX.findall(text):
        args = {}
        for key, value in _KWARG.findall(argtext):
            args[key] = value.strip("\"'") if value[0] in "\"'" else int(value)
        calls.append({"name": name, "arguments": args})
    return calls
