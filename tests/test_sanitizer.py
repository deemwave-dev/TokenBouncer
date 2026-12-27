import unittest
from tokenbouncer.meter import sanitize_log_text

class TestSanitizer(unittest.TestCase):
    def test_github_tokens(self):
        fake_gh_token = "gho_" + ("A1b2C3d4" * 4) + "X9y8"
        s = f"git clone https://{fake_gh_token}@github.com/repo"
        cleaned = sanitize_log_text(s)
        self.assertNotIn("gho_A1b2", cleaned)
        self.assertNotIn(fake_gh_token, cleaned)
        self.assertIn("[REDACTED_GH_TOKEN]", cleaned)

    def test_bearer_tokens(self):
        s = "curl -H 'Authorization: Bearer mysecrettoken123456789'"
        cleaned = sanitize_log_text(s)
        self.assertNotIn("mysecrettoken", cleaned)

    def test_key_value_assignment(self):
        s = "python app.py --token=supersecret123 --api_key=mykeyval"
        cleaned = sanitize_log_text(s)
        self.assertNotIn("supersecret123", cleaned)
        self.assertNotIn("mykeyval", cleaned)

    def test_user_paths(self):
        drive = "C:"
        win_bs = drive + r"\Users\alice"
        win_fs = drive + "/Users/alice"
        mac_home = "/" + "Users/alice"
        linux_home = "/" + "home/alice"
        cases = [
            (f"run {win_bs}" + r"\projects\secret\file.py", win_bs),
            (f"run {win_fs}/projects/secret/file.py", win_fs),
            (f"run {mac_home}/projects/secret/file.py", mac_home),
            (f"run {linux_home}/projects/secret/file.py", linux_home),
        ]
        for raw, sensitive_prefix in cases:
            cleaned = sanitize_log_text(raw)
            self.assertNotIn(sensitive_prefix, cleaned)
            self.assertNotIn("alice", cleaned)
            self.assertIn("~", cleaned)

    def test_prefixed_env_vars(self):
        cleaned = sanitize_log_text("API_KEY=abcd1234efgh GITHUB_TOKEN=zyxw9876vuts npm publish")
        self.assertNotIn("abcd1234efgh", cleaned)
        self.assertNotIn("zyxw9876vuts", cleaned)
        self.assertIn("API_KEY=[REDACTED]", cleaned)
        self.assertIn("npm publish", cleaned)

    def test_space_separated_flags(self):
        cleaned = sanitize_log_text("deploy --token s3cr3tvalue99 --region eu")
        self.assertNotIn("s3cr3tvalue99", cleaned)
        self.assertIn("--token [REDACTED]", cleaned)
        self.assertIn("--region eu", cleaned)

    def test_quoted_powershell_assignment(self):
        # Exact shape of the leak found in the old Dashboard.html (token value is a fake)
        cleaned = sanitize_log_text("powershell -Command \"$token = 'abcDEF123456ghiJKL'; $inv =")
        self.assertNotIn("abcDEF123456ghiJKL", cleaned)

    def test_short_values_untouched(self):
        # Values under 8 chars are left alone to avoid shredding ordinary commands
        self.assertEqual(sanitize_log_text("git log --pass 1"), "git log --pass 1")


class TestCleanRoomAuditUsernameScope(unittest.TestCase):
    def test_username_only_flagged_inside_paths(self):
        import getpass
        from tokenbouncer.clean_room_audit import audit_content
        user = getpass.getuser()
        # Standalone username (e.g. author field) must NOT be flagged
        self.assertEqual(audit_content("pyproject.toml", f'authors = [{{name = "{user}"}}]'), [])
        # Username inside a filesystem path MUST be flagged
        self.assertTrue(audit_content("notes.md", f"see /home/{user}/project"))

if __name__ == "__main__":
    unittest.main()
