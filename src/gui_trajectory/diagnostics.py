"""Allowlisted subprocess diagnostics without raw logs, credentials or reasoning."""

import json
import re
from collections import Counter

EVENT_TYPES = {
    "thread.started",
    "turn.started",
    "turn.completed",
    "turn.failed",
    "error",
    "item.started",
    "item.updated",
    "item.completed",
    "system",
    "assistant",
    "user",
    "result",
}
ITEM_TYPES = {"reasoning", "agent_message", "command_execution", "mcp_tool_call", "web_search"}
ERROR_CODES = (
    "model_not_found",
    "model_not_in_accessible_catalog",
    "invalid_request_error",
    "unsupported_value",
    "rate_limit_exceeded",
    "insufficient_quota",
    "invalid_api_key",
    "token_expired",
    "authentication_error",
)
MARKERS = {
    "reconnecting": "reconnecting",
    "retrying": "retrying",
    "stream_disconnected": "stream disconnected",
    "connection_reset": "connection reset",
    "connection_refused": "connection refused",
    "dns_failure": "failed to lookup address",
    "dns_resolution_failure": "could not resolve",
    "tls_error": "tls",
    "certificate_error": "certificate",
    "websocket": "websocket",
    "request_timeout": "timed out",
    "connection_closed": "connection closed",
}


def summarize(stdout, stderr, *, exit_code=None, timed_out=False):
    messages = [stderr]
    events, items, last_event = Counter(), Counter(), None
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            if re.match(r"(?i)^\s*(error|warn|retrying|reconnecting|http|failed to)\b", line):
                messages.append(line)
            continue
        if not isinstance(event, dict):
            continue
        kind = event.get("type")
        if isinstance(kind, str) and kind in EVENT_TYPES:
            events[kind] += 1
            last_event = kind
        if kind in ("error", "turn.failed") or (kind == "result" and event.get("is_error")):
            messages.append(json.dumps(event))
        item = event.get("item")
        if (
            isinstance(item, dict)
            and isinstance(item.get("type"), str)
            and item["type"] in ITEM_TYPES
        ):
            items[item["type"]] += 1
    text = "\n".join(messages).lower().replace('\\"', '"')
    statuses = sorted(
        {
            int(code)
            for code in re.findall(
                r'(?:"status"\s*:\s*|http(?:/\d(?:\.\d)?)?\s+|status(?: code)?[\s:=]+)([45]\d\d)',
                text,
            )
        }
    )
    return {
        "exit_code": exit_code,
        "timed_out": timed_out,
        "stdout_bytes": len(stdout.encode()),
        "stderr_bytes": len(stderr.encode()),
        "event_counts": dict(events),
        "item_counts": dict(items),
        "last_event": last_event,
        "http_error_statuses": statuses,
        "error_codes": [code for code in ERROR_CODES if code in text],
        "connection_markers": {
            key: text.count(value) for key, value in MARKERS.items() if value in text
        },
    }
