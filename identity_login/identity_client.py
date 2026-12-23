"""The connection of a Faber tool to the Identity Manager. Copy this file into the tool; it needs only
`requests` and `joserfc`, and knows nothing of Flask. The master copy is in FLASKIdentityManager/client;
how to use it is in docs/Tool_koppelen.md there.

    client = IdentityClient('https://fab-sql01:51096', 'flask', secret)
    url, pending = client.begin(redirect_uri)           # keep `pending` in the session, send the browser to url
    who = client.finish(pending, request.args)          # in the callback
    who = client.check(who['sid'])                      # later, at most once a minute; None = signed out
"""
import base64
import hashlib
import hmac
import logging
import secrets
import ssl
import threading
import time
from typing import Optional, Tuple
from urllib.parse import urlencode

import requests
from joserfc import jwt
from joserfc.errors import JoseError
from joserfc.jwk import KeySet
from requests.adapters import HTTPAdapter

logger = logging.getLogger(__name__)

TIMEOUT = 4             # seconds
CLOCKS_MAY_DIFFER = 300 # seconds between this server and the Identity Manager (user, 2026-12-24); as in a Windows domain.
                        # The code of a sign-in still works once and 60 seconds: the Identity Manager uses its own clock.
RETRY_AFTER = 30        # after no answer: seconds without asking again, so pages stay fast


class IdentityError(Exception):
    """Signing in did not work. ``code`` is the OAuth error, e.g. 'login_required'."""

    def __init__(self, text, code=''):
        super().__init__(text)
        self.code = code


class IdentityUnavailable(IdentityError):
    """The Identity Manager does not answer, or it no longer accepts this tool's secret."""


class _WindowsTrust(HTTPAdapter):
    """The certificate is checked with the Windows store, which knows the CA of Faber."""

    def __init__(self, ca_file=None):
        self.ca_file = ca_file
        super().__init__()

    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, ssl_context=ssl.create_default_context(cafile=self.ca_file), **kwargs)


class IdentityClient:
    def __init__(self, base_url: str, client_id: str, secret: str, ca_file: Optional[str] = None):
        self.base_url, self.client_id, self._secret = base_url.rstrip('/'), client_id, secret
        self._ca_file = ca_file
        self._down_until = 0.0
        self._lock = threading.Lock()

    # --- the connection ---------------------------------------------------------------------------

    def _call(self, method, path, retry_now=False, **kwargs):
        with self._lock:
            if not retry_now and time.monotonic() < self._down_until:
                raise IdentityUnavailable('The Identity Manager does not answer.')
        try:
            with requests.Session() as session:
                session.trust_env = False       # no proxy, no .netrc: it is on our own network
                session.mount('https://', _WindowsTrust(self._ca_file))
                answer = session.request(method, self.base_url + path, timeout=TIMEOUT, allow_redirects=False,
                                         auth=(self.client_id, self._secret), **kwargs)
            if answer.status_code == 401 or answer.status_code == 429 or answer.status_code >= 500:
                raise IdentityUnavailable(f'The Identity Manager answered {answer.status_code}'
                                          + (': wrong client id or secret.' if answer.status_code == 401 else '.'))
            data = answer.json()
        except (requests.RequestException, ValueError, IdentityUnavailable) as e:
            with self._lock:
                self._down_until = time.monotonic() + RETRY_AFTER
            if isinstance(e, IdentityUnavailable):
                raise
            raise IdentityUnavailable('The Identity Manager does not answer.') from e
        with self._lock:
            self._down_until = 0.0
        return answer.status_code, data

    def ping(self, retry_now=False):
        """Raises IdentityUnavailable when the address or the secret is wrong."""
        self._call('GET', '/api/v1/ping', retry_now=retry_now)

    # --- signing in -------------------------------------------------------------------------------

    def begin(self, redirect_uri: str, silent: bool = False) -> Tuple[str, dict]:
        """The address to send the browser to, and what to keep in the session of that browser.
        ``silent``: never show a sign-in page; the callback then gets the error 'login_required'."""
        verifier = secrets.token_urlsafe(48)
        pending = {'state': secrets.token_urlsafe(24), 'nonce': secrets.token_urlsafe(24), 'verifier': verifier,
                   'redirect_uri': redirect_uri}
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b'=').decode()
        query = {'response_type': 'code', 'client_id': self.client_id, 'redirect_uri': redirect_uri, 'scope': 'openid',
                 'state': pending['state'], 'nonce': pending['nonce'], 'code_challenge': challenge,
                 'code_challenge_method': 'S256', **({'prompt': 'none'} if silent else {})}
        return f'{self.base_url}/oauth/authorize?{urlencode(query)}', pending

    def finish(self, pending: Optional[dict], args) -> dict:
        """The callback: who it is, or an IdentityError."""
        state = str(args.get('state') or '')
        if not pending or not hmac.compare_digest(pending['state'].encode(), state.encode()):
            raise IdentityError('This sign-in was not started in this browser, or it took too long.', 'state')
        if args.get('error'):
            raise IdentityError('Signing in was refused.', str(args['error'])[:50])
        status, token = self._call('POST', '/oauth/token', data={
            'grant_type': 'authorization_code', 'code': str(args.get('code') or ''),
            'redirect_uri': pending['redirect_uri'], 'code_verifier': pending['verifier']})
        if status != 200 or not token.get('id_token'):
            raise IdentityError('Signing in was refused.', str(token.get('error') or ''))
        _, keys = self._call('GET', '/oauth/jwks')
        claims = {}
        try:
            claims = jwt.decode(token['id_token'], KeySet.import_key_set(keys), algorithms=['RS256']).claims
            jwt.JWTClaimsRegistry(
                leeway=CLOCKS_MAY_DIFFER, iss={'essential': True, 'value': self.base_url}, aud={'essential': True, 'value': self.client_id},
                nonce={'essential': True, 'value': pending['nonce']}, sub={'essential': True}, sid={'essential': True},
                exp={'essential': True}).validate(claims)
        except (JoseError, ValueError, KeyError) as e:
            made = claims.get('iat')
            apart = f'; the clocks are {time.time() - made:.0f} seconds apart' if isinstance(made, (int, float)) else ''
            logger.error('The answer of the Identity Manager was refused: %s: %s%s', type(e).__name__, e, apart)
            raise IdentityError('The answer of the Identity Manager is not valid.', 'token') from e
        return self._identity(claims, claims['sid'])

    @staticmethod
    def _identity(data, sid) -> dict:
        return {'sid': sid, 'sub': data['sub'], 'name': data['name'], 'email': data['email'],
                'is_admin': data['is_admin'] is True, 'permissions': list(data['permissions']),
                'groups': list(data.get('groups') or [])}

    # --- while someone is signed in -----------------------------------------------------------------

    def check(self, sid: str) -> Optional[dict]:
        """The identity as it is now; None when signed out, disabled or without any permission here."""
        status, data = self._call('GET', f'/api/v1/sessions/{sid}')
        return self._identity(data, sid) if status == 200 and data.get('active') is True else None

    def sign_out(self, sid: str):
        """Ends the session at the Identity Manager, and with it in every tool."""
        self._call('POST', f'/api/v1/sessions/{sid}/end')

    def send_parts(self, parts):
        """[(code, name), ...]: the parts of this tool an administrator can give to a group."""
        status, data = self._call('PUT', f'/api/v1/apps/{self.client_id}/permissions',
                                  json={'parts': [{'code': c, 'name': n} for c, n in parts]})
        if status != 200:
            raise IdentityError(str(data.get('error') or 'The parts were refused.'))
