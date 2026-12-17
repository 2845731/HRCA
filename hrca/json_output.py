"""Parse one final JSON value or fallback tool markup from model text.

Accepts:
1. Pure JSON values (with redundant JS-style ``\\'`` apostrophe escape fix).
2. DeepSeek XML DSML tool-call tags (e.g. ``<｜DSML｜invoke name="...">``).
3. Markdown fenced `` ```json ... ``` `` blocks even with leading/trailing prose
   (prefers the last valid fenced block).
4. Balanced depth-0 ``{...}`` JSON objects when surrounded by prose, while
   strictly rejecting truncated unclosed top-level JSON objects.
"""
import json
import re


def _strip_think_optional(content):
    """Strip completed ``<think>...</think>`` tags; returns stripped text or raises on unclosed think."""
    if not isinstance(content, str) or not content.strip():
        return ""
    text = re.sub(r"<think>.*?</think>", "", content, flags=re.DOTALL | re.IGNORECASE).strip()
    if re.search(r"</?think>", text, flags=re.IGNORECASE):
        raise RuntimeError("LLM 思考内容未完整结束；不能将其当成最终答案")
    return text


def final_answer(content):
    if not isinstance(content, str) or not content.strip():
        raise RuntimeError("LLM 返回了空内容")
    text = _strip_think_optional(content)
    if not text:
        raise RuntimeError("LLM 只返回了思考内容，没有最终答案")
    return text


_FENCE_RE = re.compile(r"```(?:json)?\s*\n?([\s\S]*?)\s*```", flags=re.IGNORECASE)
_BAR = r"[\|\uff5c]"
_DSML_INVOKE_RE = re.compile(
    rf"<{_BAR}DSML{_BAR}\s*invoke\s+name\s*=\s*[\"']([^\"']+)[\"']\s*>([\s\S]*?)</{_BAR}DSML{_BAR}\s*invoke\s*>",
    flags=re.IGNORECASE,
)
_DSML_PARAM_RE = re.compile(
    rf"<{_BAR}DSML{_BAR}\s*parameter\s+name\s*=\s*[\"']([^\"']+)[\"'](?:\s+string\s*=\s*[\"']([^\"']+)[\"'])?\s*>([\s\S]*?)</{_BAR}DSML{_BAR}\s*parameter\s*>",
    flags=re.IGNORECASE,
)
_DSML_STRIP_RE = re.compile(
    rf"<{_BAR}DSML{_BAR}\s*function_calls\s*>[\s\S]*?</{_BAR}DSML{_BAR}\s*function_calls\s*>",
    flags=re.IGNORECASE,
)


def _loads_tolerant(text):
    """Decode strict JSON while fixing only redundant JS ``\\'`` escapes."""
    cleaned = text
    while True:
        try:
            return json.loads(cleaned)
        except json.JSONDecodeError as exc:
            # Some otherwise valid MiniMax JSON uses the JavaScript spelling
            # \' inside a double-quoted string. Apostrophes need no JSON escape.
            if exc.msg != "Invalid \\escape" or cleaned[exc.pos:exc.pos + 2] != "\\'":
                raise
            cleaned = cleaned[:exc.pos] + cleaned[exc.pos + 1:]


def _decode_dsml_value(raw_value, string_flag):
    if string_flag is not None and string_flag.lower() == "true":
        return raw_value
    stripped = raw_value.strip()
    if string_flag is not None and string_flag.lower() == "false":
        try:
            return _loads_tolerant(stripped)
        except json.JSONDecodeError:
            return raw_value
    if stripped in {"true", "false", "null"} or (
        stripped and stripped[0] in "{[-0123456789"
    ):
        try:
            return _loads_tolerant(stripped)
        except json.JSONDecodeError:
            return raw_value
    return raw_value


def parse_dsml_tool_calls(text):
    """Extract DeepSeek DSML XML invoke blocks into normalized tool dicts."""
    if not isinstance(text, str) or "DSML" not in text.upper():
        return []
    calls = []
    for match in _DSML_INVOKE_RE.finditer(text):
        name = match.group(1).strip()
        body = match.group(2)
        args = {}
        for pmatch in _DSML_PARAM_RE.finditer(body):
            pname = pmatch.group(1).strip()
            sflag = pmatch.group(2)
            pval = pmatch.group(3)
            args[pname] = _decode_dsml_value(pval, sflag)
        if name:
            calls.append({"name": name, "arguments": args})
    return calls


def _top_level_brace_spans(text):
    """Return (closed_spans, has_unclosed_tail) scanning only depth-0 ``{...}``."""
    spans = []
    depth = 0
    start = None
    in_string = False
    escaped = False
    for idx, ch in enumerate(text):
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == "{":
            if depth == 0:
                start = idx
            depth += 1
        elif ch == "}":
            if depth > 0:
                depth -= 1
                if depth == 0 and start is not None:
                    spans.append((start, idx + 1))
                    start = None
    return spans, depth > 0


def extract_json_object(text):
    """Extract a single JSON value (or converted DSML tool call) from raw model output."""
    cleaned = final_answer(text)
    if not cleaned:
        raise ValueError("LLM 返回了空内容")

    # 1. Exact full fenced block (fast path matching legacy behavior).
    full_fenced = re.fullmatch(r"```(?:json)?\s*\n?([\s\S]*?)\s*```", cleaned, flags=re.IGNORECASE)
    if full_fenced:
        return _loads_tolerant(full_fenced.group(1).strip())

    # 2. Direct JSON fast path.
    first_error = None
    try:
        return _loads_tolerant(cleaned)
    except json.JSONDecodeError as exc:
        first_error = exc

    # 3. DeepSeek XML DSML tool-call markup fallback.
    dsml_calls = parse_dsml_tool_calls(cleaned)
    if dsml_calls:
        preamble = _DSML_STRIP_RE.sub("", cleaned)
        preamble = _DSML_INVOKE_RE.sub("", preamble).strip()
        first = dsml_calls[0]
        args = dict(first["arguments"])
        reason_text = args.pop("reason", None)
        if not isinstance(reason_text, str) or not reason_text.strip():
            reason_text = preamble[:240] if preamble else f"调用 {first['name']}"
        return {
            "action": "tool",
            "tool": first["name"],
            "args": args,
            "reason": reason_text,
        }

    # 4. Last valid fenced Markdown JSON block (tolerates leading/trailing prose).
    fences = list(_FENCE_RE.finditer(cleaned))
    for match in reversed(fences):
        candidate = match.group(1).strip()
        if not candidate:
            continue
        try:
            return _loads_tolerant(candidate)
        except json.JSONDecodeError:
            continue
    # If there is an unclosed ``` fence tail, do not accidentally match partial prose inside it.
    if cleaned.count("```") % 2 == 1:
        raise first_error

    # 5. Balanced depth-0 {...} blocks surrounded by prose.
    spans, has_unclosed = _top_level_brace_spans(cleaned)
    if has_unclosed:
        raise first_error
    for start, end in reversed(spans):
        snippet = cleaned[start:end]
        try:
            parsed = _loads_tolerant(snippet)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            return parsed

    raise first_error


def parse_model_json(text):
    """Parse one final JSON value; tolerates prose + Markdown fences and DSML tags."""
    return extract_json_object(text)
