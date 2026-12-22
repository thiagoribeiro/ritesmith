"""Server-issued approval tokens for executions that the PolicyEngine gates.

A token is an HMAC-SHA256 of "<artifact_id>:<version>" under a server secret,
with a purpose prefix that keeps it distinct from other signed values (such as
external MCP grants). It approves exactly one artifact version and cannot be made
up by a caller. Tokens are internal: /trama/execute issues them for the helpers of a
plan whose approval gate RiteSmith confirmed (core/approval_gate.py).
"""

import functools
import hashlib
import hmac
import logging
import secrets

from ritesmith.config import Settings

log = logging.getLogger(__name__)


@functools.cache
def _ephemeral_secret() -> str:
    log.warning(
        "no RITESMITH_APPROVAL_SECRET / API token / Trama token configured: approval tokens "
        "use a per-process secret and stop working after a restart"
    )
    return secrets.token_hex(32)


def _secret(settings: Settings) -> bytes:
    secret = settings.approval_secret or settings.api_token or settings.trama_token
    return (secret or _ephemeral_secret()).encode()


def _sign(settings: Settings, purpose: str, message: str) -> str:
    # The purpose prefix separates token kinds signed with the same secret, so a
    # value signed for one use can never verify as another.
    payload = f"{purpose}\x00{message}".encode()
    return hmac.new(_secret(settings), payload, hashlib.sha256).hexdigest()


def issue_approval_token(settings: Settings, artifact_id: str, version: int) -> str:
    return _sign(settings, "artifact-approval/v1", f"{artifact_id}:{version}")


def verify_approval_token(
    settings: Settings, artifact_id: str, version: int, token: str | None
) -> bool:
    if not token:
        return False
    return hmac.compare_digest(issue_approval_token(settings, artifact_id, version), token)


def issue_grant_token(settings: Settings, scope: str) -> str:
    """Signed external-MCP execution grant (see runtime/external_mcp_policy.py)."""
    return _sign(settings, "external-mcp-grant/v1", scope)


def verify_grant_token(settings: Settings, scope: str, token: str | None) -> bool:
    if not token:
        return False
    return hmac.compare_digest(issue_grant_token(settings, scope), token)
