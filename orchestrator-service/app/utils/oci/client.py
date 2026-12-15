"""
app/utils/oci/client.py
───────────────────────
The calls varTrack makes to an OCI registry, over ``requests``: nothing else of the distribution API.

  * the sign-in a registry asks for: a bearer token for ``repository:<name>:pull,push`` (fetched once and kept until it
    runs out), or basic auth;
  * the digest a tag points at (HEAD), a manifest and a blob (GET), a blob the registry lacks (POST then PUT), a manifest
    (PUT);
  * every digest downloaded is checked against the bytes;
  * a blob that redirects to storage is fetched from there without the Authorization header;
  * a connection error, a timeout, 429 and 5xx are tried again (1 s, then three times as long) until ``timeout`` has
    gone; 401 and 403 are not, and say what the registry said.

The password, the token and the Authorization header are never logged, and no message carries them. The registry's
address is host[:port] with no user name in it. TLS is checked unless ``insecure`` is set, and only then is plain
http:// allowed.
"""
from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import quote, urljoin, urlsplit

import requests

from app.utils.oci.artifact import MANIFEST_TYPE, digest_of

logger = logging.getLogger(__name__)

_ACCEPT = ", ".join((MANIFEST_TYPE, "application/vnd.oci.image.index.v1+json",
                     "application/vnd.docker.distribution.manifest.v2+json"))
_INDEXES = ("application/vnd.oci.image.index.v1+json", "application/vnd.docker.distribution.manifest.list.v2+json")
_LATER = (429, 500, 502, 503, 504)
_PARAM = re.compile(r'(\w+)="([^"]*)"')


class OciError(Exception):
    """A registry call that failed. *status* is the HTTP status, when the registry answered."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class OciNotFound(OciError):
    pass


class OciUnreachable(OciError, ConnectionError):
    """The registry did not answer in time, or at all: trying again later can work."""


class OciClient:
    def __init__(
        self,
        registry: str,
        repository: str,
        *,
        username: str = "",
        password: str = "",
        insecure: bool = False,
        timeout: float = 60.0,
        session: requests.Session | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if "@" in registry or "/" in registry or "://" in registry or not registry:
            raise ValueError("the registry is host or host:port: no scheme, no user name, no path")
        self.registry, self.repository = registry, repository.strip("/")
        self._username, self._password = username, password
        self._insecure, self._timeout = insecure, float(timeout)
        self._session = session or requests.Session()
        self._sleep, self._clock = sleep, clock
        self._scheme: str | None = None
        self._token: tuple[str, float] | None = None      # (token, when it runs out)
        if insecure:
            try:
                import urllib3
                urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
            except Exception:               # a missing warning filter changes nothing else
                pass

    # ── What a registry holds ────────────────────────────────────────────────────

    def head_manifest(self, reference: str) -> str | None:
        """The digest *reference* (a tag) points at, or None when there is no such tag."""
        resp = self._request("HEAD", self._url(f"manifests/{quote(reference, safe=':@')}"), headers={"Accept": _ACCEPT})
        if resp.status_code == 404:
            return None
        self._expect(resp, (200,), f"read tag {reference}")
        return resp.headers.get("Docker-Content-Digest") or self.get_manifest(reference)[2]

    def get_manifest(self, reference: str) -> tuple[dict, bytes, str]:
        """(the manifest, its bytes, its digest). OciNotFound when there is none; ValueError for an image index,
        which varTrack never writes."""
        resp = self._request("GET", self._url(f"manifests/{quote(reference, safe=':@')}"), headers={"Accept": _ACCEPT})
        if resp.status_code == 404:
            raise OciNotFound(f"{self.repository}:{reference} does not exist in the registry", 404)
        self._expect(resp, (200,), f"read manifest {reference}")
        body, digest = resp.content, digest_of(resp.content)
        wanted = reference if reference.startswith("sha256:") else resp.headers.get("Docker-Content-Digest", "")
        if wanted and wanted != digest:
            raise OciError(f"the manifest {reference} came back with digest {digest}, not {wanted}")
        try:
            manifest = resp.json()
        except ValueError:
            raise OciError(f"the manifest {reference} is not JSON") from None
        if manifest.get("mediaType") in _INDEXES or "manifests" in manifest:
            raise ValueError(f"{self.repository}:{reference} is an image index: varTrack writes none and reads none")
        return manifest, body, digest

    def blob_exists(self, digest: str) -> bool:
        resp = self._request("HEAD", self._url(f"blobs/{digest}"))
        if resp.status_code == 404:
            return False
        self._expect(resp, (200,), f"look for blob {digest[:19]}")
        return True

    def push_blob(self, data: bytes) -> str:
        """Upload *data* unless the registry has it; its digest."""
        digest = digest_of(data)
        if self.blob_exists(digest):
            return digest
        started = self._request("POST", self._url("blobs/uploads/"), data=b"", headers={"Content-Length": "0"})
        self._expect(started, (202,), "start an upload")
        location = started.headers.get("Location")
        if not location:
            raise OciError("the registry started an upload and gave no Location")
        target = urljoin(self._base() + "/", location)
        target += ("&" if urlsplit(target).query else "?") + "digest=" + quote(digest, safe=":")
        done = self._request("PUT", target, data=data, headers={"Content-Type": "application/octet-stream"})
        self._expect(done, (201, 204), f"upload blob {digest[:19]}")
        return digest

    def get_blob(self, digest: str, *, limit: int = 256 * 1024 * 1024) -> bytes:
        """The blob *digest* names, checked against it. A redirect to storage is followed without the
        Authorization header."""
        url = self._url(f"blobs/{digest}")
        resp = self._request("GET", url)
        for _ in range(5):
            if resp.status_code not in (301, 302, 303, 307, 308):
                break
            storage = urljoin(url, resp.headers.get("Location", ""))
            resp = self._request("GET", storage, authorize=False)
        self._expect(resp, (200,), f"read blob {digest[:19]}")
        if len(resp.content) > limit:
            raise OciError(f"blob {digest[:19]} is larger than varTrack reads")
        if digest_of(resp.content) != digest:
            raise OciError(f"blob {digest[:19]} came back with other bytes than its digest names")
        return resp.content

    def put_manifest(self, reference: str, body: bytes) -> str:
        """Point *reference* (a tag) at the manifest *body*; its digest."""
        resp = self._request("PUT", self._url(f"manifests/{quote(reference, safe=':@')}"), data=body,
                             headers={"Content-Type": MANIFEST_TYPE})
        self._expect(resp, (200, 201), f"push tag {reference}")
        return digest_of(body)

    # ── How a call is made ───────────────────────────────────────────────────────

    def _base(self) -> str:
        if self._scheme is None:
            self._scheme = self._probe()
        return f"{self._scheme}://{self.registry}"

    def _url(self, path: str) -> str:
        return f"{self._base()}/v2/{self.repository}/{path}"

    def _probe(self) -> str:
        """https, or plain http when the registry is local and *insecure* says it may be."""
        if not self._insecure:
            return "https"
        try:
            self._session.get(f"https://{self.registry}/v2/", timeout=min(self._timeout, 5.0), verify=False)
            return "https"
        except requests.RequestException:
            return "http"

    def _request(self, method: str, url: str, *, data: bytes | None = None, headers: dict | None = None,
                 authorize: bool = True) -> requests.Response:
        deadline, delay = self._clock() + self._timeout, 1.0
        while True:
            try:
                resp = self._send(method, url, data, dict(headers or {}), authorize)
            except (requests.ConnectionError, requests.Timeout) as exc:
                if self._clock() + delay > deadline:
                    raise OciUnreachable(f"the registry {self.registry} could not be reached: "
                                         f"{type(exc).__name__}") from None
            else:
                if resp.status_code not in _LATER or self._clock() + delay > deadline:
                    return resp
            self._sleep(delay)
            delay *= 3

    def _send(self, method: str, url: str, data: bytes | None, headers: dict, authorize: bool) -> requests.Response:
        if authorize:
            headers.update(self._authorization())
        resp = self._once(method, url, data, headers)
        if resp.status_code == 401 and authorize:
            if self._sign_in(resp.headers.get("WWW-Authenticate", "")):
                headers.update(self._authorization())
                resp = self._once(method, url, data, headers)
        return resp

    def _once(self, method: str, url: str, data: bytes | None, headers: dict) -> requests.Response:
        return self._session.request(method, url, data=data, headers=headers, timeout=self._timeout,
                                     verify=not self._insecure, allow_redirects=False)

    def _authorization(self) -> dict[str, str]:
        if self._token and self._token[1] > self._clock():
            return {"Authorization": f"Bearer {self._token[0]}"}
        if self._token is None and self._basic_in_use:
            return {"Authorization": _basic(self._username, self._password)}
        return {}

    _basic_in_use = False

    def _sign_in(self, challenge: str) -> bool:
        """Answer a 401's challenge. False when there is nothing to answer it with (the caller then reports the 401)."""
        kind = challenge.split(" ", 1)[0].lower()
        if kind == "basic" and self._username:
            self._basic_in_use, self._token = True, None
            return True
        if kind != "bearer":
            return False
        params = dict(_PARAM.findall(challenge))
        realm = params.get("realm", "")
        if not realm.startswith(("https://", "http://")):
            raise OciError("the registry's sign-in challenge names no realm")
        query = {"scope": f"repository:{self.repository}:pull,push"}
        if params.get("service"):
            query["service"] = params["service"]
        headers = {"Authorization": _basic(self._username, self._password)} if self._username else {}
        resp = self._session.get(realm, params=query, headers=headers, timeout=self._timeout,
                                 verify=not self._insecure, allow_redirects=False)
        if resp.status_code in (401, 403):
            raise OciError(f"the registry refused the credentials{self._reason(resp)}", resp.status_code)
        self._expect(resp, (200,), "get a token")
        body: dict[str, Any] = resp.json()
        token = body.get("token") or body.get("access_token")
        if not token:
            raise OciError("the registry's token service gave no token")
        life = float(body.get("expires_in") or 60)
        self._token = (str(token), self._clock() + max(life - 10, 1))
        return True

    def _expect(self, resp: requests.Response, ok: tuple[int, ...], doing: str) -> None:
        if resp.status_code in ok:
            return
        what = f"could not {doing} in {self.registry}/{self.repository}: HTTP {resp.status_code}{self._reason(resp)}"
        if resp.status_code in (401, 403):
            what = f"the registry refused to {doing}: HTTP {resp.status_code}{self._reason(resp)}"
        raise (OciNotFound if resp.status_code == 404 else OciError)(what, resp.status_code)

    @staticmethod
    def _reason(resp: requests.Response) -> str:
        """What the registry said, as it said it ("denied: requested access to the resource is denied")."""
        try:
            errors = resp.json().get("errors") or []
            said = "; ".join(f"{e.get('code', '')}: {e.get('message', '')}".strip(": ") for e in errors[:3])
        except Exception:
            said = ""
        return f" ({said[:300]})" if said else ""


def _basic(user: str, password: str) -> str:
    import base64
    return "Basic " + base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
