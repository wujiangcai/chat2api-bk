"""Unit tests for services.protocol_login module.

Verifies:
- RFC 6238 TOTP calculation with official test vectors.
- Account ban detection.
- Sentinel PoW generation and graceful degradation.
- Protocol login state machine (password error, TOTP error, ban detection, and 200 success).
"""
import unittest
from unittest.mock import MagicMock, patch

from services.protocol_login import (
    calculate_totp,
    check_explicit_ban,
    login_with_password_and_totp,
    OpenAISentinelClient,
    SentinelTokenGenerator,
    SentinelVMError,
)


class TestCalculateTotp(unittest.TestCase):
    """Test TOTP generation against RFC 6238 official test vectors."""

    def test_rfc6238_official_test_vectors(self):
        # RFC 6238 Appendix B test vector:
        # Secret is ASCII "12345678901234567890" -> Base32 "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
        secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"

        vectors = [
            (59, "287082"),
            (1111111109, "081804"),
            (1111111111, "050471"),
            (1234567890, "005924"),
            (2000000000, "279037"),
        ]
        for timestamp, expected_code in vectors:
            with self.subTest(timestamp=timestamp):
                code = calculate_totp(secret, interval=30, digits=6, for_time=timestamp)
                self.assertEqual(code, expected_code)

    def test_known_secret_totp(self):
        # "JBSWY3DPEHPK3PXP" (ASCII 'Hello!') at T=0
        code = calculate_totp("JBSWY3DPEHPK3PXP", for_time=0)
        self.assertEqual(code, "282760")

    def test_secret_normalization(self):
        # Spaces and lower case should be stripped and normalized
        code1 = calculate_totp("jbsw y3dp ehpk 3pxp", for_time=1000)
        code2 = calculate_totp("JBSWY3DPEHPK3PXP", for_time=1000)
        self.assertEqual(code1, code2)

    def test_empty_secret_raises(self):
        with self.assertRaises(ValueError):
            calculate_totp("")

    def test_invalid_base32_raises(self):
        with self.assertRaises(ValueError):
            calculate_totp("123456789!@#$%^")


class TestCheckExplicitBan(unittest.TestCase):
    """Test detection of banned/deactivated accounts."""

    def test_structured_ban_codes(self):
        payload1 = {"error": {"code": "account_deactivated", "message": "Account was deactivated."}}
        is_banned, code = check_explicit_ban(payload1)
        self.assertTrue(is_banned)
        self.assertEqual(code, "account_deactivated")

        payload2 = {"error": {"message": "Your account_suspended permanently."}}
        is_banned, code = check_explicit_ban(payload2)
        self.assertTrue(is_banned)
        self.assertEqual(code, "account_suspended")

        payload3 = {"user": {"banned": True}}
        is_banned, code = check_explicit_ban(payload3)
        self.assertTrue(is_banned)
        self.assertEqual(code, "account_banned")

    def test_normal_payload(self):
        payload = {"ok": True, "token": "abc", "status": "active"}
        is_banned, code = check_explicit_ban(payload)
        self.assertFalse(is_banned)
        self.assertEqual(code, "")


class TestSentinelGeneratorAndFallback(unittest.TestCase):
    """Test Sentinel proof-of-work and graceful fallback when VM is unavailable."""

    def test_pow_requirements_and_enforcement(self):
        gen = SentinelTokenGenerator("Mozilla/5.0")
        req_proof = gen.requirements()
        self.assertTrue(req_proof.startswith("gAAAAAC"))

        enf_proof = gen.enforcement("test_seed", "0")
        self.assertTrue(enf_proof.startswith("gAAAAAB"))

    def test_real_node_worker_lifecycle(self):
        import shutil
        from services.protocol_login import _NodeSentinelWorker
        if not shutil.which("node"):
            self.skipTest("Node.js not available in environment")

        worker = _NodeSentinelWorker(timeout=10.0)
        try:
            worker._ensure_started()
            self.assertGreater(worker._port, 0)
        finally:
            worker.close()
            self.assertEqual(worker._port, 0)

    @patch("services.protocol_login.get_sentinel_worker")
    def test_sentinel_client_vm_graceful_fallback(self, mock_get_worker):
        mock_worker = MagicMock()
        mock_worker.execute.side_effect = SentinelVMError("Node.js runtime missing")
        mock_get_worker.return_value = mock_worker

        mock_session = MagicMock()
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "token": "mock_challenge_token",
            "turnstile": {"dx": "mock_dx"},
        }
        mock_session.post.return_value = mock_resp

        client = OpenAISentinelClient(mock_session)
        headers = client.build_headers("mock_device_id", "password_verify")

        self.assertIn("openai-sentinel-token", headers)
        self.assertIsInstance(headers["openai-sentinel-token"], str)


class TestLoginWithPasswordAndTotp(unittest.TestCase):
    """Test login_with_password_and_totp state machine."""

    def test_empty_arguments(self):
        res1 = login_with_password_and_totp("", "pwd", "secret")
        self.assertFalse(res1["ok"])
        self.assertFalse(res1["is_banned"])

        res2 = login_with_password_and_totp("user@example.com", "", "secret")
        self.assertFalse(res2["ok"])
        self.assertFalse(res2["is_banned"])

        res3 = login_with_password_and_totp("user@example.com", "pwd", "")
        self.assertFalse(res3["ok"])
        self.assertFalse(res3["is_banned"])

    @patch("services.protocol_login.cffi_requests.Session")
    def test_password_error(self, mock_session_cls):
        session = MagicMock()
        mock_session_cls.return_value = session
        session.cookies = {"oai-did": "test_did"}

        # Step 1: Authorize GET -> 200
        auth_resp = MagicMock()
        auth_resp.status_code = 200
        auth_resp.text = "<html>Login</html>"
        auth_resp.url = "https://auth.openai.com/oauth/authorize"

        # Step 2: Email POST -> 200
        email_resp = MagicMock()
        email_resp.status_code = 200
        email_resp.json.return_value = {"page_type": "password"}
        email_resp.text = '{"page_type": "password"}'

        # Step 3: Password POST -> 400 Incorrect password
        pwd_resp = MagicMock()
        pwd_resp.status_code = 400
        pwd_resp.json.return_value = {"error": {"message": "Incorrect password"}}
        pwd_resp.text = '{"error": {"message": "Incorrect password"}}'

        session.get.return_value = auth_resp
        session.post.side_effect = [
            # OpenAISentinelClient Sentinel req for email
            MagicMock(status_code=200, json=lambda: {"token": "c1"}),
            email_resp,
            # Sentinel req for password
            MagicMock(status_code=200, json=lambda: {"token": "c2"}),
            pwd_resp,
        ]

        result = login_with_password_and_totp("test@example.com", "wrong_pwd", "JBSWY3DPEHPK3PXP")
        self.assertFalse(result["ok"])
        self.assertFalse(result["is_banned"])
        self.assertIn("Incorrect password", result["message"])

    @patch("services.protocol_login.cffi_requests.Session")
    def test_totp_error(self, mock_session_cls):
        session = MagicMock()
        mock_session_cls.return_value = session
        session.cookies = {"oai-did": "test_did"}

        auth_resp = MagicMock(status_code=200, text="<html>Login</html>", url="https://auth.openai.com/oauth/authorize")
        email_resp = MagicMock(status_code=200, json=lambda: {"page_type": "password"}, text="")

        # Password verify requires MFA
        pwd_resp = MagicMock(
            status_code=200,
            json=lambda: {
                "page": {"type": "mfa_challenge", "factors": [{"type": "totp", "id": "factor_totp_1"}]},
                "continue_url": "/mfa-challenge",
            },
            text="",
            headers={},
        )

        # MFA verify returns 400 Invalid code
        mfa_resp = MagicMock(
            status_code=400,
            json=lambda: {"error": {"code": "invalid_code", "message": "Invalid code provided"}},
            text="",
        )

        session.get.return_value = auth_resp
        session.post.side_effect = [
            MagicMock(status_code=200, json=lambda: {"token": "c1"}),  # sentinel email
            email_resp,
            MagicMock(status_code=200, json=lambda: {"token": "c2"}),  # sentinel pwd
            pwd_resp,
            mfa_resp,
        ]

        result = login_with_password_and_totp("test@example.com", "correct_pwd", "JBSWY3DPEHPK3PXP")
        self.assertFalse(result["ok"])
        self.assertFalse(result["is_banned"])
        self.assertIn("TOTP verification failed", result["message"])

    @patch("services.protocol_login.cffi_requests.Session")
    def test_account_banned_detected(self, mock_session_cls):
        session = MagicMock()
        mock_session_cls.return_value = session
        session.cookies = {"oai-did": "test_did"}

        auth_resp = MagicMock(status_code=200, text="<html>Login</html>", url="https://auth.openai.com/oauth/authorize")

        # Email response returns account_deactivated
        email_resp = MagicMock(
            status_code=403,
            json=lambda: {"error": {"code": "account_deactivated", "message": "Account has been deactivated"}},
            text='{"error": {"code": "account_deactivated"}}',
        )

        session.get.return_value = auth_resp
        session.post.side_effect = [
            MagicMock(status_code=200, json=lambda: {"token": "c1"}),  # sentinel email
            email_resp,
        ]

        result = login_with_password_and_totp("banned@example.com", "pwd123", "JBSWY3DPEHPK3PXP")
        self.assertFalse(result["ok"])
        self.assertTrue(result["is_banned"])
        self.assertIn("Account is banned", result["message"])

    @patch("services.protocol_login.cffi_requests.Session")
    def test_full_successful_login_flow(self, mock_session_cls):
        session = MagicMock()
        mock_session_cls.return_value = session
        session.cookies = {"oai-did": "test_did"}

        # 1. Authorize GET
        auth_resp = MagicMock(status_code=200, text="<html>Login</html>", url="https://auth.openai.com/oauth/authorize")

        # 2. Email POST
        email_resp = MagicMock(status_code=200, json=lambda: {"page_type": "password"}, text="")

        # 3. Password POST (leads to MFA challenge)
        pwd_resp = MagicMock(
            status_code=200,
            json=lambda: {
                "page": {"type": "mfa_challenge", "factors": [{"type": "totp", "id": "factor_totp_99"}]},
                "continue_url": "/mfa-challenge",
            },
            text="",
            headers={},
        )

        # 4. MFA verify POST -> returns continue_url with oauth callback and code
        callback_url = "http://localhost:1455/auth/callback?code=mock_code_abc&state=mock_state_123"
        mfa_resp = MagicMock(
            status_code=200,
            json=lambda: {"continue_url": callback_url},
            text="",
            headers={"location": callback_url},
        )

        # 5. Token exchange POST -> returns access_token & refresh_token
        token_resp = MagicMock(
            status_code=200,
            json=lambda: {
                "access_token": "mock_access_token_xyz",
                "refresh_token": "mock_refresh_token_123",
                "expires_in": 3600,
            },
            text="",
        )

        session.get.return_value = auth_resp
        session.post.side_effect = [
            MagicMock(status_code=200, json=lambda: {"token": "c1"}),  # sentinel email
            email_resp,
            MagicMock(status_code=200, json=lambda: {"token": "c2"}),  # sentinel pwd
            pwd_resp,
            mfa_resp,
            token_resp,
        ]

        result = login_with_password_and_totp("good@example.com", "good_pwd", "JBSWY3DPEHPK3PXP")
        self.assertTrue(result["ok"])
        self.assertIn("tokens", result)
        self.assertEqual(result["tokens"]["access_token"], "mock_access_token_xyz")
        self.assertEqual(result["tokens"]["refresh_token"], "mock_refresh_token_123")

    @patch("services.protocol_login.cffi_requests.Session")
    def test_direct_success_without_mfa(self, mock_session_cls):
        session = MagicMock()
        mock_session_cls.return_value = session
        session.cookies = {"oai-did": "test_did"}

        auth_resp = MagicMock(status_code=200, text="<html>Login</html>", url="https://auth.openai.com/oauth/authorize")
        email_resp = MagicMock(status_code=200, json=lambda: {"page_type": "password"}, text="")

        # Password verify directly returns continue_url to callback
        callback_url = "http://localhost:1455/auth/callback?code=direct_code_456&state=direct_state_789"
        pwd_resp = MagicMock(
            status_code=200,
            json=lambda: {"continue_url": callback_url},
            text="",
            headers={"location": callback_url},
        )

        token_resp = MagicMock(
            status_code=200,
            json=lambda: {
                "access_token": "direct_at",
                "refresh_token": "direct_rt",
            },
            text="",
        )

        session.get.return_value = auth_resp
        session.post.side_effect = [
            MagicMock(status_code=200, json=lambda: {"token": "c1"}),  # sentinel email
            email_resp,
            MagicMock(status_code=200, json=lambda: {"token": "c2"}),  # sentinel pwd
            pwd_resp,
            token_resp,
        ]

        result = login_with_password_and_totp("direct@example.com", "direct_pwd", "JBSWY3DPEHPK3PXP")
        self.assertTrue(result["ok"])
        self.assertEqual(result["tokens"]["access_token"], "direct_at")
        self.assertEqual(result["tokens"]["refresh_token"], "direct_rt")


if __name__ == "__main__":
    unittest.main()
