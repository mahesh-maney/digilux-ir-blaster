"""GET /api/v1/ir/manufacturers, /device-types, /models, /buttons

Catalog discovery. One Lambda backs all four read endpoints, dispatched on
the matched API Gateway resource path. Every query is key-based (no Scans).

Pagination tokens are base64-encoded DynamoDB LastEvaluatedKey documents so
they are opaque to clients and bound to the query that produced them.
"""
import base64
import json
import os

from ir_shared import repository, response
from ir_shared.button_dictionary import for_category

PAGE_DEFAULT = int(os.environ.get("IR_PAGE_DEFAULT", "50"))
PAGE_MAX = int(os.environ.get("IR_PAGE_MAX", "200"))


def _paging(event):
    q = response.query(event)
    try:
        limit = int(q.get("limit", PAGE_DEFAULT))
    except (TypeError, ValueError):
        limit = PAGE_DEFAULT
    limit = max(1, min(limit, PAGE_MAX))
    token = q.get("next_token")
    start = None
    if token:
        try:
            start = json.loads(base64.urlsafe_b64decode(token.encode()).decode())
        except Exception:
            start = None
    return limit, start


def _next_token(key) -> str | None:
    if not key:
        return None
    return base64.urlsafe_b64encode(json.dumps(key, default=str).encode()).decode()


def _manufacturers(event):
    limit, start = _paging(event)
    names, key = repository.list_manufacturers(limit, start)
    return response.ok(
        {"manufacturers": sorted(names), "next_token": _next_token(key)},
        "IR_MANUFACTURERS_RETRIEVED", "Manufacturers retrieved",
        request_id=response.request_id(event),
    )


def _device_types(event):
    limit, start = _paging(event)
    manufacturer = response.query(event).get("manufacturer")
    if not manufacturer:
        return response.error(400, "INVALID_REQUEST", "manufacturer is required",
                              response.request_id(event))
    types, key = repository.list_device_types(manufacturer, limit, start)
    return response.ok(
        {"manufacturer": manufacturer, "device_types": sorted(types),
         "next_token": _next_token(key)},
        "IR_DEVICE_TYPES_RETRIEVED", "Device types retrieved",
        request_id=response.request_id(event),
    )


def _models(event):
    limit, start = _paging(event)
    q = response.query(event)
    manufacturer, device_type = q.get("manufacturer"), q.get("device_type")
    if not manufacturer or not device_type:
        return response.error(
            400, "INVALID_REQUEST",
            "manufacturer and device_type are required", response.request_id(event),
        )
    models, key = repository.list_models(manufacturer, device_type, limit, start)
    return response.ok(
        {"manufacturer": manufacturer, "device_type": device_type,
         "models": sorted(models), "next_token": _next_token(key)},
        "IR_MODELS_RETRIEVED", "Models retrieved",
        request_id=response.request_id(event),
    )


def _buttons(event):
    limit, start = _paging(event)
    device_type = (response.query(event).get("device_type") or "").upper()
    if not device_type:
        return response.error(400, "INVALID_REQUEST", "device_type is required",
                              response.request_id(event))
    buttons = for_category(device_type)
    offset = int(start["offset"]) if start and "offset" in start else 0
    page = buttons[offset:offset + limit]
    nxt = offset + limit
    return response.ok(
        {"dictionary_version": 1, "device_type": device_type, "buttons": page,
         "next_token": _next_token({"offset": nxt}) if nxt < len(buttons) else None},
        "IR_BUTTONS_RETRIEVED", "Buttons retrieved",
        request_id=response.request_id(event),
    )


ROUTES = {
    "manufacturers": _manufacturers,
    "device-types": _device_types,
    "models": _models,
    "buttons": _buttons,
}


def handler(event, context):
    rid = response.request_id(event)
    path = (event.get("resource") or event.get("path") or "").rstrip("/")
    for suffix, fn in ROUTES.items():
        if path.endswith(suffix):
            return fn(event)
    return response.error(404, "IR_RESOURCE_NOT_FOUND", f"No catalog route for {path}", rid)
