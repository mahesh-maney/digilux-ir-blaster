"""Catalog reads:
    GET /api/v1/ir/manufacturers
    GET /api/v1/ir/device-types?manufacturer=
    GET /api/v1/ir/models?manufacturer=&device_type=
    GET /api/v1/ir/buttons?device_type=
"""
import base64
import json

from ir_shared import errors, middleware, repository
from ir_shared.button_dictionary import for_category
from ir_shared.validators import validate_query_int

PAGE_DEFAULT = 50
PAGE_MAX = 200


def _decode_token(token):
    if not token:
        return None
    try:
        return json.loads(base64.urlsafe_b64decode(token.encode()).decode())
    except Exception:
        raise errors.AppError("INVALID_REQUEST", "next_token is malformed",
                              details={"field": "next_token"})


def _encode_token(key):
    return base64.urlsafe_b64encode(json.dumps(key, default=str).encode()).decode() if key else None


def _manufacturers(request):
    limit = validate_query_int(request.query, "limit", PAGE_DEFAULT, PAGE_MAX)
    names, key = repository.list_manufacturers(limit, _decode_token(request.query.get("next_token")))
    return ({"manufacturers": sorted(names), "next_token": _encode_token(key)},
            "IR_MANUFACTURERS_RETRIEVED", "Manufacturers retrieved", 200)


def _device_types(request):
    limit = validate_query_int(request.query, "limit", PAGE_DEFAULT, PAGE_MAX)
    manufacturer = (request.query.get("manufacturer") or "").strip()
    if not manufacturer:
        raise errors.AppError("INVALID_REQUEST", "manufacturer is required",
                              details={"field": "manufacturer"})
    types, key = repository.list_device_types(
        manufacturer, limit, _decode_token(request.query.get("next_token")))
    return ({"manufacturer": manufacturer, "device_types": sorted(types),
             "next_token": _encode_token(key)},
            "IR_DEVICE_TYPES_RETRIEVED", "Device types retrieved", 200)


def _models(request):
    limit = validate_query_int(request.query, "limit", PAGE_DEFAULT, PAGE_MAX)
    manufacturer = (request.query.get("manufacturer") or "").strip()
    device_type = (request.query.get("device_type") or "").strip()
    for field, value in (("manufacturer", manufacturer), ("device_type", device_type)):
        if not value:
            raise errors.AppError("INVALID_REQUEST", f"{field} is required",
                                  details={"field": field})
    models, key = repository.list_models(
        manufacturer, device_type, limit, _decode_token(request.query.get("next_token")))
    return ({"manufacturer": manufacturer, "device_type": device_type,
             "models": sorted(models), "next_token": _encode_token(key)},
            "IR_MODELS_RETRIEVED", "Models retrieved", 200)


def _buttons(request):
    limit = validate_query_int(request.query, "limit", PAGE_DEFAULT, PAGE_MAX)
    device_type = (request.query.get("device_type") or "").strip().upper()
    if not device_type:
        raise errors.AppError("INVALID_REQUEST", "device_type is required",
                              details={"field": "device_type"})
    buttons = for_category(device_type)
    token = _decode_token(request.query.get("next_token")) or {}
    offset = int(token.get("offset", 0))
    page = buttons[offset:offset + limit]
    nxt = offset + limit
    return ({"dictionary_version": 1, "device_type": device_type, "buttons": page,
             "next_token": _encode_token({"offset": nxt}) if nxt < len(buttons) else None},
            "IR_BUTTONS_RETRIEVED", "Buttons retrieved", 200)


def _route(path: str):
    path = (path or "").rstrip("/")
    for suffix, fn in (("manufacturers", _manufacturers), ("device-types", _device_types),
                       ("models", _models), ("buttons", _buttons)):
        if path.endswith(suffix):
            return fn
    raise errors.AppError("IR_RESOURCE_NOT_FOUND")


def _dispatch(request):
    return _route(request.event.get("resource") or request.event.get("path"))(request)


handler = middleware.handle(_dispatch, permission="read", route_class="catalog",
                            limit=20, burst=40)
