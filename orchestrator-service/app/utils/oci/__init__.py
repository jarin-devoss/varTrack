"""
app/utils/oci
─────────────
A small client for an OCI registry, and the artifact varTrack pushes to one. See docs/sinks/oci.md.
"""
from app.utils.oci.artifact import Built, build, build_layer, digest_of, layer_of, read_layer  # noqa: F401
from app.utils.oci.client import OciClient, OciError, OciNotFound, OciUnreachable  # noqa: F401
