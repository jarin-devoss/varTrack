"""
tests/unit/oci_fake.py
──────────────────────
An OCI registry in a thread, for the tests of app/utils/oci and of the oci sink: the calls varTrack makes, answered the
way registry:2 answers them (a manifest naming a blob the registry lacks is refused, a blob upload is two calls, a
digest is checked). It listens on 127.0.0.1 over plain HTTP, so a client reaches it with insecure=True.

``auth``:
  None                       anyone may do anything;
  ("basic", user, password)  a 401 with a Basic challenge until the header is right;
  ("bearer", user, password) a 401 with a Bearer challenge naming /token, which wants the user and password and gives a
                             token that lasts ``token_life`` seconds.

``script`` is {(METHOD, "path prefix"): [status, …]}: the next calls to such a path answer with those statuses first.
``log`` has (method, path, had_authorization) for every call; ``storage_auth`` has the Authorization header (or None)
of each call to the storage a redirected blob is sent to.
"""
from __future__ import annotations

import hashlib
import json
import threading
import uuid
from socketserver import ThreadingMixIn
from urllib.parse import parse_qs, urlsplit
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server


class _Threaded(ThreadingMixIn, WSGIServer):
    daemon_threads = True


class _Quiet(WSGIRequestHandler):
    def log_message(self, *args) -> None:
        pass


def sha(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


class FakeRegistry:
    def __init__(self, auth=None, *, redirect_blobs: bool = False, token_life: int = 300) -> None:
        self.auth, self.redirect_blobs, self.token_life = auth, redirect_blobs, token_life
        self.blobs: dict[str, bytes] = {}
        self.manifests: dict[str, bytes] = {}            # "<name>@<digest>" -> bytes
        self.tags: dict[str, str] = {}                   # "<name>:<tag>" -> digest
        self.log: list[tuple[str, str, bool]] = []
        self.storage_auth: list[str | None] = []
        self.script: dict[tuple[str, str], list[int]] = {}
        self.tokens: dict[str, float] = {}
        self.token_calls = 0
        self._uploads: dict[str, str] = {}
        self._lock = threading.Lock()
        self._server = make_server("127.0.0.1", 0, self._app, server_class=_Threaded, handler_class=_Quiet)
        self.address = f"127.0.0.1:{self._server.server_port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def __enter__(self) -> "FakeRegistry":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # ── helpers for a test ───────────────────────────────────────────────────────

    def calls(self, method: str, contains: str = "") -> list[str]:
        return [path for m, path, _ in self.log if m == method and contains in path]

    def move_tag(self, name: str, tag: str, manifest: bytes) -> str:
        """Point a tag at *manifest* as someone with the registry's own tools would."""
        digest = sha(manifest)
        self.manifests[f"{name}@{digest}"] = manifest
        self.tags[f"{name}:{tag}"] = digest
        return digest

    # ── the registry ─────────────────────────────────────────────────────────────

    def _app(self, environ, start):
        method, url = environ["REQUEST_METHOD"], urlsplit(environ.get("RAW_URI") or environ["PATH_INFO"])
        path = environ["PATH_INFO"]
        query = parse_qs(environ.get("QUERY_STRING", ""))
        header = environ.get("HTTP_AUTHORIZATION")
        size = int(environ.get("CONTENT_LENGTH") or 0)
        body = environ["wsgi.input"].read(size) if size else b""
        with self._lock:
            self.log.append((method, path, header is not None))
            queued = next((s for (m, prefix), s in self.script.items() if m == method and path.startswith(prefix) and s), None)
            if queued:
                return self._reply(start, queued.pop(0), {"errors": [{"code": "UNAVAILABLE", "message": "later"}]})
            if path.startswith("/storage/"):
                self.storage_auth.append(header)
                return self._blob(start, method, "sha256:" + path.rsplit("/", 1)[1])
            if path == "/token":
                return self._token(start, header)
            if not self._allowed(header):
                return self._challenge(start, environ)
            return self._route(start, method, path, query, body)

    def _reply(self, start, status: int, payload=None, headers=None, raw: bytes | None = None, empty: bool = False):
        data = raw if raw is not None else (b"" if payload is None else json.dumps(payload).encode())
        names = {200: "OK", 201: "Created", 202: "Accepted", 204: "No Content", 307: "Temporary Redirect",
                 400: "Bad Request", 401: "Unauthorized", 403: "Forbidden", 404: "Not Found", 429: "Too Many Requests",
                 500: "Internal Server Error", 503: "Service Unavailable"}
        out = [("Content-Length", str(len(data)))] + list((headers or {}).items())
        start(f"{status} {names.get(status, 'Status')}", out)
        return [] if empty else [data]

    def _allowed(self, header: str | None) -> bool:
        if self.auth is None:
            return True
        kind, user, password = self.auth
        if kind == "basic":
            import base64
            return header == "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()
        if header and header.startswith("Bearer "):
            return self.tokens.get(header[7:], 0) > __import__("time").time()
        return False

    def _challenge(self, start, environ):
        kind = self.auth[0]
        if kind == "basic":
            value = 'Basic realm="fake"'
        else:
            value = f'Bearer realm="http://{self.address}/token",service="fake-registry"'
        return self._reply(start, 401, {"errors": [{"code": "UNAUTHORIZED", "message": "sign in"}]},
                           {"WWW-Authenticate": value})

    def _token(self, start, header: str | None):
        import base64
        import time
        self.token_calls += 1
        _, user, password = self.auth
        if header != "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode():
            return self._reply(start, 401, {"errors": [{"code": "UNAUTHORIZED", "message": "wrong user or password"}]})
        token = uuid.uuid4().hex
        self.tokens[token] = time.time() + self.token_life
        return self._reply(start, 200, {"token": token, "expires_in": self.token_life})

    def _route(self, start, method, path, query, body):
        parts = path.split("/")                       # "", "v2", name…, kind, ref
        if path == "/v2/" or path == "/v2":
            return self._reply(start, 200, {})
        if "manifests" in parts:
            i = parts.index("manifests")
            name, ref = "/".join(parts[2:i]), parts[i + 1]
            return self._manifest(start, method, name, ref, body)
        if "blobs" in parts:
            i = parts.index("blobs")
            name, rest = "/".join(parts[2:i]), parts[i + 1:]
            if rest[:1] == ["uploads"]:
                return self._upload(start, method, name, rest[1:], query, body)
            if self.redirect_blobs and method == "GET" and rest[0] in self.blobs:
                return self._reply(start, 307, None, {"Location": f"http://{self.address}/storage/{rest[0][7:]}"})
            return self._blob(start, method, rest[0])
        return self._reply(start, 404, {"errors": [{"code": "NAME_UNKNOWN", "message": "no such route"}]})

    def _manifest(self, start, method, name, ref, body):
        if method == "PUT":
            manifest = json.loads(body)
            for blob in [manifest["config"], *manifest.get("layers", [])]:
                if blob["digest"] not in self.blobs:
                    return self._reply(start, 400, {"errors": [{"code": "MANIFEST_BLOB_UNKNOWN",
                                                                "message": "blob unknown to registry"}]})
            digest = sha(body)
            self.manifests[f"{name}@{digest}"] = body
            if not ref.startswith("sha256:"):
                self.tags[f"{name}:{ref}"] = digest
            return self._reply(start, 201, None, {"Docker-Content-Digest": digest})
        digest = ref if ref.startswith("sha256:") else self.tags.get(f"{name}:{ref}")
        data = self.manifests.get(f"{name}@{digest}") if digest else None
        if data is None:
            return self._reply(start, 404, {"errors": [{"code": "MANIFEST_UNKNOWN", "message": "manifest unknown"}]})
        headers = {"Docker-Content-Digest": digest, "Content-Type": "application/vnd.oci.image.manifest.v1+json"}
        if method == "HEAD":
            headers["Content-Length"] = str(len(data))
            start("200 OK", list(headers.items()))
            return []
        return self._reply(start, 200, None, headers, raw=data)

    def _blob(self, start, method, digest):
        data = self.blobs.get(digest)
        if data is None:
            return self._reply(start, 404, {"errors": [{"code": "BLOB_UNKNOWN", "message": "blob unknown"}]})
        if method == "HEAD":
            start("200 OK", [("Content-Length", str(len(data))), ("Docker-Content-Digest", digest)])
            return []
        return self._reply(start, 200, None, {"Docker-Content-Digest": digest}, raw=data)

    def _upload(self, start, method, name, rest, query, body):
        if method == "POST":
            session = uuid.uuid4().hex
            self._uploads[session] = name
            # a Location with a query string already in it, as some registries give
            return self._reply(start, 202, None, {"Location": f"/v2/{name}/blobs/uploads/{session}?_state=x"})
        if method == "PUT" and rest and rest[0] in self._uploads:
            digest = (query.get("digest") or [""])[0]
            if sha(body) != digest:
                return self._reply(start, 400, {"errors": [{"code": "DIGEST_INVALID", "message": "digest mismatch"}]})
            self.blobs[digest] = body
            return self._reply(start, 201, None, {"Docker-Content-Digest": digest})
        return self._reply(start, 404, {"errors": [{"code": "BLOB_UPLOAD_UNKNOWN", "message": "unknown upload"}]})
