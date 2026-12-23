"""Signing in through the Faber Identity Manager (the folder identity_login). How that works is tested in
FLASKIdentityManager; here: which pages of this tool need it, and that nothing changes while it is off."""
import re
import time
from pathlib import Path

import pytest

from unittest import mock

import config

# Importing the app runs its startup work, see test_logging_api.py
with mock.patch.object(config, 'DEBUG_MODE', True), \
        mock.patch('services.klant_cache_service.ensure_loaded'), \
        mock.patch('services.category_index_service.build_index', return_value={}):
    from app import app, limiter

from identity_login import SESSION_KEY

ROOT = Path(__file__).resolve().parents[1]
MASTER = ROOT.parent / 'FLASKIdentityManager' / 'client' / 'identity_login'
OUTSIDE = {'REMOTE_ADDR': '10.9.8.7'}
OPEN = {'health_check', 'logs.security_audit_reports', 'logs.security_audit_report'}
FOR_ADMINISTRATORS = {'pages.settings_page', 'pages.log_viewer', 'pages.security_audit', 'logs.log_tail', 'logs.security_audit_run',
                      'settings.test_db_connection', 'settings.rebuild_index', 'settings.index_stats',
                      'settings.add_package_alias', 'settings.delete_package_alias', 'settings.update_package_tags',
                      'settings.reset_package_tags_route'}


class NoNetwork:
    """The Identity Manager does not answer, and may not be asked either while someone was just checked."""

    def __getattr__(self, name):
        raise AssertionError(f'{name}: no network in tests')


@pytest.fixture
def the_app():
    app.config['TESTING'] = True
    limiter.enabled = False
    yield app
    limiter.enabled = True


@pytest.fixture
def login(the_app, monkeypatch, tmp_path):
    """The sign-in, turned on."""
    one = the_app.extensions['identity_login']
    monkeypatch.setattr(one, 'file', tmp_path / 'identity.json')
    monkeypatch.setattr(one, '_config', {'enabled': True, 'url': 'https://idm'})
    monkeypatch.setattr(one, '_client', NoNetwork())
    return one


def visitor(app, name=None, is_admin=False):
    client = app.test_client()
    if name:
        with client.session_transaction() as s:
            s[SESSION_KEY] = {'sid': 's', 'sub': name, 'name': name, 'email': f'{name}@example.com', 'is_admin': is_admin,
                              'checked': time.time()}
    return client


def requests_of(app):
    """(endpoint, method, address) of every page and call of the tool itself."""
    for rule in app.url_map.iter_rules():
        if rule.endpoint != 'static' and not rule.endpoint.startswith('identity.'):
            address = re.sub(r'<(int:)?[^>]+>', lambda m: '1' if m[1] else 'x', rule.rule)
            yield rule.endpoint, 'GET' if 'GET' in rule.methods else sorted(rule.methods - {'OPTIONS', 'HEAD'})[0], address


def test_everything_needs_a_login_except(the_app, login):
    client = visitor(the_app)
    stopped = set()
    for endpoint, method, address in requests_of(the_app):
        if endpoint in OPEN:
            continue
        r = client.open(address, method=method, environ_overrides=OUTSIDE)
        assert r.status_code in (302, 401), (endpoint, r.status_code)
        assert r.status_code == 401 or r.location.startswith('/login?next=')
        stopped.add(endpoint)
    assert stopped | OPEN == {e for e, _, _ in requests_of(the_app)}


def test_the_pages_for_administrators(the_app, login):
    client = visitor(the_app, 'Eva')
    refused = {endpoint for endpoint, method, address in requests_of(the_app) if endpoint in FOR_ADMINISTRATORS
               and client.open(address, method=method, environ_overrides=OUTSIDE).status_code == 403}
    assert refused == FOR_ADMINISTRATORS
    assert {e for e, _, _ in requests_of(the_app) if login.is_admin_endpoint(e) and e not in OPEN} == FOR_ADMINISTRATORS


def test_the_menu(the_app, login, monkeypatch):
    page = visitor(the_app, 'Eva').get('/', environ_overrides=OUTSIDE).data.decode()
    assert 'Eva' in page and 'Sign out' in page and 'href="/settings"' not in page and 'identity.js' in page
    page = visitor(the_app, 'Joost', is_admin=True).get('/', environ_overrides=OUTSIDE).data.decode()
    assert 'href="/settings"' in page
    settings = visitor(the_app, 'Joost', is_admin=True).get('/settings', environ_overrides=OUTSIDE).data.decode()
    assert 'Turned on' in settings and 'href="/identity"' in settings
    monkeypatch.setattr(login, '_config', {'enabled': False, 'url': 'https://idm'})
    page = visitor(the_app).get('/', environ_overrides=OUTSIDE).data.decode()
    assert 'Sign out' not in page and 'href="/settings"' in page and 'identity.js' not in page
    assert 'Turned off' in visitor(the_app).get('/settings', environ_overrides=OUTSIDE).data.decode()


def test_off_is_the_start(the_app):
    assert the_app.extensions['identity_login'].client_id == 'bommatcher'
    assert 'bommatcher_session' == the_app.config['SESSION_COOKIE_NAME']



def test_the_process_page_can_read_the_package_lists(the_app, login):
    client = visitor(the_app, 'Eva')
    for name in ('package-aliases', 'package-tags'):
        assert client.get(f'/api/settings/{name}', environ_overrides=OUTSIDE).status_code == 200


def test_the_folder_is_the_same_as_in_the_identity_manager():
    def files(folder):
        return {p.relative_to(folder).as_posix(): p.read_bytes().replace(b'\r\n', b'\n') for p in folder.rglob('*')
                if p.is_file() and '__pycache__' not in p.parts}
    if not MASTER.exists():
        pytest.skip('the Identity Manager project is not next to this one')
    assert files(ROOT / 'identity_login') == files(MASTER)
