"""
app/utils/oci/artifact.py
─────────────────────────
What varTrack pushes to a registry: files as one tar+gzip layer, and the manifest that names it.

The same files always give the same bytes, so the same digest: entries are sorted, every one has mode 0644, owner 0,
no owner names and time 0, and gzip's header has no time and no file name. The only thing a manifest holds that is
not the files' is the commit's own time and name (annotations), never the time of the sync.
"""
from __future__ import annotations

import gzip
import hashlib
import io
import json
import tarfile
from collections.abc import Mapping
from dataclasses import dataclass

MANIFEST_TYPE = "application/vnd.oci.image.manifest.v1+json"
LAYER_TYPE = "application/vnd.oci.image.layer.v1.tar+gzip"
EMPTY_TYPE = "application/vnd.oci.empty.v1+json"
ARTIFACT_TYPE = "application/vnd.vartrack.config.v1+tar"

EMPTY_CONFIG = b"{}"

# The annotations a manifest of ours always carries; an operator's own may not take these names.
RESERVED_PREFIXES = ("org.opencontainers.", "io.vartrack.")


def digest_of(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def build_layer(files: Mapping[str, bytes]) -> bytes:
    """*files* (path → content) as a gzipped tar that is the same for the same files."""
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.GNU_FORMAT) as tar:
        for path in sorted(files):
            info = tarfile.TarInfo(path)
            info.size = len(files[path])
            info.mode, info.uid, info.gid, info.uname, info.gname, info.mtime = 0o644, 0, 0, "", "", 0
            tar.addfile(info, io.BytesIO(files[path]))
    packed = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=packed, compresslevel=9, mtime=0) as gz:
        gz.write(raw.getvalue())
    return packed.getvalue()


def read_layer(layer: bytes, *, limit: int = 256 * 1024 * 1024) -> dict[str, bytes]:
    """The files of a layer built by build_layer (or any tar+gzip of plain files). Refuses a path that leaves the
    artifact, a link, and an artifact larger than *limit* once unpacked."""
    files: dict[str, bytes] = {}
    total = 0
    with tarfile.open(fileobj=io.BytesIO(layer), mode="r:*") as tar:
        for member in tar:
            if member.isdir():
                continue
            if not member.isfile():
                raise ValueError(f"the artifact holds {member.name!r}, which is not a plain file")
            parts = [p for p in member.name.split("/") if p not in ("", ".")]
            if ".." in parts or member.name.startswith("/") or "\\" in member.name:
                raise ValueError(f"the artifact holds {member.name!r}, a path that leaves it")
            total += member.size
            if total > limit:
                raise ValueError("the artifact is larger than varTrack reads")
            handle = tar.extractfile(member)
            files["/".join(parts)] = handle.read() if handle else b""
    return files


@dataclass(frozen=True)
class Built:
    layer: bytes
    manifest: bytes
    digest: str          # of the manifest: what a tag points at, and what is signed

    @property
    def layer_digest(self) -> str:
        return digest_of(self.layer)


def build(files: Mapping[str, bytes], annotations: Mapping[str, str]) -> Built:
    """The layer for *files*, and the manifest that names it, with *annotations* (already checked)."""
    layer = build_layer(files)
    manifest = {
        "schemaVersion": 2,
        "mediaType": MANIFEST_TYPE,
        "artifactType": ARTIFACT_TYPE,
        "config": {"mediaType": EMPTY_TYPE, "digest": digest_of(EMPTY_CONFIG), "size": len(EMPTY_CONFIG)},
        "layers": [{"mediaType": LAYER_TYPE, "digest": digest_of(layer), "size": len(layer)}],
        "annotations": dict(sorted(annotations.items())),
    }
    body = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return Built(layer=layer, manifest=body, digest=digest_of(body))


def layer_of(manifest: Mapping) -> tuple[str, int]:
    """(digest, size) of the layer a manifest of ours names. ValueError when it is not one of ours: the layer is
    not one tar+gzip."""
    layers = manifest.get("layers") or []
    if len(layers) != 1 or layers[0].get("mediaType") != LAYER_TYPE:
        raise ValueError("the manifest is not a varTrack artifact: it has not one tar+gzip layer")
    return str(layers[0]["digest"]), int(layers[0].get("size", 0))
