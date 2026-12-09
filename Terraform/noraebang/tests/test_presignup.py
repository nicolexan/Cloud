import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "lambdas"))
ALLOWED = json.dumps({"Test@Example.com": "test", "other@example.com": "other"})

import presignup  # noqa: E402


def event(email, source="PreSignUp_ExternalProvider"):
    return {
        "triggerSource": source,
        "request": {"userAttributes": {"email": email} if email is not None else {}},
        "response": {"autoConfirmUser": False, "autoVerifyEmail": False},
    }


class PreSignUpTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, {"ALLOWED_USERS": ALLOWED})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_allowlisted_email_is_accepted_case_insensitively(self):
        result = presignup.lambda_handler(event("  TEST@example.COM "), None)
        self.assertTrue(result["response"]["autoConfirmUser"])
        self.assertTrue(result["response"]["autoVerifyEmail"])

    def test_unknown_email_is_rejected(self):
        with self.assertRaises(Exception):
            presignup.lambda_handler(event("stranger@example.com"), None)

    def test_missing_email_is_rejected(self):
        with self.assertRaises(Exception):
            presignup.lambda_handler(event(None), None)

    def test_rejection_message_does_not_leak_email(self):
        with self.assertRaises(Exception) as ctx:
            presignup.lambda_handler(event("stranger@example.com"), None)
        self.assertNotIn("stranger", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
