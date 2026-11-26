"""Google Backup sign-in plumbing (engine.gauth), with no network and no
Keychain: the stored refresh token and the OAuth client are faked."""
import unittest

import support  # noqa: F401  (puts the repo on sys.path)

try:
    from google.auth.exceptions import RefreshError
    from engine import gauth, backup
    HAVE_GAUTH = True
except Exception:                                   # pragma: no cover
    HAVE_GAUTH = False


@unittest.skipUnless(HAVE_GAUTH, 'needs google-auth + keyring')
class GAuth(unittest.TestCase):

    def setUp(self):
        self._saved = []
        self.token = 'stored-refresh-token'
        self.client = ('id.apps.googleusercontent.com', 'secret')
        self.keychain_reads = 0
        self.refreshes = 0

        def get_password(service, account):
            self.keychain_reads += 1
            return self.token

        def refresh(creds, request):
            self.refreshes += 1
            creds.token = 'access'
        self.patch(gauth.keyring, 'get_password', get_password)
        self.patch(gauth.config, 'get_google_client', lambda: self.client)
        self.patch(gauth.Credentials, 'refresh', refresh)

    def tearDown(self):
        for obj, name, value in reversed(self._saved):
            setattr(obj, name, value)

    def patch(self, obj, name, value):
        # From a class, keep the raw attribute (a classmethod stays one).
        raw = (obj.__dict__[name] if isinstance(obj, type) and name in obj.__dict__
               else getattr(obj, name))
        self._saved.append((obj, name, raw))
        setattr(obj, name, value)

    # -- a build without the OAuth client never tries to refresh ----------

    def test_unconfigured_build_never_refreshes(self):
        self.client = ('', '')
        self.assertFalse(gauth.is_configured())
        with self.assertRaises(gauth.NotConfigured):
            gauth.get_credentials()
        self.assertEqual(self.refreshes, 0)
        self.assertEqual(self.keychain_reads, 0)

    def test_unconfigured_build_cannot_back_up(self):
        self.client = ('', '')
        with self.assertRaises(gauth.NotConfigured):
            backup.sync()

    def test_configured_build_refreshes_the_stored_token(self):
        creds = gauth.get_credentials()
        self.assertEqual(self.refreshes, 1)
        self.assertEqual(creds.client_id, self.client[0])
        self.assertEqual(creds.refresh_token, 'stored-refresh-token')

    def test_no_stored_token_is_not_connected(self):
        self.token = None
        self.assertIsNone(gauth.get_credentials())
        with self.assertRaises(backup.NotConnected):
            backup.sync()

    # -- which failures are terminal --------------------------------------

    def test_terminal_errors_are_classified(self):
        expired = RefreshError('invalid_grant: Token has been expired or revoked.',
                               {'error': 'invalid_grant'})
        no_client = RefreshError(
            'invalid_request: Could not determine client ID from request.',
            {'error': 'invalid_request'})
        bad_client = RefreshError('invalid_client', {'error': 'invalid_client'})
        server = RefreshError('internal_failure', {'error': 'internal_failure'})
        for exc in (expired, no_client, bad_client):
            self.assertTrue(gauth.is_auth_expired(exc), exc)
        self.assertFalse(gauth.is_auth_expired(server))
        self.assertFalse(gauth.is_auth_expired(OSError('offline')))
        # Only a dead token is worth deleting; a client problem may be fixed
        # by a correct build, with the same token.
        self.assertTrue(gauth.token_is_dead(expired))
        self.assertFalse(gauth.token_is_dead(no_client))
        self.assertFalse(gauth.token_is_dead(bad_client))

    def test_message_only_errors_are_classified(self):
        # The exact message in the v1.5 log, with no structured payload.
        exc = RefreshError("('invalid_request: Could not determine client ID "
                           "from request.', {...})")
        self.assertEqual(gauth.auth_error_code(exc), 'invalid_request')
        self.assertEqual(gauth.auth_error_code(
            RefreshError('invalid_grant: Bad Request')), 'invalid_grant')

    # -- signing in again always yields a refresh token -------------------

    def test_sign_in_asks_for_a_new_refresh_token(self):
        seen = {}
        stored = []

        class Creds(object):
            refresh_token = 'fresh'
            token = 'access'

        class Flow(object):
            def run_local_server(self, **kwargs):
                seen.update(kwargs)
                return Creds()
        self.patch(gauth.InstalledAppFlow, 'from_client_config',
                   classmethod(lambda cls, cfg, scopes: Flow()))
        self.patch(gauth.keyring, 'set_password',
                   lambda s, a, v: stored.append(v))
        self.patch(gauth, '_fetch_userinfo',
                   lambda creds: {'email': 'a@b.co', 'name': '', 'picture': ''})
        self.assertEqual(gauth.connect(), 'a@b.co')
        self.assertEqual(seen.get('prompt'), 'consent')
        self.assertEqual(stored, ['fresh'])

        Creds.refresh_token = None
        del stored[:]
        with self.assertRaises(RuntimeError):
            gauth.connect()
        self.assertEqual(stored, [])          # nothing half-saved

    def test_sign_in_needs_the_client(self):
        self.client = ('', '')
        with self.assertRaises(gauth.NotConfigured):
            gauth.connect()


if __name__ == '__main__':
    unittest.main()
