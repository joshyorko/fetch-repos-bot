"""Git credentials never enter URLs/argv and are scoped to github.com over HTTPS."""

import base64
import unittest

from fetchbot.secrets import git_auth_env


class GitAuthTest(unittest.TestCase):
    def test_github_https_gets_ephemeral_header(self):
        env = git_auth_env("https://github.com/o/r.git", token="tok123")
        self.assertEqual(env["GIT_CONFIG_KEY_0"], "http.https://github.com/.extraheader")
        self.assertIn(base64.b64encode(b"x-access-token:tok123").decode(), env["GIT_CONFIG_VALUE_0"])
        self.assertNotIn("tok123", env["GIT_CONFIG_VALUE_0"])

    def test_other_hosts_and_schemes_get_nothing(self):
        for url in ("https://evil.example/o/r.git", "http://github.com/o/r.git",
                    "file:///tmp/r", "ssh://git@github.com/o/r.git", "https://github.com.evil/o"):
            self.assertEqual(git_auth_env(url, token="tok123"), {}, url)

    def test_no_token_no_env(self):
        self.assertEqual(git_auth_env("https://github.com/o/r.git", token=""), {})


if __name__ == "__main__":
    unittest.main()
