import asyncio
import base64
import hashlib
import secrets
import urllib.parse
from typing import Any

from .core import LOGIN_CLIENT, LOGIN_SCOPE, resolve_tenant
from .transport import transport
from .vendor.entrance import MfaPrompt, PushEvent, Secret, login

REDIRECT_URI = "https://login.microsoftonline.com/common/oauth2/nativeclient"


def token_url(tenant: str) -> str:
    return f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"


class TerminalMfa(MfaPrompt):
    def __init__(self, preferred: str = "auto") -> None:
        self.preferred = preferred

    def choose(self, methods: list[str]) -> str:
        if self.preferred != "auto":
            if self.preferred not in methods:
                raise RuntimeError(f"MFA method {self.preferred} is unavailable")
            return self.preferred
        return "push" if "push" in methods else methods[0]

    def otp(self, attempt: int) -> str:
        from getpass import getpass

        return getpass(f"authenticator code ({attempt}/3): ").strip()

    def on_push(self, event: PushEvent) -> None:
        if event.state in ("number_matching", "pending", "approved", "denied", "timed_out"):
            print(event.message)


def pkce() -> tuple[str, str]:
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode()
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()
    ).rstrip(b"=").decode()
    return verifier, challenge


def authorize_url(challenge: str, tenant: str) -> str:
    query = urllib.parse.urlencode({
        "client_id": LOGIN_CLIENT,
        "response_type": "code",
        "redirect_uri": REDIRECT_URI,
        "response_mode": "query",
        "scope": LOGIN_SCOPE,
        "state": secrets.token_urlsafe(16),
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    })
    return f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/authorize?{query}"


async def exchange_code(code: str, verifier: str, tenant: str) -> dict[str, Any]:
    body = urllib.parse.urlencode({
        "grant_type": "authorization_code",
        "code": code,
        "client_id": LOGIN_CLIENT,
        "redirect_uri": REDIRECT_URI,
        "code_verifier": verifier,
        "scope": LOGIN_SCOPE,
    }).encode()
    response = await transport().request(
        "POST",
        token_url(tenant),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        content=body,
    )
    try:
        parsed = response.json()
    except ValueError as error:
        raise RuntimeError(f"token endpoint returned HTTP {response.status_code}") from error
    if not isinstance(parsed, dict):
        raise TypeError(f"token endpoint returned an unexpected shape {response.status_code}")
    if not parsed.get("access_token"):
        raise RuntimeError(f"token exchange failed: {str(parsed.get('error_description'))[:200]}")
    if not parsed.get("refresh_token"):
        raise RuntimeError("token exchange returned no refresh token")
    return parsed


async def password_login(username: str, password: str, mfa: str = "auto",
                         tenant: str | None = None) -> dict[str, Any]:
    domain = username.rsplit("@", 1)[1] if "@" in username else ""
    resolved = await resolve_tenant(tenant or domain or None)
    verifier, challenge = pkce()
    result = await asyncio.to_thread(
        login,
        authorize_url(challenge, resolved),
        username=username,
        password=Secret(password),
        code_verifier=verifier,
        redirect_uri=REDIRECT_URI,
        cookies=None,
        interactive=False,
        mfa=TerminalMfa(mfa),
    )
    code = result.get("code")
    if not isinstance(code, str) or not code:
        raise RuntimeError("Microsoft sign-in returned no authorization code")
    return await exchange_code(code, verifier, resolved)
