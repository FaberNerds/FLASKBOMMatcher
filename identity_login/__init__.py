"""Signing in to a Faber tool through the Identity Manager, for Flask tools. Copy this whole folder into the
tool; the master is FLASKIdentityManager/client/identity_login, and a test in every tool compares them.

    login = IdentityLogin(app, client_id='alcsearch', name='ALC Search', home='search.index', keyring_service='ALCSearch',
                          file=DATA_DIR / 'identity.json', public={...}, admin={...})

Off until someone turns it on at /identity; the tool then works as it did before. When it is on:

- People sign in at the Identity Manager and come back at /login/callback. Their name and role come from
  there and are asked again at most once a minute, so a change there works here within a minute.
- When the Identity Manager does not answer, people who are signed in can go on for 15 minutes.
- /identity is for administrators and, in a tool without a login of its own, for a browser on the server itself
  (https://localhost:<port>/identity). That is the way to turn it off when the Identity Manager is down.

A tool that already has a login (``own_login=True``) keeps its own /login, /logout and check of every request,
and calls start(), current() and sign_out() from there; its local admin stays the way in.
"""
import copy
import json
import logging
import os
import socket
import threading
import time
from functools import lru_cache
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit

import keyring
from flask import Blueprint, g, jsonify, redirect, render_template, request, session, url_for

from .identity_client import IdentityClient, IdentityError, IdentityUnavailable

logger = logging.getLogger(__name__)

DEFAULT_URL = 'https://fab-app02:51096'
CHECK_EVERY = 60            # seconds
GO_ON_WITHOUT = 15 * 60     # seconds
MAX_PENDING = 3             # tabs that are signing in at the same time; they are in the cookie, so not many
MAX_NEXT = 500              # characters of the page to go back to, for the same reason
SECRET_NAME = 'identity_secret'

SESSION_KEY = 'identity'            # who is signed in
PENDING_KEY = 'identity_pending'
OWNER_KEY = 'identity_of'           # whose work is in this session, also after it ended

TEXTS = {
    'en': {
        'sign_in': 'Sign in', 'sign_out': 'Sign out', 'back': 'Back to {name}', 'not_signed_in': 'Not signed in',
        'signed_out': 'Signed out', 'unavailable': 'Signing in does not work now',
        'unavailable_text': 'The Identity Manager does not answer. Try again in a moment.',
        'failed': 'Signing in did not work. Try again.',
        'no_access': 'You have no access to {name}. Ask an administrator of the Identity Manager.',
        'here': 'You are signed out.', 'everywhere': 'You are signed out of all connected Faber tools.',
        'only_here': 'You are signed out here, but the Identity Manager did not answer, so you are still signed in '
                     'there. Sign out there later, certainly on a shared computer.',
        'admins': 'Only for administrators', 'admins_text': 'This page is only for administrators of {name}.',
        'on_server': 'Open this page on the server itself (https://localhost), or sign in as an administrator.',
        'from_server': 'You turn it on in a browser on the server itself: https://localhost, then this page.',
        'https': 'Signing in only works over https. Open {name} with https:// in the address.',
        'login_needed': 'Sign in first.', 'title': 'Connection with the Identity Manager',
        'on': 'Turned on', 'off': 'Turned off', 'connected': 'Connected', 'no_connection': 'No connection',
        'on_text': 'Everyone signs in through the Identity Manager. Accounts and rights are managed there.',
        'off_open': 'Everyone on the network can use {name} without signing in. When you turn it on, people sign in '
                    'through the Identity Manager first.',
        'off_own': '{name} uses its own login. When you turn it on, everyone except the local admin signs in through '
                   'the Identity Manager.',
        'address': 'Address', 'secret': 'Secret of this tool', 'saved': 'Saved; fill in to replace',
        'where': 'Identity Manager > Tools > {tool} > New secret', 'save': 'Save', 'turn_on': 'Turn on',
        'turn_off': 'Turn off', 'open': 'Open Identity Manager',
        'emergency_open': 'Is the Identity Manager down? Open this page on the server itself to turn the connection off.',
        'emergency_own': 'Is the Identity Manager down? The local admin can always sign in at /login?local=1.',
        'bad_address': 'The address must look like {url}',
        'no_secret': 'Paste the secret of this tool first. Make one in the Identity Manager, under Tools.',
        'not_saved': 'The settings could not be saved. See the log of the tool.',
        'refused': 'The Identity Manager does not accept this: {why}', 'done': 'Saved.'},
    'nl': {
        'sign_in': 'Inloggen', 'sign_out': 'Uitloggen', 'back': 'Terug naar {name}', 'not_signed_in': 'Niet ingelogd',
        'signed_out': 'Uitgelogd', 'unavailable': 'Inloggen werkt nu niet',
        'unavailable_text': 'De Identity Manager geeft geen antwoord. Probeer het zo meteen opnieuw.',
        'failed': 'Inloggen is niet gelukt. Probeer het opnieuw.',
        'no_access': 'Je hebt geen toegang tot {name}. Vraag een beheerder van de Identity Manager om toegang.',
        'here': 'Je bent uitgelogd.', 'everywhere': 'Je bent uitgelogd bij alle gekoppelde Faber-tools.',
        'only_here': 'Je bent hier uitgelogd, maar de Identity Manager gaf geen antwoord. Daar ben je dus nog '
                     'ingelogd. Log daar later ook uit, zeker op een gedeelde computer.',
        'admins': 'Alleen voor beheerders', 'admins_text': 'Deze pagina is alleen voor beheerders van {name}.',
        'on_server': 'Open deze pagina op de server zelf (https://localhost), of log in als beheerder.',
        'from_server': 'Aanzetten doe je in een browser op de server zelf: https://localhost, en dan deze pagina.',
        'https': 'Inloggen werkt alleen via https. Open {name} met https:// in het adres.',
        'login_needed': 'Niet ingelogd', 'title': 'Koppeling met de Identity Manager',
        'on': 'Staat aan', 'off': 'Staat uit', 'connected': 'Verbonden', 'no_connection': 'Geen verbinding',
        'on_text': 'Iedereen logt in via de Identity Manager. Accounts en rechten beheer je daar.',
        'off_open': 'Iedereen op het netwerk kan {name} zonder inloggen gebruiken. Zet je de koppeling aan, dan loggen '
                    'mensen eerst in via de Identity Manager.',
        'off_own': '{name} gebruikt zijn eigen login. Zet je de koppeling aan, dan logt iedereen behalve de lokale admin '
                   'in via de Identity Manager.',
        'address': 'Adres', 'secret': 'Secret van deze tool', 'saved': 'Opgeslagen; vul in om te vervangen',
        'where': 'Identity Manager > Tools > {tool} > New secret', 'save': 'Opslaan', 'turn_on': 'Aanzetten',
        'turn_off': 'Uitzetten', 'open': 'Identity Manager openen',
        'emergency_open': 'Ligt de Identity Manager eruit? Open deze pagina op de server zelf om de koppeling uit te zetten.',
        'emergency_own': 'Ligt de Identity Manager eruit? De lokale admin kan altijd inloggen via /login?local=1.',
        'bad_address': 'Het adres moet eruitzien als {url}',
        'no_secret': 'Plak eerst het secret van deze tool. Dat maak je in de Identity Manager, onder Tools.',
        'not_saved': 'De instellingen konden niet worden opgeslagen. Zie het logbestand van de tool.',
        'refused': 'De Identity Manager accepteert dit niet: {why}', 'done': 'Opgeslagen.'},
}


@lru_cache(maxsize=1)
def _own_addresses() -> frozenset:
    """The addresses of this server: a request from one of them comes from a program on the server itself."""
    found = {'127.0.0.1', '::1'}
    try:
        found.update(info[4][0] for info in socket.getaddrinfo(socket.gethostname(), None))
    except OSError:
        logger.warning('The addresses of this server are not known; only localhost counts as this server')
    return frozenset(found)


def _remote() -> str:
    address = request.remote_addr or ''
    return address[7:] if address.startswith('::ffff:') else address


def from_localhost() -> bool:
    return _remote() in ('127.0.0.1', '::1')


def from_this_server() -> bool:
    return _remote() in _own_addresses()


def safe_next(target) -> Optional[str]:
    """Only a page of this tool: '//evil', '/\\evil' and whole addresses are refused."""
    target = (target or '').strip()
    if not target.startswith('/') or target[1:2] in ('/', '\\') or len(target) > MAX_NEXT or not target.isprintable():
        return None
    return target


def wants_page() -> bool:
    """Is this someone opening a page? Else it is a script, which cannot follow a redirect to a sign-in page."""
    mode = request.headers.get('Sec-Fetch-Mode')        # browsers send this over https
    if request.method not in ('GET', 'HEAD') or request.path.startswith('/api/'):
        return False
    return mode == 'navigate' if mode else request.headers.get('X-Requested-With') != 'fetch'


class IdentityLogin:
    def __init__(self, app, *, client_id: str, name: str, home: str, file, keyring_service: str, lang: str = 'en',
                 tool_name: str = '', own_login: bool = False, can_manage=None, public=(), admin=(), same_server=()):
        """``home``: endpoint of the first page. ``tool_name``: what the Identity Manager calls this tool.
        For a tool without a login: ``public`` endpoints need no sign-in, ``admin`` ones (or a function of the
        endpoint) an administrator, and ``same_server`` ones also work for programs on this server.
        For a tool with its own login: ``can_manage()`` says whether this user may open /identity."""
        self.client_id, self.name, self.home, self.lang = client_id, name, home, lang
        self.tool_name, self.own_login, self.can_manage = tool_name or name, own_login, can_manage
        self.file = Path(app.config.get('IDENTITY_FILE') or file)
        self.keyring_service = keyring_service
        self.public, self.same_server = frozenset(public), frozenset(same_server)
        self.is_admin_endpoint = admin if callable(admin) else frozenset(admin).__contains__
        self._lock = threading.Lock()
        self._config: Optional[dict] = None
        self._client: Optional[IdentityClient] = None

        app.extensions['identity_login'] = self
        app.register_blueprint(self._blueprint())
        app.context_processor(lambda: {'identity': self})
        if not own_login:
            app.before_request(self._gate)
        self._secure_cookie(app)

    def _secure_cookie(self, app):
        """With the sign-in on, the cookie goes over https only, whatever the tool itself is set to. Not through
        SESSION_COOKIE_SECURE: some tools also send HSTS then, which counts for every port of the server."""
        app.session_interface = copy.copy(app.session_interface)       # Flask shares one between all apps
        original = app.session_interface.get_cookie_secure
        app.session_interface.get_cookie_secure = lambda a: original(a) or (self.enabled() and not a.testing)

    def text(self, key, **values) -> str:
        return TEXTS[self.lang][key].format(name=self.name, tool=self.tool_name, url=DEFAULT_URL, **values)

    # --- the switch, the address and the secret -------------------------------------------------------

    def _read(self) -> dict:
        try:
            data = json.loads(self.file.read_text(encoding='utf-8'))
        except FileNotFoundError:
            return {'enabled': False, 'url': DEFAULT_URL}
        if not isinstance(data, dict) or not isinstance(data.get('enabled'), bool):
            raise ValueError('it does not hold the switch')
        return {'enabled': data['enabled'], 'url': str(data.get('url') or DEFAULT_URL)}

    def _load(self) -> dict:
        with self._lock:
            if self._config is None:
                try:
                    self._config = self._read()
                except (OSError, ValueError) as e:
                    # Counts as on, so a damaged file never opens the tool. Not kept: right again as soon as the file is
                    logger.error('%s could not be read; save the connection at /identity again: %s', self.file, e)
                    return {'enabled': True, 'url': DEFAULT_URL}
            return dict(self._config)

    def enabled(self) -> bool:
        return self._load()['enabled']

    def url(self) -> str:
        return self._load()['url']

    def _secret(self) -> Optional[str]:
        try:
            return keyring.get_password(self.keyring_service, SECRET_NAME)
        except Exception as e:
            logger.error('The credential store could not be read: %s', e)
            return None

    def client(self) -> IdentityClient:
        address = self.url()
        with self._lock:
            if self._client is not None:
                return self._client
            secret = self._secret()
            made = IdentityClient(address, self.client_id, secret or '')
            if secret:                      # else the credential store may answer the next time
                self._client = made
            return made

    def save(self, turn_on: bool, address: str, secret: str = ''):
        """Turning it on only works when the Identity Manager accepts the address and the secret.
        Raises IdentityError with a text for the administrator."""
        address, secret = (address or '').strip().rstrip('/'), (secret or '').strip()
        try:
            parts = urlsplit(address)
            right = parts.scheme == 'https' and parts.hostname and not (parts.path or parts.query or parts.fragment)
        except ValueError:
            right = False
        if not right:
            raise IdentityError(self.text('bad_address'))
        if turn_on:
            use = secret or self._secret()
            if not use:
                raise IdentityError(self.text('no_secret'))
            try:
                IdentityClient(address, self.client_id, use).ping()
            except IdentityUnavailable as e:
                raise IdentityError(self.text('refused', why=e))
        try:
            if secret:
                keyring.set_password(self.keyring_service, SECRET_NAME, secret)
            self.file.parent.mkdir(parents=True, exist_ok=True)
            temp = self.file.with_name(self.file.name + '.tmp')
            temp.write_text(json.dumps({'enabled': bool(turn_on), 'url': address}, indent=2), encoding='utf-8')
            os.replace(temp, self.file)
        except Exception:
            logger.exception('The connection with the Identity Manager could not be saved')
            raise IdentityError(self.text('not_saved'))
        with self._lock:
            self._config = self._client = None

    # --- signing in and out -----------------------------------------------------------------------------

    def start(self, next_url: Optional[str]) -> Optional[str]:
        """The address to send the browser to; None when the Identity Manager does not answer."""
        try:
            self.client().ping()
        except IdentityUnavailable as e:
            logger.error('Login: %s', e)
            return None
        address, pending = self.client().begin(f'https://{request.host}{url_for("identity.callback")}')
        # A list, oldest first: Flask sorts the keys of a dict in the cookie
        waiting = [*(session.get(PENDING_KEY) or []), {**pending, 'next': safe_next(next_url)}]
        session[PENDING_KEY] = waiting[-MAX_PENDING:]
        return address

    def _keep(self, who: dict):
        session[SESSION_KEY] = {**{k: who[k] for k in ('sid', 'sub', 'name', 'email', 'is_admin')}, 'checked': int(time.time())}

    def current(self) -> Optional[dict]:
        """Who is signed in through the Identity Manager: name, email, is_admin, sub. None when nobody is."""
        cached = g.get('_identity_current')
        if cached is not None and cached[0] is request._get_current_object():
            return cached[1]
        who = self._current()
        g._identity_current = (request._get_current_object(), who)
        return who

    def _current(self) -> Optional[dict]:
        data = session.get(SESSION_KEY)
        if not isinstance(data, dict):
            return None
        if not self.enabled():
            session.pop(SESSION_KEY, None)
            return None
        age = time.time() - float(data.get('checked') or 0)
        if 0 <= age < CHECK_EVERY:
            return data
        try:
            who = self.client().check(data['sid'])
        except IdentityUnavailable:
            return data if 0 <= age < GO_ON_WITHOUT else None      # the session stays: it may answer again
        if who is None:                                             # signed out, disabled or no access any more
            session.pop(SESSION_KEY, None)
            return None
        self._keep(who)
        return session[SESSION_KEY]

    def shows_admin(self) -> bool:
        """For the menu of a tool without a login of its own: are the pages for administrators open to this user?"""
        return not self.enabled() or bool((self.current() or {}).get('is_admin'))

    def sign_out(self) -> str:
        """Ends the session, also at the Identity Manager. Returns the text for the user."""
        data = session.get(SESSION_KEY)
        session.clear()
        g.pop('_identity_current', None)
        if not isinstance(data, dict) or not self.enabled():
            return self.text('here')
        try:
            self.client().sign_out(data['sid'])
            return self.text('everywhere')
        except IdentityError as e:
            logger.warning('Logout: %s', e)
            return self.text('only_here')

    # --- pages ------------------------------------------------------------------------------------------

    def message(self, title, text, status=200, button=True):
        return render_template('identity_login/message.html', title=title, message=text, button=button), status

    def _gate(self):
        """Every request, in a tool without a login of its own."""
        endpoint = request.endpoint
        if endpoint is None or endpoint == 'static' or endpoint in self.public or endpoint.startswith('identity.'):
            return None
        if not self.enabled() or (endpoint in self.same_server and from_this_server()):
            return None
        who = self.current()
        if who is None:
            if wants_page():
                return redirect(url_for('identity.login', next=request.full_path.rstrip('?')))
            return jsonify(success=False, error=self.text('login_needed'), error_kind='auth_required'), 401
        if self.is_admin_endpoint(endpoint) and not who['is_admin']:
            if wants_page():
                return self.message(self.text('admins'), self.text('admins_text'), 403, button=False)
            return jsonify(success=False, error=self.text('admins_text')), 403
        return None

    def _may_manage(self) -> bool:
        if self.own_login:
            return bool(self.can_manage())
        who = self.current()
        return from_localhost() or bool(who and who['is_admin'])

    def _blueprint(self) -> Blueprint:
        bp = Blueprint('identity', __name__, template_folder='templates', static_folder='static',
                       static_url_path='/identity/static')

        def same_origin():
            """A form of another site cannot fake this header."""
            return urlsplit(request.headers.get('Origin') or '').netloc == request.host

        @bp.get('/login/callback')
        def callback():
            if not self.enabled():
                return redirect(url_for(self.home))
            state = str(request.args.get('state') or '')
            started = list(session.get(PENDING_KEY) or [])
            pending = next((p for p in started if p['state'] == state), None)
            waiting = session[PENDING_KEY] = [p for p in started if p['state'] != state]
            try:
                who = self.client().finish(pending, request.args)
            except IdentityUnavailable as e:
                logger.error('Login: %s', e)
                return self.message(self.text('unavailable'), self.text('unavailable_text'), 503)
            except IdentityError as e:
                logger.warning('Login: refused from %s: %s (%r)', request.remote_addr, e, e.code)
                return self.message(self.text('not_signed_in'),
                                    self.text('no_access' if e.code == 'access_denied' else 'failed'), 403)
            if session.get(OWNER_KEY) != who['sub']:
                session.clear()                 # work of someone else in this browser
            session[PENDING_KEY] = waiting      # other tabs that are signing in
            if not waiting:
                session.pop(PENDING_KEY)
            session[OWNER_KEY] = who['sub']
            self._keep(who)
            session.permanent = True
            logger.info('Login: %s from %s (Identity Manager)', who['email'], request.remote_addr)
            return redirect((pending or {}).get('next') or url_for(self.home))

        if not self.own_login:
            @bp.get('/login')
            def login():
                next_url = safe_next(request.args.get('next'))
                if not self.enabled() or self.current() is not None:
                    return redirect(next_url or url_for(self.home))
                if request.scheme != 'https':
                    return self.message(self.text('unavailable'), self.text('https'), 400, button=False)
                address = self.start(next_url)
                if address is None:
                    return self.message(self.text('unavailable'), self.text('unavailable_text'), 503)
                return redirect(address)

            @bp.post('/logout')
            def logout():
                if not same_origin():
                    return self.message(self.text('sign_out'), self.text('failed'), 400)
                return self.message(self.text('signed_out'), self.sign_out())

        def page(error='', done='', status=200):
            settings, connected, why = self._load(), False, ''
            if settings['enabled']:
                try:
                    self.client().ping(retry_now=True)
                    connected = True
                except IdentityUnavailable as e:
                    why = str(e)
            return render_template('identity_login/connection.html', enabled=settings['enabled'], address=settings['url'],
                                   has_secret=bool(self._secret()), connected=connected, why=why, error=error,
                                   done=done), status

        def refuse():
            if self.own_login and wants_page():
                return redirect(url_for('auth.login', next=url_for('identity.connection')))
            return self.message(self.text('admins'), self.text('admins_text' if self.own_login else 'on_server'), 403,
                                button=not self.own_login and self.enabled())

        @bp.get('/identity')
        def connection():
            return page() if self._may_manage() else refuse()

        @bp.post('/identity')
        def save():
            if not self._may_manage():
                return refuse()
            if not same_origin():
                return page(error=self.text('failed'), status=400)
            form = request.form
            try:
                self.save(form.get('switch') == 'on', form.get('address') or '', form.get('secret') or '')
            except IdentityError as e:
                return page(error=str(e), status=400)
            logger.warning('Identity Manager turned %s from %s', 'on' if self.enabled() else 'off', request.remote_addr)
            return page(done=self.text('done'))

        return bp
