from __future__ import annotations

import base64
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

os.environ.setdefault("CHATGPT2API_AUTH_KEY", "test-auth")

from services.account_service import AccountService, _extract_jwt_exp
from services.storage.json_storage import JSONStorageBackend
from utils.helper import anonymize_token


def _build_test_jwt(payload: dict) -> str:
    header_b64 = base64.urlsafe_b64encode(json.dumps({"alg": "RS256", "typ": "JWT"}).encode()).decode().rstrip("=")
    payload_b64 = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    sig_b64 = base64.urlsafe_b64encode(b"signature").decode().rstrip("=")
    return f"{header_b64}.{payload_b64}.{sig_b64}"


class TestJWTExtractExp(unittest.TestCase):
    def test_extract_jwt_exp_valid(self) -> None:
        exp_ts = 1735689600
        token = _build_test_jwt({"sub": "user-123", "exp": exp_ts})
        self.assertEqual(_extract_jwt_exp(token), exp_ts)
        self.assertEqual(AccountService._extract_jwt_exp(token), exp_ts)

    def test_extract_jwt_exp_paddings(self) -> None:
        # Test varying payload lengths to exercise base64 padding calculation
        for length in (10, 11, 12, 13, 14, 15):
            payload = {"k": "x" * length, "exp": 1700000000 + length}
            token = _build_test_jwt(payload)
            self.assertEqual(_extract_jwt_exp(token), 1700000000 + length)

    def test_extract_jwt_exp_missing_or_none(self) -> None:
        token_no_exp = _build_test_jwt({"sub": "user-123"})
        self.assertIsNone(_extract_jwt_exp(token_no_exp))

        token_none_exp = _build_test_jwt({"sub": "user-123", "exp": None})
        self.assertIsNone(_extract_jwt_exp(token_none_exp))

        token_bool_exp = _build_test_jwt({"sub": "user-123", "exp": True})
        self.assertIsNone(_extract_jwt_exp(token_bool_exp))

    def test_extract_jwt_exp_types(self) -> None:
        token_float = _build_test_jwt({"exp": 1735689600.0})
        self.assertEqual(_extract_jwt_exp(token_float), 1735689600)

        token_str = _build_test_jwt({"exp": "1735689600"})
        self.assertEqual(_extract_jwt_exp(token_str), 1735689600)

        token_invalid_str = _build_test_jwt({"exp": "not-a-number"})
        self.assertIsNone(_extract_jwt_exp(token_invalid_str))

    def test_extract_jwt_exp_invalid_tokens(self) -> None:
        self.assertIsNone(_extract_jwt_exp(""))
        self.assertIsNone(_extract_jwt_exp("   "))
        self.assertIsNone(_extract_jwt_exp(None))  # type: ignore[arg-type]
        self.assertIsNone(_extract_jwt_exp("not_a_jwt"))
        self.assertIsNone(_extract_jwt_exp("part1.invalid@@base64.part3"))
        self.assertIsNone(_extract_jwt_exp("part1." + base64.urlsafe_b64encode(b"not json").decode().rstrip("=") + ".part3"))


class TestAccountNormalizationAndPublicItems(unittest.TestCase):
    def test_normalize_account_preserves_refresh_token_and_client_id(self) -> None:
        storage = MagicMock()
        storage.load_accounts.return_value = []
        service = AccountService(storage)

        item = {
            "access_token": "token-1",
            "refresh_token": "rt-12345",
            "client_id": "custom-client-id",
        }
        normalized = service._normalize_account(item)
        self.assertIsNotNone(normalized)
        self.assertEqual(normalized["refresh_token"], "rt-12345")
        self.assertEqual(normalized["client_id"], "custom-client-id")

    def test_normalize_account_defaults(self) -> None:
        storage = MagicMock()
        storage.load_accounts.return_value = []
        service = AccountService(storage)

        # Empty string / whitespace refresh_token should normalize to None
        item = {
            "access_token": "token-1",
            "refresh_token": "   ",
            "client_id": "",
        }
        normalized = service._normalize_account(item)
        self.assertIsNotNone(normalized)
        self.assertIsNone(normalized["refresh_token"])
        self.assertEqual(normalized["client_id"], "app_EMoamEEZ73f0CkXaXp7hrann")

    def test_public_items_masks_refresh_token(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            service = AccountService(JSONStorageBackend(Path(tmp_dir) / "accounts.json"))
            service.add_accounts([
                {"access_token": "token-with-rt", "refresh_token": "secret-rt-123"},
                {"access_token": "token-without-rt"},
            ])

            items = service.list_accounts()
            self.assertEqual(len(items), 2)

            by_token = {item["access_token"]: item for item in items}
            item_rt = by_token["token-with-rt"]
            item_no_rt = by_token["token-without-rt"]

            self.assertTrue(item_rt["hasRefreshToken"])
            self.assertTrue(item_rt["has_refresh_token"])
            self.assertNotEqual(item_rt["refresh_token"], "secret-rt-123")
            self.assertEqual(item_rt["refresh_token"], anonymize_token("secret-rt-123"))

            self.assertFalse(item_no_rt["hasRefreshToken"])
            self.assertFalse(item_no_rt["has_refresh_token"])
            self.assertIsNone(item_no_rt["refresh_token"])

    def test_load_accounts_from_storage_preserves_refresh_token(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            file_path = Path(tmp_dir) / "accounts.json"
            initial_data = [
                {
                    "access_token": "tok-stored",
                    "refresh_token": "rt-stored",
                    "client_id": "app_EMoamEEZ73f0CkXaXp7hrann",
                    "status": "正常",
                }
            ]
            file_path.write_text(json.dumps(initial_data), encoding="utf-8")

            storage = JSONStorageBackend(file_path)
            service = AccountService(storage)

            acc = service.get_account("tok-stored")
            self.assertIsNotNone(acc)
            self.assertEqual(acc["refresh_token"], "rt-stored")
            self.assertEqual(acc["client_id"], "app_EMoamEEZ73f0CkXaXp7hrann")


class TestAccountOAuthRefresh(unittest.TestCase):
    def test_refresh_account_oauth_account_not_found(self) -> None:
        storage = MagicMock()
        storage.load_accounts.return_value = []
        service = AccountService(storage)

        result = service.refresh_account_oauth("non-existent-token")
        self.assertIsNone(result)

    def test_refresh_account_oauth_missing_refresh_token(self) -> None:
        storage = MagicMock()
        storage.load_accounts.return_value = [{"access_token": "tok-no-rt", "refresh_token": None}]
        service = AccountService(storage)

        result = service.refresh_account_oauth("tok-no-rt")
        self.assertIsNone(result)

    def test_refresh_account_oauth_200_success(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            storage = JSONStorageBackend(Path(tmp_dir) / "accounts.json")
            service = AccountService(storage)
            service.add_accounts([
                {
                    "access_token": "old-access-token",
                    "refresh_token": "old-refresh-token",
                    "client_id": "custom-client-id",
                    "status": "限流",
                    "disabled": True,
                    "consecutive_fail": 3,
                }
            ])

            mock_response = MagicMock()
            mock_response.status_code = 200
            mock_response.json.return_value = {
                "access_token": "new-access-token",
                "refresh_token": "new-refresh-token",
            }

            with patch("services.account_service.Session") as mock_session_cls, \
                 patch.object(service, "fetch_remote_info") as mock_fetch:

                mock_session = mock_session_cls.return_value
                mock_session.post.return_value = mock_response
                mock_fetch.return_value = {
                    "quota": 8,
                    "status": "正常",
                }

                res = service.refresh_account_oauth("old-access-token")

                self.assertIsNotNone(res)
                self.assertEqual(res["access_token"], "new-access-token")
                self.assertEqual(res["refresh_token"], "new-refresh-token")
                self.assertEqual(res["client_id"], "custom-client-id")
                self.assertEqual(res["status"], "正常")
                self.assertFalse(res["disabled"])
                self.assertEqual(res["consecutive_fail"], 0)
                self.assertEqual(res["quota"], 8)

                # Verify old token is gone and new token exists in service
                self.assertIsNone(service.get_account("old-access-token"))
                self.assertIsNotNone(service.get_account("new-access-token"))

                # Verify fetch_remote_info called with new token
                mock_fetch.assert_called_once_with("new-access-token")

                # Verify OAuth token endpoint was called with expected payload
                mock_session.post.assert_called_once()
                args, kwargs = mock_session.post.call_args
                self.assertEqual(args[0], "https://auth.openai.com/oauth/token")
                self.assertEqual(
                    kwargs["data"],
                    {
                        "grant_type": "refresh_token",
                        "refresh_token": "old-refresh-token",
                        "client_id": "custom-client-id",
                    },
                )

            # Verify persisted in storage
            reloaded_service = AccountService(storage)
            persisted = reloaded_service.get_account("new-access-token")
            self.assertIsNotNone(persisted)
            self.assertEqual(persisted["refresh_token"], "new-refresh-token")
            self.assertEqual(persisted["quota"], 8)
            self.assertIsNone(reloaded_service.get_account("old-access-token"))

    def test_refresh_account_oauth_200_preserves_old_rt_if_not_in_response(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            storage = JSONStorageBackend(Path(tmp_dir) / "accounts.json")
            service = AccountService(storage)
            service.add_accounts([
                {
                    "access_token": "old-access-token-2",
                    "refresh_token": "persistent-refresh-token",
                }
            ])

            mock_response = MagicMock()
            mock_response.status_code = 200
            mock_response.json.return_value = {
                "access_token": "new-access-token-2",
                # No refresh_token returned in response
            }

            with patch("services.account_service.Session") as mock_session_cls, \
                 patch.object(service, "fetch_remote_info") as mock_fetch:

                mock_session = mock_session_cls.return_value
                mock_session.post.return_value = mock_response
                mock_fetch.return_value = {"quota": 5, "status": "正常"}

                res = service.refresh_account_oauth("old-access-token-2")

                self.assertIsNotNone(res)
                self.assertEqual(res["access_token"], "new-access-token-2")
                self.assertEqual(res["refresh_token"], "persistent-refresh-token")

    def test_refresh_account_oauth_400_invalid_refresh_token(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            storage = JSONStorageBackend(Path(tmp_dir) / "accounts.json")
            service = AccountService(storage)
            service.add_accounts([
                {
                    "access_token": "tok-400",
                    "refresh_token": "bad-rt",
                    "status": "正常",
                }
            ])

            mock_response = MagicMock()
            mock_response.status_code = 400
            mock_response.text = '{"error": "invalid_refresh_token", "error_description": "token expired"}'
            mock_response.json.return_value = {
                "error": "invalid_refresh_token",
                "error_description": "token expired",
            }

            with patch("services.account_service.Session") as mock_session_cls:
                mock_session = mock_session_cls.return_value
                mock_session.post.return_value = mock_response

                res = service.refresh_account_oauth("tok-400")
                self.assertIsNone(res)

                # Account should NOT be deleted, but refresh_token marked invalid
                account = service.get_account("tok-400")
                self.assertIsNotNone(account)
                self.assertIsNone(account["refresh_token"])
                self.assertTrue(account.get("refresh_token_invalid"))

    def test_refresh_account_oauth_500_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            storage = JSONStorageBackend(Path(tmp_dir) / "accounts.json")
            service = AccountService(storage)
            service.add_accounts([
                {
                    "access_token": "tok-500",
                    "refresh_token": "valid-rt",
                    "status": "正常",
                }
            ])

            mock_response = MagicMock()
            mock_response.status_code = 500
            mock_response.text = "Internal Server Error"

            with patch("services.account_service.Session") as mock_session_cls:
                mock_session = mock_session_cls.return_value
                mock_session.post.return_value = mock_response

                res = service.refresh_account_oauth("tok-500")
                self.assertIsNone(res)

                # Account should NOT be deleted, refresh_token stays intact
                account = service.get_account("tok-500")
                self.assertIsNotNone(account)
                self.assertEqual(account["refresh_token"], "valid-rt")

    def test_refresh_account_oauth_request_exception(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            storage = JSONStorageBackend(Path(tmp_dir) / "accounts.json")
            service = AccountService(storage)
            service.add_accounts([
                {
                    "access_token": "tok-exc",
                    "refresh_token": "exc-rt",
                }
            ])

            with patch("services.account_service.Session") as mock_session_cls:
                mock_session = mock_session_cls.return_value
                mock_session.post.side_effect = RuntimeError("network connection refused")

                res = service.refresh_account_oauth("tok-exc")
                self.assertIsNone(res)

                # Account should NOT be deleted, refresh_token stays intact
                account = service.get_account("tok-exc")
                self.assertIsNotNone(account)
                self.assertEqual(account["refresh_token"], "exc-rt")


if __name__ == "__main__":
    unittest.main()
