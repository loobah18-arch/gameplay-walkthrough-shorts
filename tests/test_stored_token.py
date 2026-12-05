import os, subprocess, tempfile, unittest
from unittest import mock
from core import youtube_uploader as yu

class StoredToken(unittest.TestCase):
    def _enc(self, tok, secret):
        d = tempfile.mkdtemp(); p = os.path.join(d, "token.enc")
        subprocess.run(["openssl","enc","-aes-256-cbc","-pbkdf2","-iter","200000","-salt","-a","-pass","env:CSEC","-out",p],
                       input=tok.encode(), env={**os.environ,"CSEC":secret}, check=True)
        return p
    def test_decrypts_and_prefers(self):
        p = self._enc("1//newtoken_abcdefghijklmnopqrstuvwxyz", "s3cret")
        with mock.patch.dict(os.environ, {"YOUTUBE_CLIENT_SECRET":"s3cret","YOUTUBE_CLIENT_ID":"id","YOUTUBE_REFRESH_TOKEN":"old"}, clear=False), \
             mock.patch.object(yu, "TOKEN_ENC_PATH", p), mock.patch.object(yu._stored_refresh_token, "__defaults__", (p,)):
            self.assertEqual(yu._resolve_oauth_env()["refresh_token"], "1//newtoken_abcdefghijklmnopqrstuvwxyz")
    def test_wrong_secret_falls_back(self):
        p = self._enc("1//newtoken_abcdefghijklmnopqrstuvwxyz", "s3cret")
        with mock.patch.dict(os.environ, {"YOUTUBE_CLIENT_SECRET":"other","YOUTUBE_CLIENT_ID":"id","YOUTUBE_REFRESH_TOKEN":"old"}, clear=False), \
             mock.patch.object(yu._stored_refresh_token, "__defaults__", (p,)):
            self.assertEqual(yu._resolve_oauth_env()["refresh_token"], "old")
    def test_missing_file(self):
        self.assertEqual(yu._stored_refresh_token("/nonexistent/x.enc"), "")
