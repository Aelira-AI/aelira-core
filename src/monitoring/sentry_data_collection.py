"""Canonical Sentry 3.x data-collection posture shared by every init site.

sentry-sdk 3.0 removed ``send_default_pii`` and replaced it with the
``data_collection`` option, whose defaults are MORE permissive than the
old ``send_default_pii=False`` (user_info, http_bodies, database_query_data
and queues all collect by default). Product posture: never rely on any
SDK-version default — pin the collection map explicitly at every
``sentry_sdk.init`` call.

Verified against sentry-sdk==3.0.0: every key below is accepted with no
warning. ``http_headers.response`` is deliberately absent — the 3.0.0
option surface (``HttpHeadersCollectionUserOptions``) exposes only
``request`` and silently drops anything else.

See https://docs.sentry.io/platforms/python/migration/2.x-to-3.x

Do not mutate this mapping in place; the SDK only reads it.
"""

from __future__ import annotations

from typing import Any

# Deny terms for key/value collections: request-metadata headers and
# identifiers that can carry a client IP address or user identity.
_PII_DENY_TERMS = ["forwarded", "-ip", "remote-", "via", "-user"]

PII_SAFE_DATA_COLLECTION: dict[str, Any] = {
    # No user identity attached to events.
    "user_info": False,
    # Opt out of every HTTP body category (the 3.x default collects them all).
    "http_bodies": [],
    "graphql": {"document": False, "variables": False},
    "gen_ai": {"inputs": False, "outputs": False},
    "mcp": {"inputs": False, "outputs": False},
    # Keep SQL statements and queue payloads out of spans and events.
    "database_query_data": False,
    "queues": False,
    # Only built-in sensitive-name terms are filtered from frame variables.
    "stack_frame_variables": {"mode": "denylist"},
    "http_headers": {
        "request": {"mode": "denylist", "terms": list(_PII_DENY_TERMS)},
    },
    "cookies": {"mode": "denylist", "terms": list(_PII_DENY_TERMS)},
    "url_query_params": {"mode": "denylist", "terms": list(_PII_DENY_TERMS)},
}
