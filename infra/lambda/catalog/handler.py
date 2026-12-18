"""Catalog reads:
    GET /api/v1/ir/manufacturers[?device_type=]
    GET /api/v1/ir/device-types?manufacturer=
    GET /api/v1/ir/models?manufacturer=&device_type=
    GET /api/v1/ir/buttons?device_type=

Pagination tokens are signed and bound to both endpoint and query (CAT-02/03),
invalid tokens and limits are rejected rather than ignored (CAT-04/05/10), the
device-type vocabulary is canonical (CAT-06), and the button dictionary is read
from its authoritative table with a real version (CAT-07/08/09).
"""
from ir_shared import config, device_types, dictionary, errors, middleware, pagination, repository
from ir_shared.validators import validate_id, validate_query_int

PAGE_DEFAULT = 50
PAGE_MAX = 200


def _limit(request) -> int:
    return validate_query_int(request.query, "limit", PAGE_DEFAULT, PAGE_MAX)


def _route(request) -> str:
    path = (request.event.get("resource") or request.event.get("path") or "").rstrip("/")
    return path.rsplit("/", 1)[-1]


def _state(request, limit):
    route = _route(request)
    last_key = pagination.decode(request.query.get("next_token"), route, request.query)
    return route, limit, last_key


def _device_type_from_query(request):
    """The device-type name for the endpoint code the client sent."""
    code = validate_id(request.query, "device_type")
    name = device_types.from_endpoint_code(code)
    if name is None:
        raise errors.AppError("DEVICE_TYPE_NOT_FOUND",
                              details={"device_type": code})
    return name


def _manufacturer_from_query(request):
    """The manufacturer name for the id the client sent."""
    manufacturer_id = validate_id(request.query, "manufacturer")
    name = repository.manufacturer_name(manufacturer_id)
    if name is None:
        raise errors.AppError("MANUFACTURER_NOT_FOUND",
                              details={"manufacturer": manufacturer_id})
    return name


def _manufacturers(request):
    route, limit, last_key = _state(request, _limit(request))
    device_type = None
    if (request.query.get("device_type") or "").strip():
        device_type = _device_type_from_query(request)
    names, key = repository.list_manufacturers(limit, last_key, device_type=device_type)
    names = sorted(names)
    ids = repository.manufacturer_ids(names)
    data = {"manufacturers": [{"name": n, "id": ids.get(n)} for n in names],
            "next_token": pagination.encode(route, request.query, key) if key else None}
    if device_type:
        data["device_type"] = device_type
    return (data,
            "IR_MANUFACTURERS_RETRIEVED", "Manufacturers retrieved", 200)


def _device_types(request):
    route = _route(request)
    limit = _limit(request)
    has_manufacturer = bool((request.query.get("manufacturer") or "").strip())

    # No manufacturer: the firmware endpoint types as {id, name}, paged with
    # the same signed offset cursor as /buttons. STB and MEDIA have no endpoint
    # number yet, so they are not listed here.
    if not has_manufacturer:
        all_types = device_types.endpoint_types()
        state = pagination.decode(request.query.get("next_token"), route, request.query)
        offset = int(state.get("offset", 0)) if state else 0
        if offset < 0 or offset > len(all_types):
            raise errors.AppError("INVALID_REQUEST", "next_token is malformed")
        page = all_types[offset:offset + limit]
        nxt = offset + limit
        token = pagination.encode(route, request.query, {"offset": nxt}) if nxt < len(all_types) else None
        return ({"device_types": page, "next_token": token},
                "IR_DEVICE_TYPES_RETRIEVED", "Device types retrieved", 200)

    manufacturer = _manufacturer_from_query(request)
    route, limit, last_key = _state(request, limit)
    types, key = repository.list_device_types(manufacturer, limit, last_key)
    # Keep the {id, name} shape here too; a manufacturer may hold a type the
    # firmware has no endpoint for yet, and that type gets id: null.
    data = [{"id": device_types.endpoint_type(t), "name": t}
            for t in sorted(types)]
    return ({"manufacturer": manufacturer, "device_types": data,
             "next_token": pagination.encode(route, request.query, key) if key else None},
            "IR_DEVICE_TYPES_RETRIEVED", "Device types retrieved", 200)


def _models(request):
    route, limit, last_key = _state(request, _limit(request))
    manufacturer = _manufacturer_from_query(request)
    device_type = _device_type_from_query(request)
    models, key = repository.list_models(manufacturer, device_type, limit, last_key)
    return ({"manufacturer": manufacturer, "device_type": device_type,
             "models": sorted(models),
             "next_token": pagination.encode(route, request.query, key) if key else None},
            "IR_MODELS_RETRIEVED", "Models retrieved", 200)


def _buttons(request):
    limit = _limit(request)
    device_type = _device_type_from_query(request)
    buttons = dictionary.for_device_type(device_type)

    # The dictionary is a bounded list, so the cursor is an offset carried in a
    # signed token — same tamper resistance and query binding as the others.
    route = _route(request)
    state = pagination.decode(request.query.get("next_token"), route, request.query)
    offset = int(state.get("offset", 0)) if state else 0
    if offset < 0 or offset > len(buttons):
        raise errors.AppError("INVALID_REQUEST", "next_token is malformed")

    page = buttons[offset:offset + limit]
    nxt = offset + limit
    token = None
    if nxt < len(buttons):
        token = pagination.encode(route, request.query, {"offset": nxt})

    return ({"dictionary_version": dictionary.dictionary_version(),
             "device_type": repository.canonical_device_type(device_type),
             "buttons": page, "next_token": token},
            "IR_BUTTONS_RETRIEVED", "Buttons retrieved", 200)


_ROUTES = {
    "manufacturers": _manufacturers,
    "device-types": _device_types,
    "models": _models,
    "buttons": _buttons,
}


def _dispatch(request):
    fn = _ROUTES.get(_route(request))
    if fn is None:
        raise errors.AppError("IR_RESOURCE_NOT_FOUND")
    return fn(request)


handler = middleware.handle(_dispatch, permission="read", route_class="catalog",
                            limit=config.RATE_LIMIT_LIMIT, burst=config.RATE_LIMIT_BURST)
