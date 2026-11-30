from __future__ import annotations

import base64
import json
import tempfile
import time
import unittest
from pathlib import Path
from threading import Event
from unittest.mock import MagicMock, PropertyMock, patch

from api.support import start_limited_account_watcher, start_token_keepalive_watcher
from services.account_service import AccountService
from services.config import config
from services.storage.json_storage import JSONStorageBackend


def make_test_jwt(exp: int) -> str:
    header = base64.urlsafe_b64encode(json.dumps({"alg": "none"}).encode()).decode().rstrip("=")
    payload = base64.urlsafe_b64encode(json.dumps({"exp": exp}).encode()).decode().rstrip("=")
    return f"{header}.{payload}.sig"


class TestTokenKeepaliveWatcher(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.storage_path = Path(self.tmp_dir.name) / "accounts.json"
        self.storage = JSONStorageBackend(self.storage_path)
        self.service = AccountService(self.storage)

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_check_and_refresh_expiring_tokens_10h_vs_72h(self) -> None:
        """Mock 一个 exp 剩余 10 小时的账号和一个 exp 剩余 72 小时的账号，断言仅 10 小时的账号触发 refresh_account_oauth"""
        now = time.time()
        tok_10h = make_test_jwt(int(now + 10 * 3600))
        tok_72h = make_test_jwt(int(now + 72 * 3600))

        self.service.add_accounts([
            {
                "access_token": tok_10h,
                "refresh_token": "rt-10h",
                "status": "正常",
            },
            {
                "access_token": tok_72h,
                "refresh_token": "rt-72h",
                "status": "正常",
            },
        ])

        with patch.object(self.service, "refresh_account_oauth") as mock_refresh:
            mock_refresh.return_value = {"access_token": "new-tok-10h", "status": "正常"}

            refreshed = self.service.check_and_refresh_expiring_tokens(threshold_seconds=172800)

            mock_refresh.assert_called_once_with(tok_10h)
            self.assertEqual(refreshed, [tok_10h])

    def test_check_and_refresh_skips_account_without_refresh_token(self) -> None:
        """账号剩余有效期 < 48 小时但无 refresh_token 时应跳过"""
        now = time.time()
        tok_10h = make_test_jwt(int(now + 10 * 3600))

        self.service.add_accounts([
            {
                "access_token": tok_10h,
                "refresh_token": None,
                "status": "正常",
            },
        ])

        with patch.object(self.service, "refresh_account_oauth") as mock_refresh:
            refreshed = self.service.check_and_refresh_expiring_tokens()

            mock_refresh.assert_not_called()
            self.assertEqual(refreshed, [])

    def test_check_and_refresh_skips_non_jwt_token(self) -> None:
        """非合法 JWT（无 exp）账号跳过自动换新"""
        self.service.add_accounts([
            {
                "access_token": "not-a-valid-jwt-token",
                "refresh_token": "rt-valid",
                "status": "正常",
            },
        ])

        with patch.object(self.service, "refresh_account_oauth") as mock_refresh:
            refreshed = self.service.check_and_refresh_expiring_tokens()

            mock_refresh.assert_not_called()
            self.assertEqual(refreshed, [])

    def test_check_and_refresh_refreshes_already_expired_tokens(self) -> None:
        """已过期的账号（remain <= 0）具备 refresh_token 也应触发换新"""
        now = time.time()
        tok_expired = make_test_jwt(int(now - 3600))

        self.service.add_accounts([
            {
                "access_token": tok_expired,
                "refresh_token": "rt-expired",
                "status": "正常",
            },
        ])

        with patch.object(self.service, "refresh_account_oauth") as mock_refresh:
            mock_refresh.return_value = {"access_token": "new-tok", "status": "正常"}

            refreshed = self.service.check_and_refresh_expiring_tokens()

            mock_refresh.assert_called_once_with(tok_expired)
            self.assertEqual(refreshed, [tok_expired])

    def test_check_and_refresh_handles_refresh_failure(self) -> None:
        """refresh_account_oauth 失败时记录日志且不加入返回列表"""
        now = time.time()
        tok_10h = make_test_jwt(int(now + 10 * 3600))

        self.service.add_accounts([
            {
                "access_token": tok_10h,
                "refresh_token": "rt-10h",
                "status": "正常",
            },
        ])

        with patch.object(self.service, "refresh_account_oauth") as mock_refresh:
            mock_refresh.return_value = None

            refreshed = self.service.check_and_refresh_expiring_tokens()

            mock_refresh.assert_called_once_with(tok_10h)
            self.assertEqual(refreshed, [])

    def test_refresh_account_state_401_self_healing_success(self) -> None:
        """Mock 遇到 401 时，带 RT 的账号被触发 refresh_account_oauth 并自愈恢复为正常状态"""
        tok_old = "tok-401-with-rt"
        tok_new = "tok-401-healed"
        self.service.add_accounts([
            {
                "access_token": tok_old,
                "refresh_token": "rt-healable",
                "status": "正常",
                "quota": 5,
            },
        ])

        with patch.object(self.service, "fetch_remote_info") as mock_fetch, \
             patch.object(self.service, "refresh_account_oauth") as mock_refresh:

            mock_fetch.side_effect = RuntimeError("/backend-api/me failed: HTTP 401")
            mock_refresh.return_value = {
                "access_token": tok_new,
                "refresh_token": "rt-healable",
                "status": "正常",
                "quota": 8,
            }

            result = self.service.refresh_account_state(tok_old)

            mock_refresh.assert_called_once_with(tok_old)
            self.assertIsNotNone(result)
            self.assertEqual(result["status"], "正常")
            self.assertEqual(result["access_token"], tok_new)
            self.assertEqual(result["quota"], 8)

    def test_refresh_account_state_401_self_healing_failure(self) -> None:
        """遇到 401 且 refresh_account_oauth 换新失败时，标记为异常"""
        tok_old = "tok-401-rt-fail"
        self.service.add_accounts([
            {
                "access_token": tok_old,
                "refresh_token": "rt-broken",
                "status": "正常",
                "quota": 5,
            },
        ])

        with patch.object(self.service, "fetch_remote_info") as mock_fetch, \
             patch.object(self.service, "refresh_account_oauth") as mock_refresh, \
             patch.object(type(config), "auto_remove_invalid_accounts", new_callable=PropertyMock, return_value=False):

            mock_fetch.side_effect = RuntimeError("/backend-api/me failed: HTTP 401")
            mock_refresh.return_value = None

            result = self.service.refresh_account_state(tok_old)

            mock_refresh.assert_called_once_with(tok_old)
            self.assertIsNotNone(result)
            self.assertEqual(result["status"], "异常")
            self.assertEqual(result["quota"], 0)

    def test_refresh_account_state_401_without_refresh_token(self) -> None:
        """遇到 401 且无 refresh_token 时，不触发换新并标记为异常"""
        tok_old = "tok-401-no-rt"
        self.service.add_accounts([
            {
                "access_token": tok_old,
                "refresh_token": None,
                "status": "正常",
                "quota": 5,
            },
        ])

        with patch.object(self.service, "fetch_remote_info") as mock_fetch, \
             patch.object(self.service, "refresh_account_oauth") as mock_refresh, \
             patch.object(type(config), "auto_remove_invalid_accounts", new_callable=PropertyMock, return_value=False):

            mock_fetch.side_effect = RuntimeError("/backend-api/me failed: HTTP 401")

            result = self.service.refresh_account_state(tok_old)

            mock_refresh.assert_not_called()
            self.assertIsNotNone(result)
            self.assertEqual(result["status"], "异常")

    def test_refresh_accounts_401_self_healing_success(self) -> None:
        """在 batch refresh_accounts 时，401 带 RT 账号成功自愈并计入 refreshed 且不记为 error"""
        tok1 = "tok1-401"
        tok2 = "tok2-ok"

        self.service.add_accounts([
            {
                "access_token": tok1,
                "refresh_token": "rt1",
                "status": "正常",
            },
            {
                "access_token": tok2,
                "refresh_token": "rt2",
                "status": "正常",
            },
        ])

        def fake_fetch_remote_info(token: str) -> dict:
            if token == tok1:
                raise RuntimeError("/backend-api/me failed: HTTP 401")
            return {"status": "正常", "quota": 10}

        with patch.object(self.service, "fetch_remote_info", side_effect=fake_fetch_remote_info), \
             patch.object(self.service, "refresh_account_oauth") as mock_refresh:

            mock_refresh.return_value = {
                "access_token": "tok1-healed",
                "refresh_token": "rt1",
                "status": "正常",
                "quota": 10,
            }

            result = self.service.refresh_accounts([tok1, tok2])

            mock_refresh.assert_called_once_with(tok1)
            self.assertEqual(result["refreshed"], 2)
            self.assertEqual(result["errors"], [])

    def test_refresh_accounts_401_self_healing_failure(self) -> None:
        """在 batch refresh_accounts 时，401 带 RT 但换新失败则标记异常并记录 error"""
        tok1 = "tok1-401-fail"

        self.service.add_accounts([
            {
                "access_token": tok1,
                "refresh_token": "rt1",
                "status": "正常",
            },
        ])

        with patch.object(self.service, "fetch_remote_info", side_effect=RuntimeError("/backend-api/me failed: HTTP 401")), \
             patch.object(self.service, "refresh_account_oauth", return_value=None), \
             patch.object(type(config), "auto_remove_invalid_accounts", new_callable=PropertyMock, return_value=False):

            result = self.service.refresh_accounts([tok1])

            self.assertEqual(result["refreshed"], 0)
            self.assertEqual(len(result["errors"]), 1)
            self.assertEqual(result["errors"][0]["access_token"], tok1)

            acc = self.service.get_account(tok1)
            self.assertIsNotNone(acc)
            self.assertEqual(acc["status"], "异常")

    def test_start_token_keepalive_watcher_runs_and_stops(self) -> None:
        """测试独立的 start_token_keepalive_watcher 守护线程能周期运行并随 stop_event 正常停止"""
        stop_event = Event()
        call_count = 0

        def fake_check(threshold_seconds: int = 172800) -> list[str]:
            nonlocal call_count
            call_count += 1
            return []

        with patch("api.support.account_service.check_and_refresh_expiring_tokens", side_effect=fake_check):
            thread = start_token_keepalive_watcher(stop_event, interval_seconds=0.01)
            self.assertTrue(thread.is_alive())

            # 让 worker 至少跑一次
            for _ in range(50):
                if call_count >= 1:
                    break
                time.sleep(0.01)

            stop_event.set()
            thread.join(timeout=1)

            self.assertFalse(thread.is_alive())
            self.assertGreaterEqual(call_count, 1)

    def test_start_token_keepalive_watcher_handles_exceptions(self) -> None:
        """测试 start_token_keepalive_watcher 在 check_and_refresh_expiring_tokens 抛异常时不中断守护线程"""
        stop_event = Event()
        call_count = 0

        def error_check(threshold_seconds: int = 172800) -> list[str]:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise RuntimeError("Simulated network error")
            return []

        with patch("api.support.account_service.check_and_refresh_expiring_tokens", side_effect=error_check):
            thread = start_token_keepalive_watcher(stop_event, interval_seconds=0.01)

            for _ in range(50):
                if call_count >= 2:
                    break
                time.sleep(0.01)

            stop_event.set()
            thread.join(timeout=1)

            self.assertFalse(thread.is_alive())
            self.assertGreaterEqual(call_count, 2)

    def test_start_limited_account_watcher_triggers_keepalive(self) -> None:
        """测试 start_limited_account_watcher 巡检循环中同样调用 check_and_refresh_expiring_tokens"""
        stop_event = Event()
        keepalive_called = False

        def fake_keepalive(threshold_seconds: int = 172800) -> list[str]:
            nonlocal keepalive_called
            keepalive_called = True
            return []

        with patch("api.support.account_service.list_limited_tokens", return_value=[]), \
             patch("api.support.account_service.check_and_refresh_expiring_tokens", side_effect=fake_keepalive), \
             patch.object(type(config), "refresh_account_interval_minute", new_callable=PropertyMock, return_value=1):

            thread = start_limited_account_watcher(stop_event)

            for _ in range(50):
                if keepalive_called:
                    break
                time.sleep(0.01)

            stop_event.set()
            thread.join(timeout=1)

            self.assertFalse(thread.is_alive())
            self.assertTrue(keepalive_called)


if __name__ == "__main__":
    unittest.main()
