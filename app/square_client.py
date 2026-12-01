"""Small Square API client following Square's documented REST endpoints:

  OAuth:     GET  /oauth2/authorize, POST /oauth2/token, POST /oauth2/revoke
  Merchants: GET  /v2/merchants/me
  Locations: GET  /v2/locations
  Payments:  GET  /v2/payments, GET /v2/payments/{id}
  Refunds:   GET  /v2/refunds

Temporary failures (HTTP 429, 5xx, network errors) are retried with exponential
backoff. Tokens are never logged and never included in error messages."""
import logging
import secrets
import time
from urllib.parse import urlencode

import requests

from . import config
from .security import redact, register_secret

log = logging.getLogger("square")

RETRY_STATUS = {429, 500, 502, 503, 504}
MAX_ATTEMPTS = 5
sleep = time.sleep          # replaced in tests so retries run instantly


class SquareError(Exception):
    def __init__(self, message, status=None, temporary=False, auth=False):
        super().__init__(redact(message))
        self.status = status
        self.temporary = temporary
        self.auth = auth          # True when the account must be refreshed/reconnected


def _headers(token=None, client_secret=None):
    h = {"Square-Version": config.SQUARE_API_VERSION, "Content-Type": "application/json",
         "Accept": "application/json"}
    if token:
        h["Authorization"] = f"Bearer {token}"
    if client_secret:
        h["Authorization"] = f"Client {client_secret}"
    return h


def _describe(resp):
    try:
        errs = resp.json().get("errors") or []
        if errs:
            return "; ".join(f"{e.get('code', '')}: {e.get('detail', '')}".strip(": ") for e in errs)
        if resp.json().get("message"):
            return resp.json()["message"]
    except ValueError:
        pass
    return f"HTTP {resp.status_code}"


def request(method, path, token=None, client_secret=None, params=None, json=None):
    url = config.SQUARE_BASE_URL + path
    delay = 1.0
    last = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            resp = requests.request(method, url, headers=_headers(token, client_secret),
                                    params=params, json=json, timeout=30)
        except requests.RequestException as e:
            last = SquareError(f"Network error contacting Square ({type(e).__name__})", temporary=True)
        else:
            if resp.status_code < 400:
                return resp.json() if resp.content else {}
            msg = _describe(resp)
            if resp.status_code in RETRY_STATUS:
                last = SquareError(f"Square temporarily unavailable (HTTP {resp.status_code}): {msg}",
                                   status=resp.status_code, temporary=True)
                retry_after = resp.headers.get("Retry-After")
                if retry_after and retry_after.isdigit():
                    delay = max(delay, min(float(retry_after), 60))
            else:
                raise SquareError(f"Square error (HTTP {resp.status_code}): {msg}",
                                  status=resp.status_code, auth=resp.status_code in (401, 403))
        if attempt < MAX_ATTEMPTS:
            log.warning("Temporary Square error on %s %s (attempt %d/%d), retrying in %.0fs",
                        method, path, attempt, MAX_ATTEMPTS, delay)
            sleep(delay)
            delay = min(delay * 2, 60)
    raise last


# ---- OAuth ------------------------------------------------------------------
def authorize_url(state):
    q = {
        "client_id": config.SQUARE_APPLICATION_ID,
        "scope": " ".join(config.SQUARE_SCOPES),
        "session": "false",    # always show Square's sign-in, so you pick the right account
        "state": state,
    }
    return f"{config.SQUARE_BASE_URL}/oauth2/authorize?{urlencode(q)}"


def new_state():
    return secrets.token_urlsafe(32)


def obtain_token(code):
    data = request("POST", "/oauth2/token", json={
        "client_id": config.SQUARE_APPLICATION_ID,
        "client_secret": config.SQUARE_APPLICATION_SECRET,
        "code": code,
        "grant_type": "authorization_code",
    })
    register_secret(data.get("access_token"))
    register_secret(data.get("refresh_token"))
    return data


def refresh_token(refresh):
    data = request("POST", "/oauth2/token", json={
        "client_id": config.SQUARE_APPLICATION_ID,
        "client_secret": config.SQUARE_APPLICATION_SECRET,
        "refresh_token": refresh,
        "grant_type": "refresh_token",
    })
    register_secret(data.get("access_token"))
    register_secret(data.get("refresh_token"))
    return data


def revoke(merchant_id):
    """Revokes all of this app's tokens for the merchant (Square's documented behavior)."""
    return request("POST", "/oauth2/revoke", client_secret=config.SQUARE_APPLICATION_SECRET,
                   json={"client_id": config.SQUARE_APPLICATION_ID, "merchant_id": merchant_id})


# ---- Data -------------------------------------------------------------------
def merchant_me(token):
    return request("GET", "/v2/merchants/me", token=token).get("merchant", {})


def list_locations(token):
    return request("GET", "/v2/locations", token=token).get("locations", [])


def get_payment(token, payment_id):
    return request("GET", f"/v2/payments/{payment_id}", token=token).get("payment")


def _paged(path, key, token, params):
    params = dict(params)
    while True:
        data = request("GET", path, token=token, params=params)
        for item in data.get(key, []) or []:
            yield item
        cursor = data.get("cursor")
        if not cursor:
            return
        params["cursor"] = cursor


def list_payments(token, location_id, begin=None, end=None, updated_begin=None, updated_end=None):
    p = {"location_id": location_id, "limit": 100, "sort_order": "ASC"}
    if begin:
        p["begin_time"] = begin
    if end:
        p["end_time"] = end
    if updated_begin:
        p.update(updated_at_begin_time=updated_begin, sort_field="UPDATED_AT")
    if updated_end:
        p["updated_at_end_time"] = updated_end
    return _paged("/v2/payments", "payments", token, p)


def list_refunds(token, location_id, begin=None, end=None, updated_begin=None, updated_end=None):
    p = {"location_id": location_id, "limit": 100, "sort_order": "ASC"}
    if begin:
        p["begin_time"] = begin
    if end:
        p["end_time"] = end
    if updated_begin:
        p.update(updated_at_begin_time=updated_begin, sort_field="UPDATED_AT")
    if updated_end:
        p["updated_at_end_time"] = updated_end
    return _paged("/v2/refunds", "refunds", token, p)
