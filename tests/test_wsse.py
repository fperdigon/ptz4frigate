"""WS-Security UsernameToken digest checks against vectors computed outside the production code."""
import base64
import datetime as dt
import hashlib
import unittest
import xml.etree.ElementTree as ET
from unittest.mock import patch

import proxy as p
from simcam import verify_wsse

# printf '0123456789abcdef2026-11-29T12:00:00Zclient-secret' | openssl dgst -sha1 -binary | base64
NONCE = b'0123456789abcdef'
CREATED = '2026-11-29T12:00:00Z'
DIGEST = '/2EA0dCxPnb567J+y1rrgQmTXmQ='
EPOCH = 1795953600.0  # date -u -d 2026-11-29T12:00:00Z +%s


def envelope(user='client', digest=DIGEST, nonce=NONCE, created=CREATED, kind=p.DIGEST, tokens=1):
    token = ('<wsse:UsernameToken><wsse:Username>%s</wsse:Username><wsse:Password Type="%s">%s</wsse:Password>'
             '<wsse:Nonce>%s</wsse:Nonce><wsu:Created>%s</wsu:Created></wsse:UsernameToken>'
             % (user, kind, digest, base64.b64encode(nonce).decode(), created)) * tokens
    return ET.fromstring('<s:Envelope xmlns:s="%s" xmlns:wsse="%s" xmlns:wsu="%s"><s:Header><wsse:Security>%s</wsse:Security>'
                         '</s:Header><s:Body/></s:Envelope>' % (p.SOAP, p.WSSE, p.WSU, token))


def digest_for(nonce, created, password='client-secret'):
    return base64.b64encode(hashlib.sha1(nonce + created.encode() + password.encode()).digest()).decode()


def iso(epoch):
    return dt.datetime.fromtimestamp(epoch, dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


class WsseTests(unittest.TestCase):
    def setUp(self):
        self.proxy = p.Proxy({'version': 2}, 'http://c', '', 'u', 'p', 'client', 'client-secret')

    def auth(self, root, now=EPOCH):
        with patch('proxy.time.time', return_value=now):
            self.proxy.authenticate(root)

    def test_vector_matches_independent_computation(self):
        self.assertEqual(digest_for(NONCE, CREATED), DIGEST)
        self.auth(envelope())

    def test_production_signer_agrees_with_independent_verifier(self):
        root = p.soap(ET.Element('{urn:x}op'))
        p.sign(root, 'client', 'client-secret')
        self.assertTrue(verify_wsse(root, 'client', 'client-secret'))
        self.assertFalse(verify_wsse(root, 'client', 'other'))

    def test_wrong_password_user_and_tampered_digest(self):
        for kwargs in (dict(digest=digest_for(NONCE, CREATED, 'wrong')), dict(user='intruder'),
                       dict(digest=DIGEST[:-3] + 'AAA'), dict(created='2026-11-29T12:00:01Z')):
            with self.subTest(kwargs=kwargs), self.assertRaises(p.AuthError):
                self.auth(envelope(**kwargs))

    def test_replay_is_rejected(self):
        self.auth(envelope())
        with self.assertRaises(p.AuthError):
            self.auth(envelope(), now=EPOCH + 5)

    def test_expired_and_future_tokens_with_valid_signatures(self):
        for offset, ok in ((-299, True), (-300, True), (-301, False), (299, True), (300, True), (301, False)):
            created = iso(EPOCH + offset)
            nonce = b'n%015d' % (offset + 1000)
            root = envelope(digest=digest_for(nonce, created), nonce=nonce, created=created)
            with self.subTest(offset=offset):
                if ok:
                    self.auth(root)
                else:
                    with self.assertRaises(p.AuthError):
                        self.auth(root)

    def test_replay_window_covers_every_accepted_timestamp(self):
        created = iso(EPOCH - 300)
        nonce = b'edge-nonce-16byt'
        root = envelope(digest=digest_for(nonce, created), nonce=nonce, created=created)
        self.auth(root)
        with self.assertRaises(p.AuthError):   # still inside the window one second later
            self.auth(root, now=EPOCH)

    def test_malformed_tokens(self):
        short = b'short'
        cases = (envelope(nonce=short, digest=digest_for(short, CREATED)),
                 envelope(kind='http://example/PasswordText'),
                 envelope(tokens=2),
                 envelope(created='yesterday', digest=digest_for(NONCE, 'yesterday')))
        for root in cases:
            with self.assertRaises(p.AuthError):
                self.auth(root)
        bad = envelope()
        bad.find('.//' + p.q(p.WSSE, 'Nonce')).text = '***not base64***'
        with self.assertRaises(p.AuthError):
            self.auth(bad)


if __name__ == '__main__':
    unittest.main()
