import hashlib
import hmac
import logging
import re
import threading
import time
from collections import deque

import requests

from odoo import api, models
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)

BASE_URL = "https://api.printkk.com"
TIMEOUT = 30  # seconds
RATE_WINDOW = 60.0  # PrintKK: 60 calls per minute per endpoint, HTTP 429 above that
RATE_LIMIT = 50  # what this client allows itself per endpoint and window, leaving room for other clients of the key
RETRY_AFTER_DEFAULT = 20  # seconds waited after a 429 without a Retry-After header (scheduled action only)
RETRY_AFTER_MAX = 60

# endpoint -> times of this process's recent calls. Per worker process: several workers each count for themselves.
_CALLS = {}
_CALLS_LOCK = threading.Lock()


class PrintKKError(UserError):
    """An HTTP, transport or business failure talking to PrintKK.

    `status` is the HTTP status (0 when no answer arrived, 429 also for this client's own rate limit),
    `code` the `code` field of PrintKK's answer when there was one."""

    def __init__(self, message, status=0, code=None):
        super().__init__(message)
        self.status = status
        self.code = code


def serialize_value(value):
    """A value the way PrintKK's verifier writes it before signing: Java's List/Map toString, not JSON."""
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(serialize_value(item) for item in value) + "]"
    if isinstance(value, dict):
        return "{" + ", ".join("%s=%s" % (key, serialize_value(item)) for key, item in value.items()) + "}"
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def normalize_params(params):
    """Top-level request parameters as signed strings: no signature, no file, no null or empty value."""
    return {
        key: serialize_value(value)
        for key, value in params.items()
        if key not in ("signature", "file") and value is not None and value != "" and value != "null"
    }


def sign_string(method, path, params):
    """<METHOD>\\n<PATH>\\n<name=value pairs sorted by name, joined with &> (api-docs.printkk.com, Signature)."""
    normalized = normalize_params(params)
    parts = [method.upper(), path]
    pairs = "&".join("%s=%s" % (key, normalized[key]) for key in sorted(normalized))
    if pairs:  # never a trailing line feed
        parts.append(pairs)
    return "\n".join(parts)


def sign(secret, method, path, params):
    """Lowercase hex HMAC-SHA256 of the string to sign, keyed with the API secret."""
    return hmac.new(secret.encode("utf-8"), sign_string(method, path, params).encode("utf-8"), hashlib.sha256).hexdigest()


def clean(value):
    """Drop null and empty members at every depth. Nested values are signed as written (an empty member would
    become `name=` or `name=None` in the signed text), so they are left out of both the body and the signature."""
    if isinstance(value, dict):
        return {key: clean(item) for key, item in value.items() if item is not None and item != ""}
    if isinstance(value, (list, tuple)):
        return [clean(item) for item in value if item is not None and item != ""]
    return value


def endpoint_key(method, path):
    """One rate-limit bucket per endpoint: numeric path members (order IDs) do not make a new endpoint."""
    return "%s %s" % (method.upper(), re.sub(r"/\d+(?=/|$)", "/{id}", path))


class PrintKKApi(models.AbstractModel):
    _name = "printkk.connector.api"
    _description = "PrintKK REST API client"

    @api.model
    def _param(self, key, default=""):
        return self.env["ir.config_parameter"].sudo().get_param("printkk_connector." + key) or default

    @api.model
    def _throttle(self, key):
        """Keep this process under the per-endpoint limit. The scheduled action (context printkk_wait) waits for
        a free slot; an interactive call fails at once instead of holding the user's request for a minute."""
        limit = max(int(self._param("rate_limit", str(RATE_LIMIT))), 1)
        while True:
            with _CALLS_LOCK:
                calls = _CALLS.setdefault(key, deque())
                now = time.monotonic()
                while calls and now - calls[0] >= RATE_WINDOW:
                    calls.popleft()
                if len(calls) < limit:
                    calls.append(now)
                    return
                wait = RATE_WINDOW - (now - calls[0])
            if not self.env.context.get("printkk_wait"):
                raise PrintKKError(
                    "PrintKK allows 60 calls a minute per endpoint and %s is at its limit; try again in %d seconds."
                    % (key, int(wait) + 1), status=429)
            time.sleep(wait)

    @api.model
    def _request(self, method, path, payload=None, params=None):
        """Signed call. `params` are query parameters of a GET, `payload` the JSON body of anything else.
        Returns the `data` member of PrintKK's answer. Raises PrintKKError."""
        api_key, secret = self._param("api_key"), self._param("api_secret")
        if not api_key or not secret:
            raise PrintKKError(
                "PrintKK is not configured: system parameters printkk_connector.api_key and printkk_connector.api_secret.")
        method = method.upper()
        url = self._param("base_url", BASE_URL).rstrip("/") + path
        window = str(min(int(self._param("recv_window", "5000")), 60000))
        fields = clean(dict((params if method == "GET" else payload) or {}))
        key = endpoint_key(method, path)
        for attempt in (1, 2):
            self._throttle(key)
            # signed afresh on every attempt: the timestamp must be inside recvWindow when PrintKK reads it
            signed = dict(fields, timestamp=str(int(time.time() * 1000)), recvWindow=window)
            signature = sign(secret, method, path, signed)
            headers = {"Api-Key": api_key, "User-Agent": "odoo-printkk-connector"}
            try:
                if method == "GET":
                    response = requests.request(
                        method, url, params=dict(normalize_params(signed), signature=signature),
                        headers=headers, timeout=TIMEOUT)
                else:
                    response = requests.request(
                        method, url, json=dict(signed, signature=signature), headers=headers, timeout=TIMEOUT)
            except requests.RequestException as exc:
                # never include the exception's request object: it carries the Api-Key header and the signature
                raise PrintKKError("PrintKK could not be reached (%s)." % type(exc).__name__) from None
            if response.status_code == 429 and attempt == 1 and self.env.context.get("printkk_wait"):
                try:
                    wait = int(response.headers.get("Retry-After") or RETRY_AFTER_DEFAULT)
                except ValueError:
                    wait = RETRY_AFTER_DEFAULT
                time.sleep(min(max(wait, 1), RETRY_AFTER_MAX))
                continue
            break
        try:
            answer = response.json() if response.content else {}
        except ValueError:
            answer = None
        if not isinstance(answer, dict):
            raise PrintKKError(
                "PrintKK answered %s for %s %s with something that is not JSON: %s"
                % (response.status_code, method, path, response.text[:300]), status=response.status_code)
        # since API 1.0.1 errors carry a matching HTTP status, but some business errors are still 200 + success false
        if response.status_code >= 400 or answer.get("success") is not True:
            _logger.warning("PrintKK %s %s answered %s (code %s)", method, path, response.status_code, answer.get("code"))
            raise PrintKKError(
                "PrintKK answered %s for %s %s: %s"
                % (answer.get("code") or response.status_code, method, path, str(answer.get("msg") or response.text)[:500]),
                status=response.status_code, code=answer.get("code"))
        return answer.get("data")
