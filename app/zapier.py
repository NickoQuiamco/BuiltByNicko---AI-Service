import json
from datetime import datetime
from urllib.parse import urlsplit

import httpx

from .config import settings


async def rpc(client, url, headers, method, params, request_id=None):
    payload = {"jsonrpc": "2.0", "method": method, "params": params}
    if request_id is not None:
        payload["id"] = request_id
    async with client.stream("POST", url, json=payload, headers=headers,
                             follow_redirects=False) as response:
        response.raise_for_status()
        session_id = response.headers.get("Mcp-Session-Id")
        if session_id:
            headers["Mcp-Session-Id"] = session_id
        if request_id is None:
            return None
        if response.headers.get("Content-Type", "").startswith("text/event-stream"):
            async for line in response.aiter_lines():
                if line.startswith("data:"):
                    message = json.loads(line[5:])
                    if message.get("id") == request_id:
                        break
            else:
                raise ValueError("Zapier returned no MCP result")
        else:
            message = json.loads(await response.aread())
        if "error" in message or message.get("id") != request_id:
            raise ValueError("Zapier MCP request failed")
        return message["result"]


async def execute(client, mode, api, action, tool_name, params):
    url = settings.zapier_mcp_url.get_secret_value()
    endpoint = urlsplit(url)
    if endpoint.scheme != "https" or endpoint.netloc != "mcp.zapier.com":
        raise ValueError("Invalid Zapier MCP endpoint")
    headers = {"Accept": "application/json, text/event-stream"}
    try:
        server = await rpc(client, url, headers, "initialize", {
            "protocolVersion": "2025-03-26", "capabilities": {},
            "clientInfo": {"name": "BuiltByNicko", "version": "1"},
        }, 1)
        headers["MCP-Protocol-Version"] = server["protocolVersion"]
        await rpc(client, url, headers, "notifications/initialized", {})
        result = await rpc(client, url, headers, "tools/call", {
            "name": f"execute_zapier_{mode}_action",
            "arguments": {"selected_api": api, "action": action,
                          "tool_name": tool_name, "params": params},
        }, 2)
        if result.get("isError"):
            raise ValueError
        if "structuredContent" in result:
            return result["structuredContent"]
        for content in result.get("content", []):
            if content.get("type") == "text" and content["text"].lstrip().startswith(("{", "[")):
                return json.loads(content["text"])
        raise ValueError
    except (httpx.HTTPError, ValueError, TypeError, AttributeError, KeyError):
        raise ValueError("Zapier action failed") from None


async def busy_periods(client, calendar_id, start, end):
    result = await execute(client, "read", "GoogleCalendarCLIAPI", "find_busy_periods",
                           "google_calendar_find_busy_periods_in_calendar", {
                               "calendarid": calendar_id, "start_time": start.isoformat(),
                               "end_time": end.isoformat(),
                           })
    try:
        intervals = []
        for record in result["results"]:
            times = []
            for field in ("start", "end"):
                value = record.get(f"{field}__dateTime") or record[field]["dateTime"]
                times.append(datetime.fromisoformat(value))
            if any(value.utcoffset() is None for value in times) or times[0] >= times[1]:
                raise ValueError
            intervals.append(tuple(times))
        if not isinstance(result["results"], list):
            raise ValueError
        return intervals
    except (AttributeError, KeyError, TypeError, ValueError):
        raise ValueError("Invalid Zapier availability response") from None


def require_record_id(result):
    if isinstance(result, dict):
        record = result.get("result", result.get("results", result))
        if isinstance(record, list) and len(record) == 1:
            record = record[0]
        if isinstance(record, dict) and record.get("id"):
            return
    raise ValueError("Zapier did not return a record ID")


async def create_event(client, identifier, title, start, end, attendee):
    result = await execute(client, "write", "GoogleCalendarCLIAPI", "detailed_event",
                           "google_calendar_create_detailed_event", {
                               "calendarid": settings.calendar_id, "summary": title,
                               "description": f"BuiltByNicko booking reference: {identifier}",
                               "start__dateTime": start.isoformat(), "end__dateTime": end.isoformat(),
                               "attendees": [attendee], "visibility": "private",
                           })
    require_record_id(result)


async def send_inquiry(client, identifier):
    result = await execute(client, "write", "GoogleMailV2CLIAPI", "message", "gmail_send_email", {
        "to": [settings.inquiry_recipient], "subject": "New BuiltByNicko inquiry",
        "body": f"A professional inquiry was recorded. Reference: {identifier}",
    })
    require_record_id(result)
