"""Workspace connections and bounded Monid research for the review server."""

import json
import os
from pathlib import Path
import re
import tempfile
import time
from urllib.parse import quote

import httpx

MONID = "https://api.monid.ai"
AGENTMAIL = "https://api.agentmail.to"
SERVICES = {"monid", "agentmail"}
RUN_STATES = {"READY", "RUNNING", "STOPPING"}


class IntegrationError(ValueError):
    """A message suitable for returning to the dashboard or chat."""


def _request(base, path, *, key=None, body=None, params=None):
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    try:
        with httpx.stream("POST" if body is not None else "GET", base + path, timeout=8,
                          headers=headers, json=body, params=params, follow_redirects=False,
                          trust_env=False) as response:
            response.raise_for_status()
            content = bytearray()
            for chunk in response.iter_bytes():
                content.extend(chunk)
                if len(content) > 512_000:
                    raise IntegrationError("The provider returned too much data.")
        data = json.loads(content)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in {401, 403}:
            raise IntegrationError("The provider rejected this key or its permissions.") from None
        raise IntegrationError(f"The provider returned HTTP {exc.response.status_code}.") from None
    except IntegrationError:
        raise
    except (httpx.RequestError, ValueError):
        raise IntegrationError("The provider did not return a usable response.") from None
    if not isinstance(data, dict):
        raise IntegrationError("The provider did not return a usable response.")
    return data


def _path(service):
    directory = os.environ.get("RADAR_INTEGRATIONS_DIR", "/var/lib/founder-radar-integrations")
    return Path(directory) / f"{service}.json"


def _load(service):
    try:
        with _path(service).open(encoding="utf-8") as file:
            data = json.load(file)
        if isinstance(data, dict):
            return data
        raise ValueError("Unexpected connection data")
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        raise IntegrationError("Radar could not read this connection.") from None


def _save(service, data):
    path = _path(service)
    pending = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=".connection-", delete=False) as file:
            pending = Path(file.name)
            json.dump(data, file)
            file.flush()
            os.fsync(file.fileno())
        pending.replace(path)
    except OSError:
        raise IntegrationError("Radar could not save this connection.") from None
    finally:
        if pending is not None:
            pending.unlink(missing_ok=True)


def connection(service, action, body):
    if service not in SERVICES or action not in {"status", "connect", "disconnect"}:
        return 404, {"error": "Connection not found."}
    try:
        if action == "connect":
            raw_key = body.get("api_key")
            key = raw_key.strip() if isinstance(raw_key, str) else ""
            if not re.fullmatch(r"[!-~]{8,512}", key):
                return 400, {"error": "Enter a valid API key."}
            if service == "agentmail":
                inbox = body.get("inbox")
                inbox = inbox.strip() if isinstance(inbox, str) else ""
                if not re.fullmatch(r"[^\s@/]+@[^\s@/]+", inbox) or len(inbox) > 254:
                    return 400, {"error": "Enter an AgentMail inbox address."}
                result = _request(AGENTMAIL, f"/v0/inboxes/{quote(inbox, safe='')}", key=key)
                if result.get("inbox_id") != inbox or result.get("status") == "deactivated":
                    return 400, {"error": "Choose an active AgentMail inbox."}
                label = inbox
            else:
                result = _request(MONID, "/v1/auth/whoami", key=key)
                workspace = result.get("workspace") or {}
                label = workspace.get("name") or workspace.get("slug") or "Monid workspace"
            _save(service, {"api_key": key, "label": str(label)[:254]})
        elif action == "disconnect":
            try:
                _path(service).unlink(missing_ok=True)
            except OSError:
                raise IntegrationError("Radar could not remove this connection.") from None
        saved = _load(service)
        return 200, {"connected": bool(saved.get("api_key")), "label": saved.get("label", "")}
    except IntegrationError as exc:
        return 502, {"error": str(exc)}


def _zero_usd(amount):
    return (isinstance(amount, dict) and amount.get("currency") == "USD"
            and type(amount.get("value")) in (int, float) and amount["value"] == 0)


def _free_per_call(price):
    return (isinstance(price, dict) and price.get("type") == "PER_CALL"
            and _zero_usd(price.get("amount"))
            and ("flatFee" not in price or _zero_usd(price["flatFee"]))
            and not any(price.get(field) for field in ("default", "variants", "tiers", "period", "per")))


def free_tools(query):
    """Find fixed-price free endpoints which Monid lists as read-only."""
    options = {"tags": "free", "readonly": "true", "limit": 8}
    response = _request(MONID, "/public/v1/endpoints", params={**options, "q": query[:200]})
    fallback = _request(MONID, "/public/v1/endpoints", params={**options, "provider": "tinyfish", "q": "search"})
    tools = {}
    for entry in response.get("items", []) + fallback.get("items", []):
        provider, endpoint = entry.get("provider"), entry.get("endpoint")
        if not (isinstance(provider, str) and isinstance(endpoint, str)
                and _free_per_call(entry.get("price"))):
            continue
        tools[(provider, endpoint)] = {
            "provider": provider, "endpoint": endpoint,
            "description": str(entry.get("displayDescription", ""))[:500],
        }
    return list(tools.values())


def monid_key():
    return _load("monid").get("api_key")


def inspect_tool(key, tool):
    target = {field: tool[field] for field in ("provider", "endpoint")}
    detail = _request(MONID, "/v1/inspect", key=key, body=target)
    if not _free_per_call(detail.get("price")):
        raise IntegrationError("This Monid endpoint no longer has a fixed zero price.")
    return detail.get("input") or {}


def run_tool(key, tool, arguments):
    if not isinstance(arguments, dict) or any(field not in {"body", "queryParams", "pathParams"}
                                              or not isinstance(value, dict)
                                              for field, value in arguments.items()):
        raise IntegrationError("Radar could not prepare valid input for this Monid tool.")
    target = {field: tool[field] for field in ("provider", "endpoint")}
    output_params = {"output": "slice", "outputMaxBytes": 16_000}
    result = _request(MONID, "/v1/run", key=key, params=output_params,
                      body={**target, "input": arguments, "maxCost": 0, "tag": "founder-radar"})
    deadline = time.monotonic() + 12
    while result.get("status") in RUN_STATES and time.monotonic() < deadline:
        run_id = result.get("runId")
        if not isinstance(run_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", run_id):
            raise IntegrationError("Monid did not return a valid run ID.")
        time.sleep(1)
        result = _request(MONID, f"/v1/runs/{run_id}", key=key, params=output_params)
    if result.get("status") in RUN_STATES:
        raise IntegrationError("Monid is still processing this lookup. Check Runs in Monid for the result.")
    if result.get("status") != "COMPLETED" or result.get("output") is None:
        raise IntegrationError("Monid did not complete the lookup with usable results.")
    return result["output"]
