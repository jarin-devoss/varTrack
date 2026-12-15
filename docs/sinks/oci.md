# OCI Registry Sink

varTrack pushes the files of a rule's environment to an OCI registry (GitHub Container Registry, Harbor, ECR, ACR, GitLab, Docker Hub or any registry that speaks the OCI distribution API) as **one artifact**, tagged per environment. Flux's `OCIRepository` and an Argo CD source with an `oci://` `repoURL` read it from there.

```
acme/checkout  ──push──▶  varTrack  ──push──▶  ghcr.io/acme/checkout-config:production  ◀──reads──  Flux / Argo CD
  values.yaml                                    config/values.yaml, sha256:3f9a…
```

Why a registry and not a [Git repository](git.md), for some teams:

- **An artifact is named by its digest.** What a cluster applied is named exactly, and the digest can be signed.
- **No history of machine commits**, and no write token for a Git repository.
- **The registry is often the one thing a production cluster may reach.**

varTrack writes the **values**. The `OCIRepository` or the `Application`, and the chart, are written once by a person.

---

## Configuration

```cue
datasources: [{
  oci: {
    tag:          "config"
    repository:   "ghcr.io/acme/checkout-config"   // registry/path: no scheme, no user name
    tag_template: "{env}"                          // the tag a cluster follows (this is the default)
    base_path:    "config"                         // the folder inside the artifact (optional)
    username:     "vartrack"
    password:     {ref: {path: "registry/ghcr", key: "token"}}   // a token works as a password
  }
}]

rules: [{
  platform:     "github"
  datasource:   "oci-config"
  repositories: ["acme/checkout"]
  file_name:    "values.yaml"
  branch_map:   {main: "production", develop: "staging"}
}]
```

A push to `main` of `acme/checkout` makes an artifact holding `config/values.yaml` and tags it `production` and `production-1a2b3c4d5e6f` (the first 12 characters of the commit). A push to `develop` makes `staging`.

### Datasource settings

All of them belong to the datasource, in `config.cue`. A rule or a tenant's `bundle.json` chooses only `destination_template` and `file_format`.

| Field | |
|---|---|
| `repository` | `registry/path`, such as `ghcr.io/acme/config`, or `localhost:5000/config`. `{env}` and `{tenant}` may be used. No scheme, no user name. Required |
| `tag_template` | The moving tag a cluster follows. `{env}` and `{tenant}` may be used (default `{env}`). It must give a valid tag: letters, digits and `_ . -`, at most 128 characters, not starting with `.` or `-`, and not ending in `-` and 12 hex digits |
| `immutable_tag` | Also tag every artifact `<tag>-<12 hex of the commit>`, a tag varTrack never moves (default `true`) |
| `base_path` | The folder inside the artifact nothing is written outside of. A rule's `destination_template` is under it |
| `username`, `password` | The registry's user name and password, or the user name and a token. `password` is a string, `{value}`, `{file}` or `{ref}` (Vault), and is never logged. A `username` needs a `password` |
| `annotations` | Extra manifest annotations. Names starting with `org.opencontainers.` or `io.vartrack.` are varTrack's |
| `insecure` | Allow plain `http://` and do not check the registry's certificate. For a registry on your own machine only |
| `timeout` | The longest one registry call may take, and the time one that is tried again may take in all (default 60 seconds) |

A second registry, or a second repository, is a second datasource (`tag`). When `{env}` or `{tenant}` is in the `repository`, it is written in lower case, as a registry requires.

---

## What is pushed

- **One layer**, `application/vnd.oci.image.layer.v1.tar+gzip`, with every file the rule writes for the environment, each under `base_path` + `destination_template` and its own name. With neither set, at the root of the artifact.
- **The files as the [Git sink](git.md) writes them**: in their own format, or the one [`file_format`](../configuration/formats.md#converting-a-file-file_format) names. As they are in Git, byte for byte, when nothing changed them; else rendered, keeping numbers, booleans and lists ([What a file sink writes](../configuration/formats.md#what-a-file-sink-writes)).
- **The configuration of the artifact is empty** (`application/vnd.oci.empty.v1+json`), and the manifest's `artifactType` is `application/vnd.vartrack.config.v1+tar`.
- **Annotations on the manifest:**
    - `org.opencontainers.image.source`: the source repository, with no user name in it;
    - `org.opencontainers.image.revision`: `<branch>@sha1:<commit>`;
    - `io.vartrack.rule`, `io.vartrack.env` and `io.vartrack.tenant`;
    - and the datasource's own `annotations`.
- **The same files are the same digest.** Entries are sorted, with mode `0644`, no owner and no time, and the manifest holds no time of the sync. That is why varTrack adds no `org.opencontainers.image.created`.
- **One push per environment**, after every file of the sync succeeded. A file that fails means nothing is pushed. The immutable tag is pushed first, then the moving one, so a cluster that follows the moving tag never reads a digest that has no immutable name.
- **No push when nothing changed.** An artifact with the same files and annotations as the one the tag holds is not pushed again, whatever commit the sync came from: the sync reports `written: 0`.
- **A sync of one changed file keeps the others**, which come from the artifact the tag holds.
- **What a sync says:** `pushed oci://ghcr.io/acme/checkout-config@sha256:3f9a…`. That is the reference to sign, or to pin in a cluster.
- A call to the registry that fails with a connection error, a timeout, `429` or a `5xx` is tried again after 1 second, then 3, 9 and so on, until `timeout` has gone. A `401` or `403` is not, and says what the registry said. Neither the password nor a token is ever logged.

### Which layer a cluster reads

Flux's `OCIRepository` reads the first layer of an artifact when `spec.layerSelector` is not set, and the artifact has one. Name the layer's type to be explicit:

```yaml
spec:
  layerSelector:
    mediaType: application/vnd.oci.image.layer.v1.tar+gzip
    operation: extract
```

Argo CD reads `application/vnd.oci.image.layer.v1.tar+gzip` among its layer types. varTrack uses this standard type, and not a type of one tool, so both read the artifact. Each tool has a guide: [Flux](../guides/flux.md#feed-flux-from-an-oci-artifact) and [Argo CD](../guides/argo-cd.md#from-a-registry-instead).

---

## Safety

A rule is **refused when it loads**, with the reason in the log and the web UI, when:

- the `repository` has a scheme or user info, or is not `registry/path` (a registry that speaks plain `http://` needs `insecure: true` on the datasource, and still no scheme);
- the datasource has a `username` and no `password`;
- the rule has several environments and `{env}` is in neither `repository` nor `tag_template`: two environments would share one tag;
- another rule writes the same repository and tag;
- the tag is not a valid tag, or ends like an immutable one (`-` and 12 hex digits);
- the folder (`destination_template`, under `base_path`) would leave the artifact.

TLS is checked unless the datasource says `insecure: true`.

### Secrets

A file with a resolved `@secret` field is **refused**, naming the fields: an old digest stays pullable after a later push takes the secret out, and many registries keep an artifact that has no tag until their garbage collection. Use a secrets operator in the cluster for secrets.

varTrack knows a secret by the file's CUE schema: a field marked `@secret` there.

### Credentials

`password` may be a Vault reference (`{ref: {path, key}}`). varTrack signs in with what the registry asks for: a bearer token for the repository, or basic authentication. Registries whose tokens expire in hours (ECR) or that sign in with a cloud identity (ACR, GAR) are not signed in to by varTrack: keep a token in the secret manager that something else refreshes.

---

## Drift, self-heal and pruning

- The [drift check](../concepts/drift-detection.md) reads the artifact the tag holds: the keys of its files. A tag that someone moved to another artifact is named with both digests: `the tag production was moved outside varTrack (now sha256:…, varTrack pushed sha256:…)`. A tag moved to an artifact with the same files is shown on the rule's page, and is not counted as drift.
- `self_heal: true` puts Git's values back. When the artifact varTrack pushed last still holds what Git has, the tag is pointed at it again and **no new artifact is built**, so the digest a cluster applied is the one varTrack pushed. It is off unless the rule says.
- A sync that finds the tag moved starts from the artifact varTrack pushed last, not from the one on the tag, so a file someone added by hand is not carried into the next artifact.
- With [pruning](../concepts/sync-strategies.md#what-prune-deletes), a file the rule no longer reads is left out of the next artifact. A file outside the rule's folder is never removed.
- **varTrack deletes no tag and no manifest.** Keeping the repository tidy is the registry's job: a lifecycle or retention policy. `production-<12 hex>` tags accumulate, one for each artifact that changed.

### Signing

varTrack does not sign. It prints the digest, so a pipeline or a registry-side policy can: `cosign sign ghcr.io/acme/checkout-config@sha256:3f9a…`.
