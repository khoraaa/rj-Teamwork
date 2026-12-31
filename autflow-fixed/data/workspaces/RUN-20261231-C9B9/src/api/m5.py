"""Routes for appointment lists and visit completion.

接口层只调用设计 public_api 声明的业务入口：
`src.m5.service.complete_appointment` / `list_appointments` / `list_my_appointments`，
并统一把 `ApiError` 转换为 JSON 错误响应。
"""
from src.m2 import service as m2_service
from src.m5 import service

SCHEDULE_PREFIX = '/api/schedules/'

GET_ROUTES = {
    '/api/appointments': service.list_appointments,
    '/api/appointments/mine': service.list_my_appointments,
}

COMPLETE_PREFIX = '/api/appointments/'
COMPLETE_SUFFIX = '/complete'

ALLOWED_METHODS = {
    '/api/appointments': ('GET',),
    '/api/appointments/mine': ('GET',),
}

def _match_complete(path):
    """Match `/api/appointments/{id}/complete` without a literal route regex."""
    if not path.startswith(COMPLETE_PREFIX) or not path.endswith(COMPLETE_SUFFIX):
        return None
    middle = path[len(COMPLETE_PREFIX):-len(COMPLETE_SUFFIX)]
    if not middle or '/' in middle:
        return None
    return middle


def _match_schedule(path):
    """Match `/api/schedules/{id}` without a literal route regex."""
    if not path.startswith(SCHEDULE_PREFIX):
        return None
    middle = path[len(SCHEDULE_PREFIX):]
    if not middle or '/' in middle:
        return None
    return middle


def _extract_date(query):
    """Validate the optional `date` query parameter (YYYY-MM-DD)."""
    if query is None:
        return None, None
    if not isinstance(query, dict):
        return None, (400, {'error': 'bad_request', 'message': 'query must be an object'})
    raw = query.get('date')
    if raw is None:
        return None, None
    if isinstance(raw, (list, tuple)):
        if len(raw) == 0:
            return None, None
        if len(raw) > 1:
            return None, (400, {'error': 'bad_request', 'message': 'date must be a single value'})
        raw = raw[0]
    if not isinstance(raw, str):
        return None, (400, {'error': 'bad_request', 'message': 'date must be a string'})
    if raw == '':
        return None, None
    return raw, None


def _method_not_allowed():
    return 405, {'error': 'method_not_allowed', 'message': 'method not allowed'}


def _extract_note(body):
    """Validate the `note` field of the complete request body."""
    if body is None:
        return None, (400, {'error': 'bad_request', 'message': 'body must be an object'})
    if not isinstance(body, dict):
        return None, (400, {'error': 'bad_request', 'message': 'body must be an object'})
    raw = body.get('note')
    if raw is None:
        return None, (400, {'error': 'bad_request', 'message': 'note is required'})
    if not isinstance(raw, str):
        return None, (400, {'error': 'bad_request', 'message': 'note must be a string'})
    if not raw.strip():
        return None, (400, {'error': 'bad_request', 'message': 'note must not be empty'})
    return raw.strip(), None


def _error_response(exc):
    """Convert a service `ApiError` into the unified JSON error response."""
    status = getattr(exc, 'status', None) or getattr(exc, 'status_code', None) or 400
    payload = getattr(exc, 'payload', None)
    if not isinstance(payload, dict):
        payload = {
            'error': getattr(exc, 'code', None) or getattr(exc, 'error', None) or 'bad_request',
            'message': getattr(exc, 'message', None) or str(exc) or 'request failed',
        }
    return int(status), payload


def _schedule_error_types():
    """Collect the business exception types declared by the schedule service."""
    types = []
    for name in ('ValidationError', 'ConflictError', 'NotFoundError', 'ApiError'):
        candidate = getattr(m2_service, name, None)
        if isinstance(candidate, type) and issubclass(candidate, BaseException):
            types.append(candidate)
    return tuple(types)


SCHEDULE_ERROR_TYPES = _schedule_error_types()


def _map_schedule_error(exc):
    """Map a declared schedule business exception into the unified JSON error."""
    message = str(exc) or type(exc).__name__
    if isinstance(exc, getattr(m2_service, 'NotFoundError', ())):
        return 404, {'error': 'not_found', 'message': message}
    if isinstance(exc, getattr(m2_service, 'ConflictError', ())):
        return 409, {'error': 'conflict', 'message': message}
    return 400, {'error': 'bad_request', 'message': message}


def handle_request(method, path, query, body, session=None, data_dir=None, now=None):
    if not session or not session.get('userId'):
        return 401, {'error': 'unauthorized'}
    if not isinstance(method, str) or not isinstance(path, str):
        return 400, {'error': 'bad_request', 'message': 'invalid request'}
    verb = method.upper()
    if path in GET_ROUTES:
        if verb not in ALLOWED_METHODS[path]:
            return _method_not_allowed()
        date, error = _extract_date(query)
        if error is not None:
            return error
        try:
            return 200, GET_ROUTES[path](session, date, data_dir, now)
        except service.ApiError as exc:
            return _error_response(exc)
    schedule_id = _match_schedule(path)
    if schedule_id is not None:
        if verb != 'GET':
            return _method_not_allowed()
        try:
            return 200, m2_service.get_schedule(schedule_id, data_dir=data_dir)
        except SCHEDULE_ERROR_TYPES as exc:
            return _map_schedule_error(exc)
    appointment_id = _match_complete(path)
    if appointment_id is not None:
        if verb != 'POST':
            return _method_not_allowed()
        note, error = _extract_note(body)
        if error is not None:
            return error
        try:
            return 200, service.complete_appointment(appointment_id, note, session, data_dir, now)
        except service.ApiError as exc:
            return _error_response(exc)
    return 404, {'error': 'not_found'}
