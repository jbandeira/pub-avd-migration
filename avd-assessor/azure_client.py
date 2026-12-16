"""Signed-in user session and a thin Azure Resource Manager / Microsoft Graph REST client.

Every call is made with the signed-in user's own token: the app never uses a service principal
and never persists tokens (they live in the azure-identity in-memory cache of this process).
"""
import base64
import json
import threading
import time
from urllib.parse import urlencode

import requests
from azure.identity import AzureCliCredential, DeviceCodeCredential, InteractiveBrowserCredential

import activity

ARM = "https://management.azure.com"
GRAPH = "https://graph.microsoft.com"
ARM_SCOPE = f"{ARM}/.default"
GRAPH_SCOPE = f"{GRAPH}/.default"


class AzureError(Exception):
    def __init__(self, status, message, url=""):
        super().__init__(f"{status}: {message}")
        self.status = status
        self.message = message
        self.url = url


def _claims(token):
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload))
    except Exception:
        return {}


class UserSession:
    """Tracks how the user signed in. Sign-in runs in a background thread because the
    browser and device-code flows block until the user completes them."""

    METHODS = ("browser", "devicecode", "cli")

    def __init__(self):
        self._lock = threading.Lock()
        self._attempt = 0
        self.reset()

    def reset(self):
        with self._lock:
            self._attempt += 1  # invalidates any sign-in still running in the background
            self.credential = None
            self.state = "signed_out"  # signed_out | pending | signed_in | error
            self.method = None
            self.tenant_id = None
            self.device_code = None
            self.error = None
            self.user = None

    def status(self):
        with self._lock:
            return {
                "state": self.state,
                "method": self.method,
                "tenantId": self.tenant_id,
                "deviceCode": self.device_code,
                "error": self.error,
                "user": self.user,
            }

    def _on_device_code(self, verification_uri, user_code, expires_on):
        with self._lock:
            if self.method != "devicecode" or self.state != "pending":
                return
            self.device_code = {
                "verificationUri": verification_uri,
                "userCode": user_code,
                "expiresOn": expires_on.isoformat() if hasattr(expires_on, "isoformat") else str(expires_on),
            }

    def start(self, method, tenant_id=None):
        if method not in self.METHODS:
            raise ValueError(f"Unknown sign-in method: {method}")
        tenant_id = (tenant_id or "").strip() or None
        if method == "cli":
            credential = AzureCliCredential(tenant_id=tenant_id)
        elif method == "devicecode":
            credential = DeviceCodeCredential(
                tenant_id=tenant_id or "organizations", prompt_callback=self._on_device_code, timeout=900
            )
        else:
            credential = InteractiveBrowserCredential(tenant_id=tenant_id or "organizations", timeout=600)

        self.reset()
        with self._lock:
            self.state = "pending"
            self.method = method
            self.tenant_id = tenant_id
            attempt = self._attempt
        activity.log("auth", "cmd", f"Sign-in ({method}) to tenant {tenant_id or 'organizations'}")
        threading.Thread(target=self._complete, args=(credential, attempt), daemon=True).start()

    def _complete(self, credential, attempt):
        try:
            token = credential.get_token(ARM_SCOPE).token
        except Exception as exc:  # surfaced to the UI
            with self._lock:
                if attempt != self._attempt:
                    return
                self.state = "error"
                self.error = str(exc).splitlines()[0][:500]
            activity.log("auth", "err", f"Sign-in failed: {self.error}")
            return
        claims = _claims(token)
        with self._lock:
            if attempt != self._attempt:
                return
            self.credential = credential
            self.state = "signed_in"
            self.device_code = None
            self.tenant_id = claims.get("tid", self.tenant_id)
            self.user = {
                "name": claims.get("name"),
                "upn": claims.get("upn") or claims.get("unique_name") or claims.get("preferred_username"),
                "objectId": claims.get("oid"),
                "tenantId": claims.get("tid"),
            }
        activity.log("auth", "ok", f"Signed in as {self.user['upn']} (tenant {self.user['tenantId']})")

    def token(self, scope=ARM_SCOPE):
        with self._lock:
            credential = self.credential
        if credential is None:
            raise AzureError(401, "Not signed in")
        return credential.get_token(scope).token


class AzureRest:
    """Minimal REST client with paging and throttling retries."""

    def __init__(self, session: UserSession, timeout=60):
        self.session = session
        self.timeout = timeout
        self.http = requests.Session()

    def _request(self, method, url, scope, params=None, body=None):
        source = "graph" if url.startswith(GRAPH) else "arm"
        shown = url.replace(ARM, "").replace(GRAPH, "") + (("&" if "?" in url else "?") + urlencode(params) if params else "")
        for attempt in range(5):
            headers = {"Authorization": f"Bearer {self.session.token(scope)}"}
            started = time.monotonic()
            try:
                resp = self.http.request(method, url, params=params, json=body, headers=headers, timeout=self.timeout)
            except requests.RequestException as exc:
                activity.log(source, "err", f"{method} {shown} -> {type(exc).__name__}: {exc}")
                raise
            took = f"{(time.monotonic() - started) * 1000:.0f} ms"
            if resp.status_code in (429, 503) and attempt < 4:
                wait = min(int(resp.headers.get("Retry-After", 2 ** attempt)), 30)
                activity.log(source, "err", f"{method} {shown} -> {resp.status_code} throttled ({took}), retry in {wait} s")
                time.sleep(wait)
                continue
            if resp.status_code >= 400:
                try:
                    err = resp.json().get("error", {})
                    message = err.get("message") or err.get("code") or resp.text
                except ValueError:
                    message = resp.text
                activity.log(source, "err", f"{method} {shown} -> {resp.status_code} ({took}) {message[:300]}")
                raise AzureError(resp.status_code, message[:500], url)
            data = resp.json() if resp.content else {}
            count = f", {len(data['value'])} item(s)" if isinstance(data, dict) and isinstance(data.get("value"), list) else ""
            activity.log(source, "cmd", f"{method} {shown} -> {resp.status_code} ({took}{count})")
            return data
        raise AzureError(429, "Throttled", url)

    def arm(self, method, path, api_version, params=None, body=None):
        url = path if path.startswith("https://") else ARM + path
        params = dict(params or {})
        if "api-version=" not in url:
            params["api-version"] = api_version
        return self._request(method, url, ARM_SCOPE, params=params, body=body)

    def get(self, path, api_version, params=None):
        return self.arm("GET", path, api_version, params=params)

    def get_or_none(self, path, api_version, params=None):
        try:
            return self.get(path, api_version, params=params)
        except AzureError as exc:
            if exc.status == 404:
                return None
            raise

    def list(self, path, api_version, params=None):
        items = []
        page = self.get(path, api_version, params=params)
        while True:
            items.extend(page.get("value", []))
            next_link = page.get("nextLink")
            if not next_link:
                return items
            page = self._request("GET", next_link, ARM_SCOPE)

    def graph_get(self, path, params=None):
        return self._request("GET", GRAPH + path, GRAPH_SCOPE, params=params)
