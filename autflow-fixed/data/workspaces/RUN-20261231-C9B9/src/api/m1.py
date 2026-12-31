"""Session endpoints for the local clinic."""
from http.cookies import SimpleCookie, CookieError
from src.m1 import service
from src.m1.models import AppError

SESSION_COOKIE = 'session'


def _header(headers, name):
    """Case-insensitive header lookup."""
    if not headers:
        return ''
    target = name.lower()
    for key, value in headers.items():
        if isinstance(key, str) and key.lower() == target:
            return value or ''
    return ''


def _read_token(headers):
    """Extract the session token from the Cookie header (case-insensitive)."""
    raw = _header(headers, 'Cookie')
    if not raw:
        return None
    cookies = SimpleCookie()
    try:
        cookies.load(raw)
    except CookieError:
        return None
    if SESSION_COOKIE in cookies:
        return cookies[SESSION_COOKIE].value or None
    return None


def _session_cookie(token):
    return '%s=%s; Path=/; HttpOnly; SameSite=Lax' % (SESSION_COOKIE, token)


def _clear_cookie():
    return '%s=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax' % SESSION_COOKIE


def _public_login_body(data):
    """Never leak the raw token in the JSON body; it travels via HttpOnly cookie."""
    if not isinstance(data, dict):
        return data
    return {k: v for k, v in data.items() if k != 'token'}


def _error(exc):
    return exc.status, {'error': exc.code, 'message': exc.message}, {}


def _login(body, data_dir, now):
    """POST /api/auth/login -> token travels only via HttpOnly cookie."""
    payload = body if isinstance(body, dict) else {}
    username = payload.get('username')
    password = payload.get('password')
    if not isinstance(username, str) or not isinstance(password, str):
        raise AppError(400, 'invalid_credentials', '用户名或密码非法')
    data = service.login(username, password, data_dir, now)
    new_token = data.get('token') if isinstance(data, dict) else None
    if not new_token:
        raise AppError(401, 'unauthorized', '登录失败')
    return 200, _public_login_body(data), {'Set-Cookie': _session_cookie(new_token)}


def _logout(token, data_dir):
    """POST /api/auth/logout -> invalidate the session and clear the cookie."""
    data = service.logout(token, data_dir)
    return 200, data, {'Set-Cookie': _clear_cookie()}


def handle_request(method, path, headers=None, body=None, data_dir=None, now=None):
    token = _read_token(headers)
    try:
        if method == 'POST' and path == '/api/auth/login':
            return _login(body, data_dir, now)
        if method == 'POST' and path == '/api/auth/logout':
            return _logout(token, data_dir)
        me = service.get_me(token, data_dir, now)
        if method == 'GET' and path == '/api/me':
            return 200, me, {}
        if method == 'GET' and path in ('/patient', '/doctor', '/admin'):
            if path != '/' + me['role']:
                return 403, {'error': 'forbidden'}, {}
            return 200, service.render_role_page(me['role']), {
                'Content-Type': 'text/html; charset=utf-8'
            }
        return 404, {'error': 'not_found'}, {}
    except AppError as exc:
        return _error(exc)
