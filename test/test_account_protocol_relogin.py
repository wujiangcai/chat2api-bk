from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

# Ensure project root is in sys.path
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

os.environ.setdefault("CHATGPT2API_AUTH_KEY", "test-auth")

from services.account_service import AccountService
from services.storage.json_storage import JSONStorageBackend
from services.proxy_service import proxy_settings
from utils.helper import anonymize_token


class TestAccountProtocolCredentials(unittest.TestCase):
    """Test password and totp_secret normalization, persistence, and desensitization."""

    def test_normalize_account_credentials(self) -> None:
        storage = MagicMock()
        storage.load_accounts.return_value = []
        service = AccountService(storage)

        item = {
            "access_token": "token-1",
            "email": "user@example.com",
            "password": "  mypassword123  ",
            "totp_secret": "  JBSWY3DPEHPK3PXP  ",
        }
        normalized = service._normalize_account(item)
        self.assertIsNotNone(normalized)
        self.assertEqual(normalized["password"], "mypassword123")
        self.assertEqual(normalized["totp_secret"], "JBSWY3DPEHPK3PXP")

        # Whitespace/empty credentials normalize to None
        empty_item = {
            "access_token": "token-2",
            "password": "   ",
            "totp_secret": "",
        }
        normalized_empty = service._normalize_account(empty_item)
        self.assertIsNotNone(normalized_empty)
        self.assertIsNone(normalized_empty["password"])
        self.assertIsNone(normalized_empty["totp_secret"])

    def test_public_items_desensitization_strictly_hides_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            service = AccountService(JSONStorageBackend(Path(tmp_dir) / "accounts.json"))
            service.add_accounts([
                {
                    "access_token": "token-with-secrets",
                    "email": "user@test.com",
                    "password": "super-secret-password",
                    "totp_secret": "TOPSECRETSECRET",
                },
                {
                    "access_token": "token-without-secrets",
                    "email": "user2@test.com",
                },
            ])

            items = service.list_accounts()
            self.assertEqual(len(items), 2)
            by_token = {item["access_token"]: item for item in items}

            with_secrets = by_token["token-with-secrets"]
            self.assertTrue(with_secrets["hasPassword"])
            self.assertTrue(with_secrets["hasTotp"])
            self.assertNotIn("password", with_secrets)
            self.assertNotIn("totp_secret", with_secrets)

            without_secrets = by_token["token-without-secrets"]
            self.assertFalse(without_secrets["hasPassword"])
            self.assertFalse(without_secrets["hasTotp"])
            self.assertNotIn("password", without_secrets)
            self.assertNotIn("totp_secret", without_secrets)

    def test_credentials_persistence_in_storage(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            file_path = Path(tmp_dir) / "accounts.json"
            service = AccountService(JSONStorageBackend(file_path))
            service.add_accounts([
                {
                    "access_token": "token-persisted",
                    "email": "save@example.com",
                    "password": "persisted-pass",
                    "totp_secret": "PERSISTEDTOTP",
                }
            ])

            # Reload from storage backend
            reloaded_service = AccountService(JSONStorageBackend(file_path))
            account = reloaded_service.get_account("token-persisted")
            self.assertIsNotNone(account)
            self.assertEqual(account["password"], "persisted-pass")
            self.assertEqual(account["totp_secret"], "PERSISTEDTOTP")
            self.assertEqual(account["email"], "save@example.com")


class TestProtocolRelogin(unittest.TestCase):
    """Test relogin_account_protocol behavior: success, ban detection, and edge cases."""

    def test_relogin_protocol_missing_credentials(self) -> None:
        storage = MagicMock()
        storage.load_accounts.return_value = []
        service = AccountService(storage)

        # Non-existent token
        self.assertIsNone(service.relogin_account_protocol("no-token"))

        # Incomplete credentials
        service.add_accounts([
            {"access_token": "tok1", "email": "a@b.com", "password": "pwd"},  # missing totp
            {"access_token": "tok2", "email": "a@b.com", "totp_secret": "totp"},  # missing pwd
            {"access_token": "tok3", "password": "pwd", "totp_secret": "totp"},  # missing email
        ])
        with patch("services.protocol_login.login_with_password_and_totp") as mock_login:
            self.assertIsNone(service.relogin_account_protocol("tok1"))
            self.assertIsNone(service.relogin_account_protocol("tok2"))
            self.assertIsNone(service.relogin_account_protocol("tok3"))
            mock_login.assert_not_called()

    @patch("services.protocol_login.login_with_password_and_totp")
    def test_relogin_protocol_success_replaces_tokens_and_updates_quota(self, mock_login: MagicMock) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            file_path = Path(tmp_dir) / "accounts.json"
            service = AccountService(JSONStorageBackend(file_path))
            service.add_accounts([
                {
                    "access_token": "old-access-token",
                    "refresh_token": "old-refresh-token",
                    "email": "bot@example.com",
                    "password": "bot-password",
                    "totp_secret": "BOTSECRET123",
                    "status": "限流",
                    "disabled": True,
                    "consecutive_fail": 5,
                    "refresh_token_invalid": True,
                }
            ])

            mock_login.return_value = {
                "ok": True,
                "tokens": {
                    "access_token": "new-access-token",
                    "refresh_token": "new-refresh-token",
                },
            }

            with patch.object(service, "fetch_remote_info") as mock_fetch:
                mock_fetch.return_value = {
                    "quota": 10,
                    "status": "正常",
                    "type": "Plus",
                    "email": "bot@example.com",
                }
                with patch.object(proxy_settings, "get_proxy_url", return_value="http://proxy.test:8080"):
                    result = service.relogin_account_protocol("old-access-token")

            self.assertIsNotNone(result)
            self.assertEqual(result["access_token"], "new-access-token")
            self.assertEqual(result["refresh_token"], "new-refresh-token")
            self.assertEqual(result["status"], "正常")
            self.assertFalse(result["disabled"])
            self.assertEqual(result["consecutive_fail"], 0)
            self.assertFalse(result["refresh_token_invalid"])
            self.assertEqual(result["quota"], 10)

            # Old token must no longer exist
            self.assertIsNone(service.get_account("old-access-token"))
            # New token must exist in service
            new_acc = service.get_account("new-access-token")
            self.assertIsNotNone(new_acc)
            self.assertEqual(new_acc["access_token"], "new-access-token")

            # Verify login was called with correct arguments
            mock_login.assert_called_once_with(
                email="bot@example.com",
                password="bot-password",
                totp_secret="BOTSECRET123",
                proxy="http://proxy.test:8080",
            )

    @patch("services.protocol_login.login_with_password_and_totp")
    def test_relogin_protocol_detects_ban_and_disables_account(self, mock_login: MagicMock) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            file_path = Path(tmp_dir) / "accounts.json"
            service = AccountService(JSONStorageBackend(file_path))
            service.add_accounts([
                {
                    "access_token": "tok-banned",
                    "email": "banned@example.com",
                    "password": "pwd",
                    "totp_secret": "totp",
                    "status": "正常",
                    "disabled": False,
                }
            ])

            mock_login.return_value = {
                "ok": False,
                "message": "Account is banned: account_deactivated",
                "is_banned": True,
            }

            result = service.relogin_account_protocol("tok-banned")
            self.assertIsNone(result)

            acc = service.get_account("tok-banned")
            self.assertIsNotNone(acc)
            self.assertEqual(acc["status"], "封禁")
            self.assertTrue(acc["disabled"])

    @patch("services.protocol_login.login_with_password_and_totp")
    def test_relogin_protocol_exception_handled_gracefully(self, mock_login: MagicMock) -> None:
        storage = MagicMock()
        storage.load_accounts.return_value = []
        service = AccountService(storage)
        service.add_accounts([
            {
                "access_token": "tok-exc",
                "email": "exc@example.com",
                "password": "pwd",
                "totp_secret": "totp",
            }
        ])
        mock_login.side_effect = RuntimeError("Network timeout")

        result = service.relogin_account_protocol("tok-exc")
        self.assertIsNone(result)

    @patch("services.protocol_login.login_with_password_and_totp")
    def test_relogin_protocol_failure_not_banned(self, mock_login: MagicMock) -> None:
        storage = MagicMock()
        storage.load_accounts.return_value = []
        service = AccountService(storage)
        service.add_accounts([
            {
                "access_token": "tok-fail",
                "email": "fail@example.com",
                "password": "pwd",
                "totp_secret": "totp",
                "status": "正常",
                "disabled": False,
            }
        ])
        mock_login.return_value = {
            "ok": False,
            "message": "Wrong password",
            "is_banned": False,
        }

        result = service.relogin_account_protocol("tok-fail")
        self.assertIsNone(result)

        acc = service.get_account("tok-fail")
        self.assertIsNotNone(acc)
        self.assertEqual(acc["status"], "正常")
        self.assertFalse(acc["disabled"])

    @patch("services.protocol_login.login_with_password_and_totp")
    def test_relogin_protocol_missing_token_in_response(self, mock_login: MagicMock) -> None:
        storage = MagicMock()
        storage.load_accounts.return_value = []
        service = AccountService(storage)
        service.add_accounts([
            {
                "access_token": "tok-incomplete",
                "email": "inc@example.com",
                "password": "pwd",
                "totp_secret": "totp",
            }
        ])
        mock_login.return_value = {
            "ok": True,
            "tokens": {"refresh_token": "rt-only"},  # missing access_token
        }

        result = service.relogin_account_protocol("tok-incomplete")
        self.assertIsNone(result)


class TestSelfHealingClosedLoop(unittest.TestCase):
    """Test multi-level self-healing: OAuth 400 invalid_rt fallback, 401 state & batch fallback."""

    @patch("services.protocol_login.login_with_password_and_totp")
    def test_oauth_invalid_rt_seamless_fallback_to_protocol_relogin(self, mock_login: MagicMock) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            file_path = Path(tmp_dir) / "accounts.json"
            service = AccountService(JSONStorageBackend(file_path))
            service.add_accounts([
                {
                    "access_token": "tok-expired-rt",
                    "refresh_token": "dead-rt",
                    "email": "fallback@example.com",
                    "password": "pwd-1",
                    "totp_secret": "totp-1",
                }
            ])

            # Mock OAuth returning 400 invalid_refresh_token
            mock_resp = MagicMock()
            mock_resp.status_code = 400
            mock_resp.text = '{"error": "invalid_refresh_token", "error_description": "token expired"}'
            mock_resp.json.return_value = {"error": "invalid_refresh_token"}

            mock_login.return_value = {
                "ok": True,
                "tokens": {
                    "access_token": "relogin-healed-token",
                    "refresh_token": "fresh-rt",
                },
            }

            with patch("services.account_service.Session") as mock_session_cls:
                mock_session = MagicMock()
                mock_session.post.return_value = mock_resp
                mock_session_cls.return_value = mock_session

                with patch.object(service, "fetch_remote_info", return_value={"quota": 5, "status": "正常"}):
                    healed = service.refresh_account_oauth("tok-expired-rt")

            self.assertIsNotNone(healed)
            self.assertEqual(healed["access_token"], "relogin-healed-token")
            self.assertEqual(healed["refresh_token"], "fresh-rt")
            mock_login.assert_called_once()

    @patch("services.protocol_login.login_with_password_and_totp")
    def test_refresh_account_state_401_triggers_protocol_relogin_when_no_rt(self, mock_login: MagicMock) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            file_path = Path(tmp_dir) / "accounts.json"
            service = AccountService(JSONStorageBackend(file_path))
            service.add_accounts([
                {
                    "access_token": "tok-no-rt-401",
                    "refresh_token": None,
                    "email": "nort@example.com",
                    "password": "pwd-2",
                    "totp_secret": "totp-2",
                }
            ])

            mock_login.return_value = {
                "ok": True,
                "tokens": {
                    "access_token": "tok-state-healed",
                    "refresh_token": "brand-new-rt",
                },
            }

            # fetch_remote_info raises 401 on initial call, then succeeds on relogin
            call_count = 0

            def side_effect(token: str):
                nonlocal call_count
                call_count += 1
                if token == "tok-no-rt-401":
                    raise RuntimeError("/backend-api/me failed: HTTP 401")
                return {"quota": 8, "status": "正常"}

            with patch.object(service, "fetch_remote_info", side_effect=side_effect):
                healed = service.refresh_account_state("tok-no-rt-401")

            self.assertIsNotNone(healed)
            self.assertEqual(healed["access_token"], "tok-state-healed")
            self.assertEqual(healed["status"], "正常")
            self.assertFalse(healed["disabled"])
            mock_login.assert_called_once()

    @patch("services.protocol_login.login_with_password_and_totp")
    def test_refresh_accounts_batch_401_triggers_protocol_relogin(self, mock_login: MagicMock) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            file_path = Path(tmp_dir) / "accounts.json"
            service = AccountService(JSONStorageBackend(file_path))
            service.add_accounts([
                {
                    "access_token": "batch-tok-401",
                    "refresh_token": None,
                    "email": "batch@example.com",
                    "password": "batch-password",
                    "totp_secret": "BATCHTOTP",
                }
            ])

            mock_login.return_value = {
                "ok": True,
                "tokens": {
                    "access_token": "batch-tok-healed",
                    "refresh_token": "batch-rt-healed",
                },
            }

            def side_effect(token: str):
                if token == "batch-tok-401":
                    raise RuntimeError("/backend-api/me failed: HTTP 401")
                return {"quota": 10, "status": "正常"}

            with patch.object(service, "fetch_remote_info", side_effect=side_effect):
                summary = service.refresh_accounts(["batch-tok-401"])

            self.assertEqual(summary["refreshed"], 1)
            self.assertEqual(len(summary["errors"]), 0)
            items = summary["items"]
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]["access_token"], "batch-tok-healed")
            self.assertEqual(items[0]["status"], "正常")

    @patch("services.protocol_login.login_with_password_and_totp")
    def test_refresh_account_state_401_falls_back_when_oauth_returns_none(self, mock_login: MagicMock) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            file_path = Path(tmp_dir) / "accounts.json"
            service = AccountService(JSONStorageBackend(file_path))
            service.add_accounts([
                {
                    "access_token": "tok-oauth-fail-401",
                    "refresh_token": "broken-rt",
                    "email": "dual@example.com",
                    "password": "pwd-dual",
                    "totp_secret": "totp-dual",
                }
            ])

            # OAuth refresh returns None (e.g. 500 error)
            mock_login.return_value = {
                "ok": True,
                "tokens": {
                    "access_token": "tok-dual-healed",
                    "refresh_token": "new-dual-rt",
                },
            }

            def side_effect(token: str):
                if token == "tok-oauth-fail-401":
                    raise RuntimeError("/backend-api/me failed: HTTP 401")
                return {"quota": 6, "status": "正常"}

            with patch.object(service, "fetch_remote_info", side_effect=side_effect):
                with patch.object(service, "refresh_account_oauth", return_value=None):
                    healed = service.refresh_account_state("tok-oauth-fail-401")

            self.assertIsNotNone(healed)
            self.assertEqual(healed["access_token"], "tok-dual-healed")
            self.assertEqual(healed["status"], "正常")
            mock_login.assert_called_once()


if __name__ == "__main__":
    unittest.main()
