"""Tests for the read-only Instagram token checks (API calls are mocked)."""

import contextlib
import io
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import instagram_auth
import publipostage

REFUSED = {
    "error": {
        "message": "Access token does not contain a valid app ID",
        "type": "OAuthException",
        "code": 190,
        "fbtrace_id": "TRACE",
    }
}


def api_response(status, payload):
    """Fake requests.Response with the given status and JSON body."""
    resp = mock.Mock()
    resp.status_code = status
    resp.ok = status < 400
    resp.json.return_value = payload
    resp.text = str(payload)
    return resp


class PromptNewTokenTest(unittest.TestCase):
    """instagram_auth: a token is checked against GET /me before being saved."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.token_path = os.path.join(self.tmp.name, "instagram_test_token.json")
        self.profile = {
            "name": "test",
            "instagram_token_file": self.token_path,
            "instagram_account_id_env": "IG_TEST_ACCOUNT_ID",
        }

    def run_main(self, get_side_effect):
        """Run instagram_auth.main() with a pasted token and mocked API calls."""
        out, errout = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(instagram_auth, "load_profile", return_value=self.profile),
            mock.patch("builtins.input", return_value="pasted-token"),
            mock.patch.object(instagram_auth.requests, "get", side_effect=get_side_effect) as get,
            mock.patch.dict(os.environ, {"IG_TEST_ACCOUNT_ID": "111"}),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(errout),
        ):
            try:
                instagram_auth.main([])
                code = 0
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue(), errout.getvalue(), get

    def test_refused_token_writes_nothing_and_exits_non_zero(self):
        code, _, errout, get = self.run_main([api_response(400, REFUSED)])
        self.assertNotEqual(code, 0)
        self.assertFalse(os.path.exists(self.token_path))
        self.assertIn("Access token does not contain a valid app ID", errout)
        # Only the read-only check was called, no refresh attempt.
        self.assertEqual(get.call_count, 1)
        self.assertEqual(get.call_args.args[0], instagram_auth.INSTAGRAM_ME_URL)

    def test_valid_token_not_refreshable_is_saved_with_estimated_expiry(self):
        me = api_response(200, {"user_id": "111", "username": "compte_test", "account_type": "MEDIA_CREATOR"})
        refresh = api_response(400, {"error": {"message": "token too recent"}})
        code, out, _, _ = self.run_main([me, refresh, me])
        self.assertEqual(code, 0)
        self.assertTrue(os.path.exists(self.token_path))
        self.assertIn("@compte_test (user_id 111)", out)
        self.assertIn("expire estimé", out)

    def test_user_id_mismatch_is_reported(self):
        me = api_response(200, {"user_id": "999", "username": "autre_compte"})
        refresh = api_response(200, {"access_token": "long-lived", "expires_in": 5184000})
        code, out, _, _ = self.run_main([me, refresh, me])
        self.assertEqual(code, 0)
        self.assertIn("diffère de l'ID du profil (111)", out)

    def write_stored_token(self):
        """Save a token whose local expiry date is still far away."""
        with open(self.token_path, "w") as f:
            f.write('{"access_token": "stored-token", "expires_at": "2099-01-01T00:00:00"}')
        with open(self.token_path) as f:
            return f.read()

    def test_revoked_stored_token_asks_for_a_new_one(self):
        self.write_stored_token()
        me = api_response(200, {"user_id": "111", "username": "compte_test"})
        refresh = api_response(200, {"access_token": "long-lived", "expires_in": 5184000})
        code, out, _, get = self.run_main([api_response(400, REFUSED), me, refresh, me])
        self.assertEqual(code, 0)
        self.assertIn("Token enregistré refusé", out)
        self.assertIn("Compte : @compte_test (user_id 111)", out)
        with open(self.token_path) as f:
            self.assertIn("long-lived", f.read())
        self.assertEqual(get.call_args_list[0].kwargs["params"]["access_token"], "stored-token")

    def test_revoked_stored_token_and_refused_new_token_exits_non_zero(self):
        before = self.write_stored_token()
        code, out, errout, _ = self.run_main([api_response(400, REFUSED), api_response(400, REFUSED)])
        self.assertNotEqual(code, 0)
        self.assertIn("Token enregistré refusé", out)
        self.assertIn("Aucun nouveau token enregistré", errout)
        with open(self.token_path) as f:
            self.assertEqual(f.read(), before)


class DryRunInstagramCheckTest(unittest.TestCase):
    """publipostage --dry-run: the Instagram token is checked with a read-only call."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.video = os.path.join(self.tmp.name, "clip.mp4")
        self.texte = os.path.join(self.tmp.name, "clip.txt")
        for path, content in ((self.video, b"fake"), (self.texte, b"Titre\nlegende")):
            with open(path, "wb") as f:
                f.write(content)
        self.profile = {
            "name": "test",
            "media_dir": self.tmp.name,
            "published_dir": os.path.join(self.tmp.name, "Published"),
            "thumbnail_at": "2",
            "instagram_account_id_env": "IG_TEST_ACCOUNT_ID",
            "instagram_token_file": os.path.join(self.tmp.name, "unused.json"),
            "tiktok_token_env": "TT_TEST_TOKEN",
            "youtube_token_file": os.path.join(self.tmp.name, "absent.json"),
        }

    def run_dry_run(self, me_response, dry_run=True):
        """Run publipostage.main() on Instagram with a mocked GET /me (dry run by default)."""
        argv = ["publipostage.py", "--platform", "ig", "--video", self.video, "--texte", self.texte]
        if dry_run:
            argv.append("--dry-run")
        out, errout = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(sys, "argv", argv),
            mock.patch.object(publipostage, "load_profile", return_value=self.profile),
            mock.patch.object(publipostage, "get_instagram_token", return_value="stored-token"),
            mock.patch.object(publipostage, "probe_video", return_value=None),
            mock.patch.object(instagram_auth.requests, "get", return_value=me_response) as get,
            mock.patch.object(publipostage.requests, "request") as request,
            mock.patch.object(publipostage.requests, "post") as post,
            mock.patch.object(publipostage, "upload_temp") as upload,
            mock.patch.object(publipostage, "publish_instagram") as publish,
            mock.patch.dict(os.environ, {"IG_TEST_ACCOUNT_ID": "111"}),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(errout),
        ):
            try:
                publipostage.main()
                code = 0
            except SystemExit as exc:
                code = exc.code
        # Dry run: one read-only call, no container creation or upload.
        self.assertEqual(get.call_count, 1)
        request.assert_not_called()
        post.assert_not_called()
        if dry_run:
            upload.assert_not_called()
            publish.assert_not_called()
        self.upload, self.publish = upload, publish
        return code, out.getvalue(), errout.getvalue()

    def test_refused_token_fails(self):
        code, out, errout = self.run_dry_run(api_response(400, REFUSED))
        self.assertNotEqual(code, 0)
        self.assertNotIn("Plateformes", out)
        self.assertIn("Access token does not contain a valid app ID", errout)

    def test_other_account_fails(self):
        code, out, errout = self.run_dry_run(api_response(200, {"user_id": "999", "username": "autre_compte"}))
        self.assertNotEqual(code, 0)
        self.assertNotIn("Plateformes", out)
        self.assertIn("@autre_compte (user_id 999)", errout)
        self.assertIn("IG_TEST_ACCOUNT_ID=111", errout)

    def test_revoked_token_stops_real_run_before_upload(self):
        code, _, errout = self.run_dry_run(api_response(400, REFUSED), dry_run=False)
        self.assertNotEqual(code, 0)
        self.assertIn("Access token does not contain a valid app ID", errout)
        self.assertIn("python instagram_auth.py --profile test", errout)
        self.upload.assert_not_called()
        self.publish.assert_not_called()

    def test_valid_token_shows_account(self):
        code, out, _ = self.run_dry_run(api_response(200, {"user_id": "111", "username": "compte_test"}))
        self.assertEqual(code, 0)
        self.assertIn("Instagram  : @compte_test (user_id 111, token vérifié)", out)
        self.assertIn("Plateformes: Instagram", out)


if __name__ == "__main__":
    unittest.main()
