from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
import base64
import hashlib
import json
import time
from pathlib import Path
from threading import Lock
from typing import Any, Iterator
from datetime import datetime, timezone

from curl_cffi.requests import Session
from services.fingerprint import resolve

from services.config import config
from services.log_service import (
    LOG_TYPE_ACCOUNT,
    log_service,
)
from services.proxy_service import proxy_settings
from services.storage.base import StorageBackend
from utils.helper import anonymize_token

if not hasattr(proxy_settings, "get_proxy_url"):
    proxy_settings.get_proxy_url = lambda: config.get_proxy_settings()


def _extract_jwt_exp(token: str) -> int | None:
    if not isinstance(token, str):
        return None
    raw = token.strip()
    if not raw:
        return None
    parts = raw.split(".")
    if len(parts) < 2:
        return None
    payload = parts[1]
    payload += "=" * ((4 - len(payload) % 4) % 4)
    try:
        decoded = base64.urlsafe_b64decode(payload.encode("utf-8"))
        data = json.loads(decoded.decode("utf-8"))
        if not isinstance(data, dict):
            return None
        exp = data.get("exp")
        if exp is None or isinstance(exp, bool):
            return None
        return int(exp)
    except Exception:
        return None


class AccountService:
    _extract_jwt_exp = staticmethod(_extract_jwt_exp)

    ACCOUNT_TYPE_MAP = {
        "free": "Free",
        "plus": "Plus",
        "prolite": "ProLite",
        "pro_lite": "ProLite",
        "team": "Team",
        "pro": "Pro",
        "personal": "Plus",
        "business": "Team",
        "enterprise": "Team",
    }

    def __init__(self, storage_backend: StorageBackend):
        self.storage = storage_backend
        self._lock = Lock()
        self._index = 0
        self._accounts = self._load_accounts()
        self._busy_tokens: set[str] = set()
        self._refresh_mono: dict[str, float] = {}
        self._refresh_ttl_seconds = 120.0

    @staticmethod
    def _clean_token(value: Any) -> str:
        return str(value or "").strip()

    def _clean_tokens(self, tokens: list[Any]) -> list[str]:
        cleaned: list[str] = []
        seen = set()
        for token in tokens:
            if isinstance(token, dict):
                value = self._clean_token(token.get("access_token"))
            else:
                value = self._clean_token(token)
            if value and value not in seen:
                seen.add(value)
                cleaned.append(value)
        return cleaned

    def _find_account_index(self, access_token: str) -> int:
        for index, item in enumerate(self._accounts):
            if self._clean_token(item.get("access_token")) == access_token:
                return index
        return -1

    @staticmethod
    def _is_restore_at_expired(value: object) -> bool:
        if value is None:
            return False
        if isinstance(value, (int, float)):
            try:
                candidate = datetime.fromtimestamp(value, tz=timezone.utc)
                return datetime.now(timezone.utc) >= candidate
            except (ValueError, OSError):
                return False
        raw = str(value or "").strip()
        if not raw:
            return False
        try:
            candidate = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if candidate.tzinfo is None:
                candidate = candidate.replace(tzinfo=timezone.utc)
            return datetime.now(timezone.utc) >= candidate.astimezone(timezone.utc)
        except ValueError:
            try:
                ts = float(raw)
                candidate = datetime.fromtimestamp(ts, tz=timezone.utc)
                return datetime.now(timezone.utc) >= candidate
            except (ValueError, OSError):
                return False

    @staticmethod
    def _is_image_account_available(account: dict) -> bool:
        if not isinstance(account, dict):
            return False
        if bool(account.get("disabled")):
            return False
        status = str(account.get("status") or "").strip()
        if status in {"禁用", "异常"}:
            return False
        if status == "限流":
            restore_at = account.get("restore_at") or account.get("restoreAt")
            if not AccountService._is_restore_at_expired(restore_at):
                return False
            return True
        if bool(account.get("image_quota_unknown")):
            return True
        try:
            quota = int(account.get("quota") or 0)
        except (TypeError, ValueError):
            quota = 0
        if quota > 0:
            return True
        account_type = str(account.get("type") or account.get("plan_type") or "").strip().lower()
        if account_type in {"plus", "pro", "team", "enterprise"}:
            return True
        return False

    def _decode_access_token_payload(self, access_token: str) -> dict[str, Any]:
        parts = self._clean_token(access_token).split(".")
        if len(parts) < 2:
            return {}
        payload = parts[1]
        payload += "=" * (-len(payload) % 4)
        try:
            decoded = base64.urlsafe_b64decode(payload.encode("utf-8"))
            data = json.loads(decoded.decode("utf-8"))
        except Exception:
            return {}
        return data if isinstance(data, dict) else {}

    def _normalize_account_type(self, value: Any) -> str | None:
        return self.ACCOUNT_TYPE_MAP.get(self._clean_token(value).lower())

    def _search_account_type(self, value: Any) -> str | None:
        if isinstance(value, dict):
            for key, item in value.items():
                key_text = self._clean_token(key).lower()
                if any(flag in key_text for flag in ("plan", "type", "subscription", "workspace", "tier")):
                    matched = self._normalize_account_type(item)
                    if matched:
                        return matched
                    matched = self._search_account_type(item)
                    if matched:
                        return matched
            return None
        if isinstance(value, list):
            for item in value:
                matched = self._search_account_type(item)
                if matched:
                    return matched
            return None
        return None

    def _detect_account_type(self, access_token: str, me_payload: Any, init_payload: Any) -> str:
        token_payload = self._decode_access_token_payload(access_token)

        auth_payload = token_payload.get("https://api.openai.com/auth")
        print("检测账户类型响应", auth_payload)
        if isinstance(auth_payload, dict):
            matched = self._normalize_account_type(auth_payload.get("chatgpt_plan_type"))
            if matched:
                return matched

        for payload in (me_payload, init_payload, token_payload):
            matched = self._search_account_type(payload)
            if matched:
                return matched

        return "Free"

    def _normalize_account(self, item: dict) -> dict | None:
        if not isinstance(item, dict):
            return None
        access_token = self._clean_token(item.get("access_token"))
        if not access_token:
            return None
        normalized = dict(item)
        normalized["access_token"] = access_token
        normalized["type"] = self._clean_token(normalized.get("type")) or "Free"
        normalized["status"] = self._clean_token(normalized.get("status")) or "正常"
        normalized["quota"] = int(normalized.get("quota") if normalized.get("quota") is not None else 0)
        if normalized["quota"] < 0:
            normalized["quota"] = 0
        normalized["image_quota_unknown"] = bool(normalized.get("image_quota_unknown"))
        normalized["email"] = self._clean_token(normalized.get("email")) or None
        normalized["user_id"] = self._clean_token(normalized.get("user_id")) or None
        limits_progress = normalized.get("limits_progress")
        normalized["limits_progress"] = limits_progress if isinstance(limits_progress, list) else []
        normalized["default_model_slug"] = self._clean_token(normalized.get("default_model_slug")) or None
        normalized["restore_at"] = self._clean_token(normalized.get("restore_at")) or None
        normalized["success"] = int(normalized.get("success") or 0)
        normalized["fail"] = int(normalized.get("fail") or 0)
        normalized["disabled"] = bool(normalized.get("disabled"))
        normalized["consecutive_fail"] = int(normalized.get("consecutive_fail") or 0)
        normalized["last_used_at"] = normalized.get("last_used_at")
        refresh_token = self._clean_token(normalized.get("refresh_token")) or None
        normalized["refresh_token"] = refresh_token
        client_id = self._clean_token(normalized.get("client_id")) or "app_EMoamEEZ73f0CkXaXp7hrann"
        normalized["client_id"] = client_id
        if "refresh_token_invalid" in normalized:
            normalized["refresh_token_invalid"] = bool(normalized.get("refresh_token_invalid"))
        normalized["password"] = self._clean_token(normalized.get("password")) or None
        normalized["totp_secret"] = self._clean_token(normalized.get("totp_secret")) or None
        return normalized

    @staticmethod
    def _extract_quota_and_restore_at(limits_progress: list[Any]) -> tuple[int, str | None, bool]:
        quota = 0
        restore_at = None
        for item in limits_progress:
            if not isinstance(item, dict) or item.get("feature_name") != "image_gen":
                continue
            quota = int(item.get("remaining") or 0)
            restore_at = str(item.get("reset_after") or "").strip() or None
            return quota, restore_at, False
        return quota, restore_at, True

    def _load_accounts(self) -> list[dict]:
        accounts = self.storage.load_accounts()
        return [normalized for item in accounts if (normalized := self._normalize_account(item)) is not None]

    def _save_accounts(self) -> None:
        self.storage.save_accounts(self._accounts)

    def _build_remote_headers(self, access_token: str) -> tuple[dict[str, str], str]:
        account = self.get_account(access_token) or {}
        user_agent = self._clean_token(account.get("user-agent") or account.get("user_agent"))
        # 指纹三件套必须同源：impersonate 决定 TLS 握手，UA 由它派生，
        # sec-ch-ua* 交给 curl_cffi profile 注入（手动写必然与握手矛盾）。
        impersonate, _ua = resolve(self._clean_token(account.get("impersonate")) or None)
        headers = {
            "authorization": f"Bearer {access_token}",
            "accept": "*/*",
            "accept-language": "zh-CN,zh;q=0.9,en;q=0.8",
            "content-type": "application/json",
            "oai-language": "zh-CN",
            "origin": "https://chatgpt.com",
            "referer": "https://chatgpt.com/",
            "sec-fetch-dest": "empty",
            "sec-fetch-mode": "cors",
            "sec-fetch-site": "same-origin",
            # 原来是写死的 "Windows ... Chrome/131"，而 impersonate 是 chrome120
            # （平台还是 macOS）—— UA 与 TLS 指纹互相矛盾，典型的机器人特征。
            "user-agent": user_agent or _ua,
        }
        device_id = self._clean_token(account.get("oai-device-id") or account.get("oai_device_id"))
        session_id = self._clean_token(account.get("oai-session-id") or account.get("oai_session_id"))
        if device_id:
            headers["oai-device-id"] = device_id
        if session_id:
            headers["oai-session-id"] = session_id
        return headers, impersonate

    def _public_items(self, accounts: list[dict]) -> list[dict]:
        return [
            {
                "id": hashlib.sha1(access_token.encode("utf-8")).hexdigest()[:16],
                "access_token": access_token,
                "type": account.get("type") or "Free",
                "status": account.get("status") or "正常",
                "quota": account.get("quota") if account.get("quota") is not None else 0,
                "imageQuotaUnknown": bool(account.get("image_quota_unknown")),
                "email": account.get("email"),
                "user_id": account.get("user_id"),
                "limits_progress": account.get("limits_progress") or [],
                "default_model_slug": account.get("default_model_slug"),
                "restoreAt": account.get("restore_at"),
                "success": int(account.get("success") or 0),
                "fail": int(account.get("fail") or 0),
                "disabled": bool(account.get("disabled")),
                "consecutiveFail": int(account.get("consecutive_fail") or 0),
                "lastUsedAt": account.get("last_used_at"),
                "hasRefreshToken": bool(account.get("refresh_token")),
                "has_refresh_token": bool(account.get("refresh_token")),
                "refresh_token": anonymize_token(account.get("refresh_token")) if account.get("refresh_token") else None,
                "client_id": account.get("client_id") or "app_EMoamEEZ73f0CkXaXp7hrann",
                "hasPassword": bool(account.get("password")),
                "hasTotp": bool(account.get("totp_secret")),
            }
            for account in accounts
            if (access_token := self._clean_token(account.get("access_token")))
        ]

    def list_tokens(self) -> list[str]:
        with self._lock:
            return [token for item in self._accounts if (token := self._clean_token(item.get("access_token")))]

    def _list_available_candidate_tokens(self, excluded_tokens: set[str] | None = None) -> list[str]:
        excluded = {self._clean_token(token) for token in (excluded_tokens or set()) if self._clean_token(token)}
        return [
            token
            for item in self._accounts
            if self._is_image_account_available(item)
               and (token := self._clean_token(item.get("access_token")))
               and token not in excluded
        ]

    def _pick_next_candidate_token(self, excluded_tokens: set[str] | None = None) -> str:
        with self._lock:
            excluded = {self._clean_token(token) for token in (excluded_tokens or set()) if self._clean_token(token)}
            excluded |= set(self._busy_tokens)
            tokens = self._list_available_candidate_tokens(excluded)
            if not tokens:
                raise RuntimeError("no available image quota")
            access_token = tokens[self._index % len(tokens)]
            self._index += 1
            return access_token

    def refresh_account_state(self, access_token: str) -> dict | None:
        token_ref = anonymize_token(access_token)
        try:
            remote_info = self.fetch_remote_info(access_token)
        except Exception as exc:
            message = str(exc)
            print(f"[account-available] refresh token={token_ref} fail {message}")
            is_401 = "HTTP 401" in message or " 401" in message or getattr(exc, "status_code", None) == 401
            if is_401:
                account = self.get_account(access_token)
                if account and self._clean_token(account.get("refresh_token")):
                    print(f"[account-available] token={token_ref} got 401, attempting oauth self-healing...")
                    try:
                        healed = self.refresh_account_oauth(access_token)
                    except Exception as heal_exc:
                        print(f"[account-available] oauth self-healing error: {heal_exc}")
                        healed = None
                    if healed:
                        print(f"[account-available] token={token_ref} self-healed successfully")
                        return healed
                account = self.get_account(access_token)
                if account and account.get("password") and account.get("totp_secret"):
                    print(f"[account-available] token={token_ref} attempting protocol relogin self-healing...")
                    try:
                        healed = self.relogin_account_protocol(access_token)
                    except Exception as heal_exc:
                        print(f"[account-available] protocol self-healing error: {heal_exc}")
                        healed = None
                    if healed:
                        print(f"[account-available] token={token_ref} self-healed via protocol successfully")
                        return healed
                if config.auto_remove_invalid_accounts and self.remove_token(access_token):
                    log_service.add(LOG_TYPE_ACCOUNT, "自动移除异常账号", {"source": "refresh_account_state", "token": token_ref})
                    return None
                return self.update_account(
                    access_token,
                    {
                        "status": "异常",
                        "quota": 0,
                    },
                )
            return None
        return self.update_account(access_token, remote_info)

    def refresh_account_oauth(self, access_token: str) -> dict | None:
        access_token = self._clean_token(access_token)
        if not access_token:
            return None

        account = self.get_account(access_token)
        if not account:
            return None

        refresh_token = self._clean_token(account.get("refresh_token"))
        if not refresh_token:
            return None

        client_id = self._clean_token(account.get("client_id")) or "app_EMoamEEZ73f0CkXaXp7hrann"

        token_ref = anonymize_token(access_token)
        print(f"[account-oauth-refresh] start token={token_ref}")

        impersonate, _ua = resolve(self._clean_token(account.get("impersonate")) or None)
        session = Session(**proxy_settings.build_session_kwargs(impersonate=impersonate, verify=True))
        try:
            payload = {
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": client_id,
            }
            headers = {
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json",
            }
            response = session.post(
                "https://auth.openai.com/oauth/token",
                data=payload,
                headers=headers,
                timeout=30,
            )
        except Exception as exc:
            print(f"[account-oauth-refresh] request exception: {exc}")
            log_service.add(
                LOG_TYPE_ACCOUNT,
                "OAuth换新请求异常",
                {"token": token_ref, "error": str(exc)},
            )
            return None
        finally:
            session.close()

        if response.status_code != 200:
            resp_text = getattr(response, "text", "") or ""
            print(f"[account-oauth-refresh] fail token={token_ref} status={response.status_code} body={resp_text[:200]}")
            is_invalid_rt = False
            if response.status_code == 400:
                if "invalid_refresh_token" in resp_text:
                    is_invalid_rt = True
                else:
                    try:
                        err_json = response.json()
                        if isinstance(err_json, dict):
                            err_val = str(err_json.get("error") or "")
                            err_desc = str(err_json.get("error_description") or "")
                            err_code = str(err_json.get("code") or "")
                            if any("invalid_refresh_token" in x for x in (err_val, err_desc, err_code)):
                                is_invalid_rt = True
                    except Exception:
                        pass

            if is_invalid_rt:
                self.update_account(
                    access_token,
                    {
                        "refresh_token": None,
                        "refresh_token_invalid": True,
                    },
                )
                log_service.add(
                    LOG_TYPE_ACCOUNT,
                    "OAuth换新失败: refresh_token失效",
                    {
                        "token": token_ref,
                        "status_code": response.status_code,
                        "body": resp_text[:200],
                    },
                )
                account = self.get_account(access_token)
                if account and account.get("password") and account.get("totp_secret"):
                    print(f"[account-oauth-refresh] token={token_ref} invalid RT, attempting protocol relogin fallback...")
                    return self.relogin_account_protocol(access_token)
            else:
                log_service.add(
                    LOG_TYPE_ACCOUNT,
                    f"OAuth换新失败: HTTP {response.status_code}",
                    {
                        "token": token_ref,
                        "status_code": response.status_code,
                        "body": resp_text[:200],
                    },
                )
            return None

        try:
            data = response.json()
        except Exception:
            data = {}

        if not isinstance(data, dict):
            print(f"[account-oauth-refresh] fail token={token_ref}: invalid json in 200 response")
            log_service.add(
                LOG_TYPE_ACCOUNT,
                "OAuth换新失败: 响应非合法JSON",
                {"token": token_ref},
            )
            return None

        new_access_token = self._clean_token(data.get("access_token"))
        if not new_access_token:
            print(f"[account-oauth-refresh] fail token={token_ref}: missing access_token in response")
            log_service.add(
                LOG_TYPE_ACCOUNT,
                "OAuth换新失败: 响应缺少access_token",
                {"token": token_ref},
            )
            return None

        new_refresh_token = self._clean_token(data.get("refresh_token")) or refresh_token

        with self._lock:
            index = self._find_account_index(access_token)
            if index < 0:
                return None
            next_account = dict(self._accounts[index])
            next_account["access_token"] = new_access_token
            next_account["refresh_token"] = new_refresh_token
            next_account["status"] = "正常"
            next_account["disabled"] = False
            next_account["consecutive_fail"] = 0
            next_account["refresh_token_invalid"] = False
            normalized = self._normalize_account(next_account)
            if normalized is None:
                return None
            self._accounts[index] = normalized
            self._save_accounts()
            self._refresh_mono.pop(access_token, None)
            self._busy_tokens.discard(access_token)

        try:
            remote_info = self.fetch_remote_info(new_access_token)
            if isinstance(remote_info, dict):
                updated = self.update_account(new_access_token, remote_info)
                if updated:
                    normalized = updated
        except Exception as exc:
            print(f"[account-oauth-refresh] fetch_remote_info fail {exc}")

        log_service.add(
            LOG_TYPE_ACCOUNT,
            "OAuth自动换新成功",
            {
                "old_token": token_ref,
                "new_token": anonymize_token(new_access_token),
            },
        )
        return self.get_account(new_access_token) or normalized

    def relogin_account_protocol(self, access_token: str) -> dict | None:
        access_token = self._clean_token(access_token)
        if not access_token:
            return None

        account = self.get_account(access_token)
        if not account:
            return None

        email = self._clean_token(account.get("email"))
        password = self._clean_token(account.get("password"))
        totp_secret = self._clean_token(account.get("totp_secret"))
        if not email or not password or not totp_secret:
            return None

        from services.protocol_login import login_with_password_and_totp

        proxy = proxy_settings.get_proxy_url()
        token_ref = anonymize_token(access_token)
        print(f"[account-protocol-relogin] start token={token_ref} email={email}")

        try:
            res = login_with_password_and_totp(
                email=email,
                password=password,
                totp_secret=totp_secret,
                proxy=proxy,
            )
        except Exception as exc:
            print(f"[account-protocol-relogin] exception token={token_ref}: {exc}")
            log_service.add(
                LOG_TYPE_ACCOUNT,
                "协议重登异常",
                {"token": token_ref, "email": email, "error": str(exc)},
            )
            return None

        if not isinstance(res, dict):
            return None

        if res.get("is_banned"):
            print(f"[account-protocol-relogin] token={token_ref} detected ban: {res.get('message')}")
            self.update_account(
                access_token,
                {
                    "status": "封禁",
                    "disabled": True,
                },
            )
            log_service.add(
                LOG_TYPE_ACCOUNT,
                "协议重登失败: 账号封禁",
                {
                    "token": token_ref,
                    "email": email,
                    "message": str(res.get("message") or ""),
                },
            )
            return None

        if not res.get("ok"):
            print(f"[account-protocol-relogin] token={token_ref} fail: {res.get('message')}")
            log_service.add(
                LOG_TYPE_ACCOUNT,
                "协议重登失败",
                {
                    "token": token_ref,
                    "email": email,
                    "message": str(res.get("message") or ""),
                },
            )
            return None

        tokens = res.get("tokens") if isinstance(res.get("tokens"), dict) else {}
        new_access_token = self._clean_token(tokens.get("access_token") or res.get("access_token"))
        new_refresh_token = self._clean_token(tokens.get("refresh_token") or res.get("refresh_token"))

        if not new_access_token:
            print(f"[account-protocol-relogin] fail token={token_ref}: missing access_token in response")
            log_service.add(
                LOG_TYPE_ACCOUNT,
                "协议重登失败: 响应缺少access_token",
                {"token": token_ref, "email": email},
            )
            return None

        with self._lock:
            index = self._find_account_index(access_token)
            if index < 0:
                return None
            next_account = dict(self._accounts[index])
            next_account["access_token"] = new_access_token
            if new_refresh_token:
                next_account["refresh_token"] = new_refresh_token
            next_account["status"] = "正常"
            next_account["disabled"] = False
            next_account["consecutive_fail"] = 0
            next_account["refresh_token_invalid"] = False
            normalized = self._normalize_account(next_account)
            if normalized is None:
                return None
            self._accounts[index] = normalized
            self._save_accounts()
            self._refresh_mono.pop(access_token, None)
            self._busy_tokens.discard(access_token)

        try:
            remote_info = self.fetch_remote_info(new_access_token)
            if isinstance(remote_info, dict):
                updated = self.update_account(new_access_token, remote_info)
                if updated:
                    normalized = updated
        except Exception as exc:
            print(f"[account-protocol-relogin] fetch_remote_info fail {exc}")

        log_service.add(
            LOG_TYPE_ACCOUNT,
            "协议重登成功",
            {
                "old_token": token_ref,
                "new_token": anonymize_token(new_access_token),
                "email": email,
            },
        )
        return self.get_account(new_access_token) or normalized

    def get_available_access_token(self) -> str:
        attempted_tokens: set[str] = set()
        while True:
            access_token = self._pick_next_candidate_token(excluded_tokens=attempted_tokens)
            attempted_tokens.add(access_token)
            token_ref = anonymize_token(access_token)
            now = time.monotonic()
            last_refresh = self._refresh_mono.get(access_token)
            if last_refresh is not None and now - last_refresh < self._refresh_ttl_seconds:
                cached = self.get_account(access_token)
                if self._is_image_account_available(cached or {}):
                    return access_token
            account = self.refresh_account_state(access_token)
            self._refresh_mono[access_token] = time.monotonic()
            if self._is_image_account_available(account or {}):
                return access_token
            print(
                f"[account-available] skip token={token_ref} "
                f"quota={account.get('quota') if account else 'unknown'} "
                f"status={account.get('status') if account else 'unknown'}"
            )

    def mark_token_busy(self, access_token: str, busy: bool) -> None:
        token = self._clean_token(access_token)
        if not token:
            return
        with self._lock:
            if busy:
                self._busy_tokens.add(token)
            else:
                self._busy_tokens.discard(token)

    @contextmanager
    def borrow_image_token(self) -> Iterator[str]:
        access_token = self.get_available_access_token()
        self.mark_token_busy(access_token, True)
        try:
            yield access_token
        finally:
            self.mark_token_busy(access_token, False)

    def next_token(self) -> str:
        return self.get_available_access_token()

    def has_available_account(self) -> bool:
        with self._lock:
            return any(self._is_image_account_available(item) for item in self._accounts)

    def get_account(self, access_token: str) -> dict | None:
        access_token = self._clean_token(access_token)
        if not access_token:
            return None
        with self._lock:
            index = self._find_account_index(access_token)
            if index >= 0:
                return dict(self._accounts[index])
        return None

    def list_accounts(self) -> list[dict]:
        with self._lock:
            return self._public_items(self._accounts)

    def list_limited_tokens(self) -> list[str]:
        with self._lock:
            return [
                token
                for item in self._accounts
                if item.get("status") == "限流"
                   and (token := self._clean_token(item.get("access_token")))
            ]

    def check_and_refresh_expiring_tokens(self, threshold_seconds: int = 172800) -> list[str]:
        refreshed_tokens: list[str] = []
        for account in self.list_accounts():
            if not isinstance(account, dict):
                continue
            access_token = self._clean_token(account.get("access_token"))
            if not access_token:
                continue
            rt = account.get("refresh_token")
            has_rt = bool(self._clean_token(rt) if isinstance(rt, str) else rt) or bool(account.get("has_refresh_token")) or bool(account.get("hasRefreshToken"))
            if not has_rt:
                continue
            exp = self._extract_jwt_exp(access_token)
            if exp is None:
                continue
            remain = exp - time.time()
            if remain < threshold_seconds:
                token_ref = anonymize_token(access_token)
                print(f"[token-keepalive] token={token_ref} remain={remain:.0f}s < threshold={threshold_seconds}s, refreshing...")
                try:
                    refreshed = self.refresh_account_oauth(access_token)
                except Exception as exc:
                    print(f"[token-keepalive] fail token={token_ref} error={exc}")
                    refreshed = None
                if refreshed:
                    print(f"[token-keepalive] token={token_ref} refreshed successfully")
                    refreshed_tokens.append(access_token)
        return refreshed_tokens

    def add_accounts(self, tokens: list[Any]) -> dict:
        cleaned_tokens = self._clean_tokens(tokens)
        if not cleaned_tokens:
            return {"added": 0, "skipped": 0, "items": self.list_accounts()}

        with self._lock:
            indexed = {self._clean_token(item.get("access_token")): dict(item) for item in self._accounts}
            added = 0
            skipped = 0
            seen = set()
            for raw_item in tokens:
                if isinstance(raw_item, dict):
                    access_token = self._clean_token(raw_item.get("access_token"))
                    extra = dict(raw_item)
                else:
                    access_token = self._clean_token(raw_item)
                    extra = {}
                if not access_token or access_token in seen:
                    continue
                seen.add(access_token)
                current = indexed.get(access_token)
                if current is None:
                    added += 1
                    current = {}
                else:
                    skipped += 1
                account = self._normalize_account(
                    {
                        **current,
                        **extra,
                        "access_token": access_token,
                        "type": str(extra.get("type") or current.get("type") or "Free"),
                    }
                )
                if account is not None:
                    indexed[access_token] = account
            self._accounts = list(indexed.values())
            self._save_accounts()
            items = self._public_items(self._accounts)
            log_service.add(LOG_TYPE_ACCOUNT, f"新增 {added} 个账号，跳过 {skipped} 个", {"added": added, "skipped": skipped})
        return {"added": added, "skipped": skipped, "items": items}

    def delete_accounts(self, tokens: list[str]) -> dict:
        target_set = set(self._clean_tokens(tokens))
        if not target_set:
            return {"removed": 0, "items": self.list_accounts()}
        with self._lock:
            before = len(self._accounts)
            self._accounts = [item for item in self._accounts if
                              self._clean_token(item.get("access_token")) not in target_set]
            removed = before - len(self._accounts)
            if self._accounts:
                self._index %= len(self._accounts)
            else:
                self._index = 0
            if removed:
                self._save_accounts()
                log_service.add(LOG_TYPE_ACCOUNT, f"删除 {removed} 个账号", {"removed": removed})
            items = self._public_items(self._accounts)
        return {"removed": removed, "items": items}

    def remove_token(self, access_token: str) -> bool:
        return bool(self.delete_accounts([access_token])["removed"])

    def update_account(self, access_token: str, updates: dict) -> dict | None:
        access_token = self._clean_token(access_token)
        if not access_token:
            return None
        with self._lock:
            index = self._find_account_index(access_token)
            if index < 0:
                return None
            merged_updates = dict(updates)
            # 手动启用账号时同时清零连续失败计数，避免再次触发自动禁用
            if merged_updates.get("disabled") is False:
                merged_updates["consecutive_fail"] = 0
            account = self._normalize_account({**self._accounts[index], **merged_updates, "access_token": access_token})
            if account is None:
                return None
            self._accounts[index] = account
            self._save_accounts()
            log_service.add(LOG_TYPE_ACCOUNT, "更新账号", {"token": anonymize_token(access_token), "status": account.get("status")})
            return dict(account)
        return None

    def mark_image_result(self, access_token: str, success: bool) -> dict | None:
        access_token = self._clean_token(access_token)
        if not access_token:
            return None
        auto_disabled = False
        with self._lock:
            index = self._find_account_index(access_token)
            if index < 0:
                return None
            next_item = dict(self._accounts[index])
            next_item["last_used_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            image_quota_unknown = bool(next_item.get("image_quota_unknown"))
            if success:
                next_item["success"] = int(next_item.get("success") or 0) + 1
                next_item["consecutive_fail"] = 0
                if not image_quota_unknown:
                    next_item["quota"] = max(0, int(next_item.get("quota") or 0) - 1)
                if not image_quota_unknown and next_item["quota"] == 0:
                    next_item["status"] = "限流"
                    next_item["restore_at"] = next_item.get("restore_at") or None
                elif next_item.get("status") == "限流":
                    next_item["status"] = "正常"
            else:
                next_item["fail"] = int(next_item.get("fail") or 0) + 1
                next_item["consecutive_fail"] = int(next_item.get("consecutive_fail") or 0) + 1
                threshold = config.auto_disable_consecutive_fail
                if threshold > 0 and next_item["consecutive_fail"] >= threshold and not next_item.get("disabled"):
                    others_available = any(
                        self._clean_token(item.get("access_token")) != access_token
                        and self._is_image_account_available(item)
                        for item in self._accounts
                    )
                    if others_available:
                        next_item["disabled"] = True
                        auto_disabled = True
                    else:
                        log_service.add(
                            LOG_TYPE_ACCOUNT,
                            "连续失败但保留最后可用账号",
                            {
                                "token": anonymize_token(access_token),
                                "consecutive_fail": next_item.get("consecutive_fail"),
                                "threshold": threshold,
                            },
                        )
            account = self._normalize_account(next_item)
            if account is None:
                return None
            self._accounts[index] = account
            self._save_accounts()
            if auto_disabled:
                log_service.add(LOG_TYPE_ACCOUNT, "连续失败自动禁用", {
                    "token": anonymize_token(access_token),
                    "consecutive_fail": account.get("consecutive_fail"),
                    "threshold": config.auto_disable_consecutive_fail,
                })
            result = dict(account)
            result["auto_disabled"] = auto_disabled
            return result
        return None

    def fetch_remote_info(self, access_token: str) -> dict[str, Any]:
        access_token = self._clean_token(access_token)
        if not access_token:
            raise ValueError("access_token is required")

        headers, impersonate = self._build_remote_headers(access_token)
        token_ref = anonymize_token(access_token)
        print(f"[account-refresh] start {token_ref}")
        session = Session(**proxy_settings.build_session_kwargs(impersonate=impersonate, verify=True))
        session.headers.update(headers)
        try:
            me_response = session.get(
                "https://chatgpt.com/backend-api/me",
                headers={
                    "x-openai-target-path": "/backend-api/me",
                    "x-openai-target-route": "/backend-api/me",
                },
                timeout=20,
            )
            init_response = session.post(
                "https://chatgpt.com/backend-api/conversation/init",
                json={
                    "gizmo_id": None,
                    "requested_default_model": None,
                    "conversation_id": None,
                    "timezone_offset_min": -480,
                },
                timeout=20,
            )

            if me_response.status_code != 200:
                raise RuntimeError(f"/backend-api/me failed: HTTP {me_response.status_code}")
            me_payload = me_response.json()

            if init_response.status_code != 200:
                raise RuntimeError(f"/backend-api/conversation/init failed: HTTP {init_response.status_code}")
            init_payload = init_response.json()

            limits_progress = init_payload.get("limits_progress")
            if not isinstance(limits_progress, list):
                limits_progress = []

            account_type = self._detect_account_type(access_token, me_payload, init_payload)
            quota, restore_at, image_quota_unknown = self._extract_quota_and_restore_at(limits_progress)
            status = "正常" if image_quota_unknown else ("限流" if quota == 0 else "正常")

            result = {
                "email": me_payload.get("email"),
                "user_id": me_payload.get("id"),
                "type": account_type,
                "quota": quota,
                "image_quota_unknown": image_quota_unknown,
                "limits_progress": limits_progress,
                "default_model_slug": init_payload.get("default_model_slug"),
                "restore_at": restore_at,
                "status": status,
            }
            print(
                "[account-refresh] ok",
                token_ref,
                f"quota={result.get('quota')}",
                f"restore_at={result.get('restore_at')}",
            )
            return result
        finally:
            session.close()

    def refresh_accounts(self, access_tokens: list[str]) -> dict[str, Any]:
        cleaned_tokens = self._clean_tokens(access_tokens)
        if not cleaned_tokens:
            return {"refreshed": 0, "errors": [], "items": self.list_accounts()}

        refreshed = 0
        errors: list[dict[str, str]] = []
        max_workers = min(10, len(cleaned_tokens))

        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            future_map = {executor.submit(self.fetch_remote_info, access_token): access_token for access_token in
                          cleaned_tokens}
            for future in as_completed(future_map):
                access_token = future_map[future]
                try:
                    remote_info = future.result()
                    if self.update_account(access_token, remote_info) is not None:
                        refreshed += 1
                except Exception as exc:
                    message = str(exc)
                    print(f"[account-refresh] fail {anonymize_token(access_token)} {message}")
                    is_401 = "HTTP 401" in message or " 401" in message or getattr(exc, "status_code", None) == 401
                    if is_401:
                        account = self.get_account(access_token)
                        if account and self._clean_token(account.get("refresh_token")):
                            print(f"[account-refresh] token={anonymize_token(access_token)} got 401, attempting oauth self-healing...")
                            try:
                                healed = self.refresh_account_oauth(access_token)
                            except Exception as heal_exc:
                                print(f"[account-refresh] oauth self-healing error: {heal_exc}")
                                healed = None
                            if healed:
                                print(f"[account-refresh] token={anonymize_token(access_token)} self-healed successfully")
                                refreshed += 1
                                continue
                        account = self.get_account(access_token)
                        if account and account.get("password") and account.get("totp_secret"):
                            print(f"[account-refresh] token={anonymize_token(access_token)} attempting protocol relogin self-healing...")
                            try:
                                healed = self.relogin_account_protocol(access_token)
                            except Exception as heal_exc:
                                print(f"[account-refresh] protocol self-healing error: {heal_exc}")
                                healed = None
                            if healed:
                                print(f"[account-refresh] token={anonymize_token(access_token)} self-healed via protocol successfully")
                                refreshed += 1
                                continue
                        if config.auto_remove_invalid_accounts and self.remove_token(access_token):
                            log_service.add(LOG_TYPE_ACCOUNT, "自动移除异常账号", {"source": "refresh_accounts", "token": anonymize_token(access_token)})
                        else:
                            self.update_account(access_token, {"status": "异常", "quota": 0})
                        message = "检测到封号"
                    errors.append({"access_token": access_token, "error": message})

        print(f"[account-refresh] done refreshed={refreshed} errors={len(errors)} workers={max_workers}")
        return {
            "refreshed": refreshed,
            "errors": errors,
            "items": self.list_accounts(),
        }


account_service = AccountService(config.get_storage_backend())
