"""OpenAI/ChatGPT protocol login engine with TOTP MFA, Sentinel PoW, and OAuth token exchange.

Supports:
- RFC 6238 TOTP generation using only Python standard library.
- OpenAI Sentinel Proof-of-Work and Node.js Sentinel VM integration with graceful fallback.
- Full auth.openai.com login state machine targeting the ChatGPT web client to mint
  access_token and session tokens.
"""
from __future__ import annotations

import atexit
import base64
from collections import deque
from dataclasses import dataclass
from datetime import datetime
import hashlib
import hmac
import http.client
import json
import logging
import os
from pathlib import Path
import queue
import random
import re
import secrets
import shutil
import struct
import subprocess
import threading
import time
from typing import Any, Optional
from urllib.parse import parse_qs, urlencode, urljoin, urlparse
import uuid

from curl_cffi import requests as cffi_requests

logger = logging.getLogger(__name__)

# ============================================================================
# Constants & Configuration
# ============================================================================

OPENAI_AUTH = os.environ.get("OPENAI_AUTH_BASE_URL", "https://auth.openai.com").rstrip("/")
CHATGPT_APP = os.environ.get("CHATGPT_APP_URL", "https://chatgpt.com").rstrip("/")
SENTINEL_BASE = os.environ.get("SENTINEL_BASE_URL", "https://sentinel.openai.com").rstrip("/")
SENTINEL_REQ_URL = f"{SENTINEL_BASE}/backend-api/sentinel/req"
SENTINEL_SDK_VERSION = os.environ.get("SENTINEL_SDK_VERSION", "20260219f9f6")
SENTINEL_SDK_URL = f"{SENTINEL_BASE}/sentinel/{SENTINEL_SDK_VERSION}/sdk.js"
SENTINEL_FRAME_URL = f"{SENTINEL_BASE}/backend-api/sentinel/frame.html?sv={SENTINEL_SDK_VERSION}"

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)

BAN_ERROR_CODES = {
    "account_deactivated",
    "account_suspended",
    "account_banned",
    "user_banned",
    "user_deactivated",
}

BAN_TEXT_PATTERNS = [
    re.compile(r"your account has been (?:blocked|deactivated|suspended|banned)", re.IGNORECASE),
    re.compile(r"account is not active", re.IGNORECASE),
    re.compile(r"has been closed", re.IGNORECASE),
]


# ============================================================================
# TOTP MFA Generator (RFC 6238 Standard Library Implementation)
# ============================================================================

def calculate_totp(
    secret: str,
    interval: int = 30,
    digits: int = 6,
    for_time: float | None = None,
) -> str:
    """Generate a standard RFC 6238 TOTP code using only Python standard library.

    Args:
        secret: Base32 encoded secret key (e.g. from 2FA authenticator app).
        interval: Time step in seconds (default: 30).
        digits: Code length (default: 6).
        for_time: Unix timestamp (default: current time).

    Returns:
        Formatted numeric TOTP string (e.g. "123456").
    """
    clean_secret = re.sub(r"\s+", "", str(secret or "")).upper()
    if not clean_secret:
        raise ValueError("TOTP secret cannot be empty")

    padding = "=" * ((8 - len(clean_secret) % 8) % 8)
    try:
        key = base64.b32decode(clean_secret + padding, casefold=True)
    except Exception as exc:
        raise ValueError(f"Invalid base32 secret for TOTP: {exc}") from exc

    current_ts = time.time() if for_time is None else float(for_time)
    counter = int(current_ts // interval)
    counter_bytes = struct.pack(">Q", counter)

    hmac_hash = hmac.new(key, counter_bytes, hashlib.sha1).digest()
    offset = hmac_hash[-1] & 0x0F
    code_int = (
        struct.unpack(">I", hmac_hash[offset : offset + 4])[0] & 0x7FFFFFFF
    )
    code = code_int % (10**digits)
    return str(code).zfill(digits)


# ============================================================================
# Ban Detection Utilities
# ============================================================================

def check_explicit_ban(data_or_text: Any) -> tuple[bool, str]:
    """Inspect an API response or error string for explicit OpenAI ban markers."""
    if isinstance(data_or_text, dict):
        error_container = data_or_text.get("error")
        if isinstance(error_container, dict):
            code = str(error_container.get("code") or "").lower()
            if code in BAN_ERROR_CODES:
                return True, code
            msg = str(error_container.get("message") or "")
            for pat in BAN_TEXT_PATTERNS:
                if pat.search(msg):
                    return True, code or "text_match"

        code = str(data_or_text.get("code") or "").lower()
        if code in BAN_ERROR_CODES:
            return True, code
        msg = str(data_or_text.get("message") or "")
        for pat in BAN_TEXT_PATTERNS:
            if pat.search(msg):
                return True, code or "text_match"

    text = str(data_or_text or "")
    for pat in BAN_TEXT_PATTERNS:
        if pat.search(text):
            return True, "text_match"
    return False, ""


def _extract_error(response: Any, payload: dict[str, Any] | None = None) -> str:
    data = payload if isinstance(payload, dict) else {}
    err = data.get("error")
    if isinstance(err, dict):
        msg = str(err.get("message") or "").strip()
        code = str(err.get("code") or "").strip()
        if msg and code:
            return f"[{code}] {msg}"
        if msg:
            return msg
        if code:
            return code
    elif isinstance(err, str) and err:
        return err

    detail = data.get("detail")
    if isinstance(detail, dict):
        msg = str(detail.get("message") or "").strip()
        if msg:
            return msg
    elif isinstance(detail, str) and detail:
        return detail

    msg = str(data.get("message") or "").strip()
    if msg:
        return msg

    text = str(getattr(response, "text", "") or "").strip()
    if text:
        return text[:300]
    status = int(getattr(response, "status_code", 0) or 0)
    return f"HTTP {status}"


def _pick_totp_factor_id(payload: Any) -> str:
    """Extract TOTP MFA factor ID from various OpenAI auth challenge payloads."""
    if not isinstance(payload, dict):
        return ""

    page = payload.get("page") if isinstance(payload.get("page"), dict) else {}
    page_payload = page.get("payload") if isinstance(page.get("payload"), dict) else {}
    if page_payload.get("factor_id"):
        return str(page_payload["factor_id"])
    factors = page_payload.get("factors") or []
    for f in factors:
        if isinstance(f, dict) and (f.get("factor_type") == "totp" or f.get("type") == "totp") and f.get("id"):
            return str(f["id"])

    for f in payload.get("factors") or []:
        if isinstance(f, dict) and (f.get("factor_type") == "totp" or f.get("type") == "totp") and f.get("id"):
            return str(f["id"])

    sess = payload.get("oai-client-auth-session")
    if isinstance(sess, dict):
        mfa_factors = sess.get("mfa_challenge_factors") or sess.get("mfa_factors") or []
        for f in mfa_factors:
            if isinstance(f, dict) and (f.get("factor_type") == "totp" or f.get("type") == "totp" or not f.get("type")) and f.get("id"):
                return str(f["id"])

    continue_url = str(
        payload.get("continue_url")
        or page.get("continue_url")
        or payload.get("url")
        or ""
    )
    match = re.search(r"/mfa-challenge/([a-zA-Z0-9_\-]+)", continue_url)
    if match:
        return match.group(1)
    return ""


# ============================================================================
# Sentinel Token & Proof-of-Work Generator
# ============================================================================

class SentinelTokenGenerator:
    """Generates requirements and proofofwork tokens for OpenAI Sentinel endpoints."""

    def __init__(self, user_agent: str = DEFAULT_UA):
        self.user_agent = user_agent

    @staticmethod
    def _fnv1a_32(text: str) -> int:
        h = 0x811C9DC5
        for b in text.encode("utf-8"):
            h = ((h ^ b) * 0x01000193) & 0xFFFFFFFF
        return h

    def requirements(self) -> str:
        screen_val = 1920 * 1080 + 24
        ts = int(time.time() * 1000)
        nav_props = [
            self.user_agent,
            "en-US",
            "en-US,en",
            screen_val,
            8,
            8,
            ts,
        ]
        serialized = json.dumps(nav_props, separators=(",", ":"))
        h_val = self._fnv1a_32(serialized)
        packed = [serialized, h_val, 1, 0]
        encoded = base64.b64encode(json.dumps(packed, separators=(",", ":")).encode("utf-8")).decode("ascii")
        return f"gAAAAAB{encoded}"

    def enforcement(self, seed: str, difficulty: str) -> str:
        diff = int(difficulty, 16) if isinstance(difficulty, str) and difficulty else 0
        diff = max(diff, 1)
        nonce = 0
        while True:
            candidate = f"{seed}{nonce}"
            h = hashlib.sha3_512(candidate.encode("utf-8")).digest()
            val = int.from_bytes(h[:4], "big")
            if val % diff == 0:
                break
            nonce += 1
            if nonce > 2000000:
                break
        res = [nonce, seed]
        encoded = base64.b64encode(json.dumps(res, separators=(",", ":")).encode("utf-8")).decode("ascii")
        return f"gAAAAAB{encoded}"


# ============================================================================
# Node.js Sentinel VM Worker
# ============================================================================

_RUNTIME_DIR = Path(__file__).with_name("sentinel_vm")


class SentinelVMError(RuntimeError):
    pass


class _NodeSentinelWorker:
    """Lightweight persistent worker that executes the Sentinel V8 server script."""

    def __init__(self, timeout: float = 20.0):
        self.timeout = timeout
        self._process: subprocess.Popen | None = None
        self._port: int = 0
        self._lifecycle_lock = threading.Lock()
        self._stderr: deque[str] = deque(maxlen=20)

    def _read_stderr(self, proc: subprocess.Popen) -> None:
        if not proc.stderr:
            return
        for raw in proc.stderr:
            line = raw.decode("utf-8", errors="replace").strip()
            if line:
                self._stderr.append(line)

    def _start(self) -> None:
        server_script = _RUNTIME_DIR / "sentinel-server.js"
        if not server_script.is_file():
            raise SentinelVMError(f"Sentinel server script missing: {server_script}")

        node_bin = shutil.which("node") or "node"
        try:
            process = subprocess.Popen(
                [node_bin, str(server_script.resolve()), "--port", "0"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=str(_RUNTIME_DIR.resolve()),
            )
        except OSError as exc:
            raise SentinelVMError(f"Failed to spawn Node.js runtime ({node_bin}): {exc}") from exc

        self._process = process
        threading.Thread(
            target=self._read_stderr,
            args=(process,),
            daemon=True,
            name="sentinel-worker-stderr",
        ).start()

        ready_q: queue.Queue[str] = queue.Queue(maxsize=1)

        def _read_ready() -> None:
            line = process.stdout.readline() if process.stdout else ""
            ready_q.put(line)

        threading.Thread(target=_read_ready, daemon=True).start()
        try:
            line = ready_q.get(timeout=min(self.timeout, 15.0))
            payload = json.loads(line)
            port = int(payload.get("port") or 0)
            if not payload.get("ready") or port <= 0:
                raise ValueError("Invalid ready response from server")
            self._port = port
        except Exception as exc:
            detail = "; ".join(self._stderr) or "no ready response"
            self._stop()
            raise SentinelVMError(f"Sentinel V8 server failed to start: {detail}") from exc

    def _stop(self) -> None:
        process = self._process
        self._process = None
        self._port = 0
        if process is None:
            return
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2)
        for stream in (process.stdin, process.stdout, process.stderr):
            try:
                if stream:
                    stream.close()
            except OSError:
                pass

    def close(self) -> None:
        with self._lifecycle_lock:
            self._stop()

    def _ensure_started(self) -> None:
        if self._process is not None and self._process.poll() is None and self._port:
            return
        with self._lifecycle_lock:
            if self._process is not None and self._process.poll() is None and self._port:
                return
            self._stop()
            self._start()

    def execute(self, **payload: Any) -> dict[str, Any]:
        self._ensure_started()
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        conn = http.client.HTTPConnection("127.0.0.1", self._port, timeout=self.timeout)
        try:
            conn.request(
                "POST",
                "/token",
                body=body,
                headers={
                    "content-type": "application/json",
                    "content-length": str(len(body)),
                },
            )
            response = conn.getresponse()
            raw = response.read().decode("utf-8", errors="replace")
            data = json.loads(raw)
            if response.status >= 400 or not data.get("ok"):
                raise SentinelVMError(str(data.get("error") or f"Sentinel V8 HTTP {response.status}"))
            token_text = str(data.get("token") or "")
            token = json.loads(token_text)
            if not isinstance(token, dict):
                raise SentinelVMError("Sentinel V8 server returned invalid token JSON")
            return token
        except (OSError, http.client.HTTPException, json.JSONDecodeError) as exc:
            detail = "; ".join(self._stderr) or str(exc)
            raise SentinelVMError(f"Sentinel V8 worker request failed: {detail}") from exc
        finally:
            conn.close()


_global_worker_lock = threading.Lock()
_global_worker: _NodeSentinelWorker | None = None


def get_sentinel_worker() -> _NodeSentinelWorker:
    global _global_worker
    with _global_worker_lock:
        if _global_worker is None:
            _global_worker = _NodeSentinelWorker()
        return _global_worker


def close_sentinel_worker() -> None:
    global _global_worker
    with _global_worker_lock:
        worker = _global_worker
        _global_worker = None
    if worker is not None:
        worker.close()


atexit.register(close_sentinel_worker)


class OpenAISentinelClient:
    """Client for acquiring Sentinel challenges and constructing sentinel token headers."""

    def __init__(self, session: Any, user_agent: str = DEFAULT_UA):
        self.session = session
        self.user_agent = user_agent
        self.generator = SentinelTokenGenerator(user_agent)

    def build_headers(self, device_id: str, flow: str) -> dict[str, str]:
        proof = self.generator.requirements()
        try:
            req_resp = self.session.post(
                SENTINEL_REQ_URL,
                data=json.dumps({"p": proof, "id": device_id, "flow": flow}),
                headers={
                    "accept": "*/*",
                    "content-type": "text/plain;charset=UTF-8",
                    "origin": SENTINEL_BASE,
                    "referer": SENTINEL_FRAME_URL,
                },
                timeout=15,
            )
            chat_req = req_resp.json() if req_resp.status_code == 200 else {}
        except Exception as exc:
            logger.warning("Sentinel req endpoint request failed: %s", exc)
            chat_req = {}

        challenge = str(chat_req.get("token") or "")
        pow_info = chat_req.get("proofofwork") or {}
        if pow_info.get("required") and pow_info.get("seed"):
            enforcement = self.generator.enforcement(
                str(pow_info.get("seed") or ""),
                str(pow_info.get("difficulty") or "0"),
            )
        else:
            enforcement = proof

        turnstile = chat_req.get("turnstile") or {}
        observer = chat_req.get("so") or {}
        vm: dict = {"t": "", "so": ""}

        if (
            turnstile.get("dx")
            or observer.get("collector_dx")
            or observer.get("snapshot_dx")
        ):
            try:
                worker = get_sentinel_worker()
                sdk_file = _RUNTIME_DIR / "sdk.js"
                vm_challenge = dict(chat_req)
                vm_challenge["_python_proof"] = proof
                vm = worker.execute(
                    challenge=vm_challenge,
                    sdk=str(sdk_file.resolve()) if sdk_file.is_file() else "",
                    script_src=SENTINEL_SDK_URL,
                    user_agent=self.user_agent,
                    flow=flow,
                    device_id=device_id,
                    page_url=f"{OPENAI_AUTH}/about-you",
                    width=1920,
                    height=1080,
                    cores=8,
                    language="en-US",
                    languages="en-US,en",
                    no_cookie=True,
                )
            except SentinelVMError as exc:
                logger.warning("Sentinel VM execution unavailable/failed, gracefully degrading: %s", exc)
            except Exception as exc:
                logger.warning("Unexpected Sentinel VM error, gracefully degrading: %s", exc)

        so_val = str(vm.get("so") or "")
        token = {
            "p": str(vm.get("p") or enforcement),
            "t": str(vm.get("t") or ""),
            "c": challenge,
            "id": device_id,
            "flow": flow,
        }
        headers = {
            "openai-sentinel-token": json.dumps(token, separators=(",", ":"))
        }
        if so_val:
            headers["openai-sentinel-so-token"] = json.dumps(
                {
                    "so": so_val,
                    "c": challenge,
                    "id": device_id,
                    "flow": flow,
                },
                separators=(",", ":"),
            )
        return headers


# ============================================================================
# Main Protocol Login Entrypoint
# ============================================================================

def login_with_password_and_totp(
    email: str,
    password: str,
    totp_secret: str,
    proxy: str | None = None,
) -> dict[str, Any]:
    """Execute a pure protocol login via the proven ChatGPT Web flow.

    Flow:
      1) Access https://chatgpt.com, obtain device_id and session context.
      2) Fetch CSRF token from /api/auth/csrf.
      3) Post /api/auth/signin/openai to bootstrap authorize transaction.
      4) Submit email on auth.openai.com (/api/accounts/authorize/continue).
      5) Submit password (/api/accounts/password/verify).
      6) If MFA challenged, calculate TOTP token and submit (/api/accounts/mfa/verify).
      7) Follow redirect chain back to https://chatgpt.com/api/auth/callback/openai.
      8) Retrieve full ChatGPT Web accessToken from /api/auth/session.

    Returns:
        On success:
            {"ok": True, "tokens": {"access_token": "...", "refresh_token": "..."}}
        On failure:
            {"ok": False, "message": "...", "is_banned": bool}
    """
    email_clean = str(email or "").strip()
    pwd_clean = str(password or "").strip()
    totp_clean = str(totp_secret or "").strip()

    if not email_clean or not pwd_clean:
        return {
            "ok": False,
            "message": "Email and password cannot be empty",
            "is_banned": False,
        }

    if not totp_clean:
        return {
            "ok": False,
            "message": "TOTP secret cannot be empty",
            "is_banned": False,
        }

    impersonate_profile = os.environ.get("PROTOCOL_CHROME_IMPERSONATE", "chrome150")
    session = cffi_requests.Session(impersonate=impersonate_profile)
    if proxy:
        session.proxies = {"http": proxy, "https": proxy}

    sentinel_client = OpenAISentinelClient(session, DEFAULT_UA)

    try:
        # Step 1: Initial ChatGPT Web entry
        r_entry = session.get(CHATGPT_APP, allow_redirects=True, timeout=20)
        is_banned, ban_code = check_explicit_ban(r_entry.text)
        if is_banned:
            return {"ok": False, "message": f"Account is banned: {ban_code}", "is_banned": True}

        device_id = str(session.cookies.get("oai-did") or "").strip() or uuid.uuid4().hex

        # Step 2: Fetch CSRF
        r_csrf = session.get(f"{CHATGPT_APP}/api/auth/csrf", timeout=20)
        try:
            csrf_payload = r_csrf.json()
        except Exception:
            csrf_payload = {}
        csrf_token = str(csrf_payload.get("csrfToken") or "").strip()
        if r_csrf.status_code != 200 or not csrf_token:
            return {
                "ok": False,
                "message": f"Failed to acquire CSRF token (HTTP {r_csrf.status_code}): {_extract_error(r_csrf, csrf_payload)}",
                "is_banned": False,
            }

        # Step 3: Sign-in redirect bootstrap
        query = urlencode({
            "prompt": "login",
            "ext-oai-did": device_id,
            "screen_hint": "login",
            "login_hint": email_clean,
        })
        r_signin = session.post(
            f"{CHATGPT_APP}/api/auth/signin/openai?{query}",
            data={"callbackUrl": f"{CHATGPT_APP}/", "csrfToken": csrf_token, "json": "true"},
            headers={
                "accept": "application/json",
                "content-type": "application/x-www-form-urlencoded",
                "origin": CHATGPT_APP,
                "referer": f"{CHATGPT_APP}/",
            },
            allow_redirects=False,
            timeout=20,
        )
        try:
            signin_payload = r_signin.json()
        except Exception:
            signin_payload = {}
        loc = str(signin_payload.get("url") or r_signin.headers.get("location") or "").strip()
        if not loc:
            return {
                "ok": False,
                "message": f"Failed to initiate signin (HTTP {r_signin.status_code}): {_extract_error(r_signin, signin_payload)}",
                "is_banned": False,
            }

        # Follow to auth.openai.com
        r_auth = session.get(loc, allow_redirects=False, timeout=20)
        auth_loc = str(r_auth.headers.get("location") or loc).strip()

        # Step 4: Submit Email
        email_headers = {
            "accept": "application/json",
            "content-type": "application/json",
            "origin": OPENAI_AUTH,
            "referer": f"{OPENAI_AUTH}/email-verification",
            "oai-device-id": device_id,
        }
        try:
            email_headers.update(sentinel_client.build_headers(device_id, "authorize_continue"))
        except Exception:
            pass

        r_email = session.post(
            f"{OPENAI_AUTH}/api/accounts/authorize/continue",
            json={"username": {"value": email_clean, "kind": "email"}, "screen_hint": "login"},
            headers=email_headers,
            timeout=20,
        )
        try:
            email_payload = r_email.json()
        except Exception:
            email_payload = {}

        is_banned, ban_code = check_explicit_ban(email_payload or r_email.text)
        if is_banned:
            return {"ok": False, "message": f"Account is banned: {ban_code}", "is_banned": True}

        if r_email.status_code >= 400 or (isinstance(email_payload, dict) and email_payload.get("error")):
            return {
                "ok": False,
                "message": f"OpenAI login email failed: {_extract_error(r_email, email_payload)}",
                "is_banned": False,
            }

        # Step 5: Submit Password
        pwd_headers = {
            "accept": "application/json",
            "content-type": "application/json",
            "origin": OPENAI_AUTH,
            "referer": f"{OPENAI_AUTH}/log-in/password",
            "oai-device-id": device_id,
        }
        try:
            pwd_headers.update(sentinel_client.build_headers(device_id, "password_verify"))
        except Exception:
            pass

        r_pwd = session.post(
            f"{OPENAI_AUTH}/api/accounts/password/verify",
            json={"password": pwd_clean},
            headers=pwd_headers,
            allow_redirects=False,
            timeout=20,
        )
        try:
            pwd_payload = r_pwd.json()
        except Exception:
            pwd_payload = {}

        is_banned, ban_code = check_explicit_ban(pwd_payload or r_pwd.text)
        if is_banned:
            return {"ok": False, "message": f"Account is banned: {ban_code}", "is_banned": True}

        if r_pwd.status_code >= 400 or (isinstance(pwd_payload, dict) and pwd_payload.get("error")):
            return {
                "ok": False,
                "message": f"Password verification failed: {_extract_error(r_pwd, pwd_payload)}",
                "is_banned": False,
            }

        continue_url = str(
            pwd_payload.get("continue_url")
            or r_pwd.headers.get("location")
            or ""
        ).strip()

        # Step 6: TOTP MFA Verification (if challenged)
        page_type = str(
            (pwd_payload.get("page") or {}).get("type")
            if isinstance(pwd_payload.get("page"), dict)
            else pwd_payload.get("page_type") or ""
        ).lower()

        needs_mfa = (
            page_type in {"mfa_challenge", "totp", "mfa"}
            or "/mfa-challenge" in continue_url
            or "/mfa" in continue_url
        )

        if needs_mfa:
            factor_id = _pick_totp_factor_id(pwd_payload)
            totp_code = calculate_totp(totp_clean)

            mfa_headers = {
                "accept": "application/json",
                "content-type": "application/json",
                "origin": OPENAI_AUTH,
                "referer": continue_url or f"{OPENAI_AUTH}/mfa-challenge",
                "oai-device-id": device_id,
            }
            mfa_body: dict[str, Any] = {
                "type": "totp",
                "code": totp_code,
            }
            if factor_id:
                mfa_body["id"] = factor_id

            r_mfa = session.post(
                f"{OPENAI_AUTH}/api/accounts/mfa/verify",
                json=mfa_body,
                headers=mfa_headers,
                allow_redirects=False,
                timeout=20,
            )
            try:
                mfa_payload = r_mfa.json()
            except Exception:
                mfa_payload = {}

            is_banned, ban_code = check_explicit_ban(mfa_payload or r_mfa.text)
            if is_banned:
                return {"ok": False, "message": f"Account is banned: {ban_code}", "is_banned": True}

            if r_mfa.status_code >= 400 or (isinstance(mfa_payload, dict) and mfa_payload.get("error")):
                return {
                    "ok": False,
                    "message": f"TOTP verification failed: {_extract_error(r_mfa, mfa_payload)}",
                    "is_banned": False,
                }

            continue_url = str(
                mfa_payload.get("continue_url")
                or r_mfa.headers.get("location")
                or ""
            ).strip()

        # Step 7: Follow redirects back to chatgpt.com
        curr_url = continue_url
        for _ in range(10):
            if not curr_url:
                break
            r_step = session.get(curr_url, allow_redirects=False, timeout=20)
            curr_url = str(r_step.headers.get("location") or "").strip()

        # Step 8: Get ChatGPT session and token
        r_session = session.get(f"{CHATGPT_APP}/api/auth/session", timeout=20)
        try:
            session_data = r_session.json()
        except Exception:
            session_data = {}

        is_banned, ban_code = check_explicit_ban(session_data or r_session.text)
        if is_banned:
            return {"ok": False, "message": f"Account is banned: {ban_code}", "is_banned": True}

        access_token = str(session_data.get("accessToken") or "").strip()
        if not access_token:
            return {
                "ok": False,
                "message": f"Session retrieval failed: {_extract_error(r_session, session_data)}",
                "is_banned": False,
            }

        return {
            "ok": True,
            "tokens": {
                "access_token": access_token,
                "refresh_token": "",
            },
        }

    except Exception as exc:
        is_ban, ban_code = check_explicit_ban(str(exc))
        if is_ban:
            return {"ok": False, "message": f"Account is banned: {ban_code}", "is_banned": True}
        return {"ok": False, "message": f"Protocol login error: {exc}", "is_banned": False}
    finally:
        session.close()
