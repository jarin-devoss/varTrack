# Feed Flux from a ConfigMap

Flux can put the values of a ConfigMap into the manifests it applies
([post-build variable substitution](https://fluxcd.io/flux/components/kustomize/kustomizations/#post-build-variable-substitution)).
varTrack's [ConfigMap sink](../sinks/configmap.md) keeps that ConfigMap in step with Git, so Flux needs no commit from
varTrack and no [Git sink](../sinks/git.md):

```text
config file in Git  ->  varTrack  ->  ConfigMap  ->  Flux Kustomization  ->  cluster
```

Use the Git sink instead when the tool reading the values takes files from a repository, such as [Argo CD](argo-cd.md) or [Terraform](terraform.md).

## The varTrack side

```cue
datasources: [{
  configmap: {
    tag:            "flux"
    namespace:      "flux-system"      // the namespace of the Flux Kustomization
    configmap_name: "checkout"
  }
}]

rules: [{
  platform:     "github"
  datasource:   "configmap-flux"
  repositories: ["acme/checkout"]
  file_name:    "values.yaml"
  branch_map:   {main: "production"}
}]
```

A push to `main` writes the ConfigMap `checkout-production` in `flux-system`. Given this `values.yaml`:

```yaml
replicas: 3
image:
  tag: "1.4.2"
```

the ConfigMap holds:

```yaml
data:
  replicas: "3"
  image_tag: "1.4.2"
```

The orchestrator needs the Kubernetes client in its image ([ConfigMap sink](../sinks/configmap.md)) and the right to
`get`, `create` and `update` ConfigMaps in that namespace.

## The Flux side

```yaml
apiVersion: kustomize.toolkit.fluxcd.io/v1
kind: Kustomization
metadata:
  name: checkout
  namespace: flux-system
spec:
  interval: 1m
  sourceRef:
    kind: GitRepository
    name: deploy
  path: ./apps/checkout
  prune: true
  postBuild:
    substituteFrom:
      - kind: ConfigMap
        name: checkout-production
```

and in a manifest under `./apps/checkout`:

```yaml
spec:
  replicas: ${replicas}
  template:
    spec:
      containers:
        - name: checkout
          image: "registry.acme.com/checkout:${image_tag}"
```

The manifests stay in the deploy repository and are written once, by a person. Only the values move.

## Rules to follow

- **Keep `key_format` at its default, `flat`.** A Flux variable name holds letters, digits and `_` only, and starts with a
  letter or `_`. `flat` turns `image.tag` into `image_tag`; `dot` would keep the dot.
- **No hyphen in a key of the file.** `feature.dark-mode` becomes `feature_dark-mode`, which Flux rejects, and one bad
  name stops the whole substitution, not only that key. Give such a key another name in the rule:

    ```cue
    variables_map: {feature_dark_mode: "feature.dark-mode"}
    ```

- **A misspelled variable is not an error.** Flux replaces a `${name}` it has no value for with nothing. Write
  `${replicas:=1}` to give it a default, and check a change with `flux envsubst --strict`.
- **No secrets.** A ConfigMap is not encrypted, and a resolved `@secret` field would be written into it as plain text.
  Keep secrets in a Kubernetes `Secret` that a secrets operator fills, and add it to `substituteFrom` as
  `kind: Secret`.

## When Flux picks up a change

Flux reads the ConfigMap each time it reconciles, so a change is applied within the Kustomization's `interval`.
varTrack does not rewrite a ConfigMap whose data is unchanged, so a push that changes nothing wakes nothing.

Flux can also reconcile as soon as a ConfigMap changes, for objects labelled `reconcile.fluxcd.io/watch: Enabled`.
Don't add that label by hand: varTrack replaces the ConfigMap's labels on each write, so it would be lost. To react at
once, start the kustomize-controller with `--watch-configs-label-selector=owner!=helm`, which watches every ConfigMap
and Secret but Helm's own.

---

## Feed Flux from an OCI artifact

Flux can also take the files of a deployment from an OCI registry with an
[`OCIRepository`](https://fluxcd.io/flux/components/source/ocirepositories/). varTrack's [OCI sink](../sinks/oci.md)
pushes a rule's files there as one artifact per environment, so Flux needs no commit from varTrack and no ConfigMap:

```text
config file in Git  ->  varTrack  ->  artifact ghcr.io/acme/checkout-config:production  ->  Flux  ->  cluster
```

The varTrack side is the [OCI sink's configuration](../sinks/oci.md#configuration). A push to `main` makes the artifact
`ghcr.io/acme/checkout-config:production`, holding `config/values.yaml`. The Flux side:

```yaml
apiVersion: source.toolkit.fluxcd.io/v1
kind: OCIRepository
metadata:
  name: checkout-config
  namespace: flux-system
spec:
  interval: 1m
  url: oci://ghcr.io/acme/checkout-config
  ref:
    tag: production
  layerSelector:
    mediaType: application/vnd.oci.image.layer.v1.tar+gzip
    operation: extract
  secretRef:
    name: registry-credentials   # only for a registry that needs a login
---
apiVersion: kustomize.toolkit.fluxcd.io/v1
kind: Kustomization
metadata:
  name: checkout
  namespace: flux-system
spec:
  interval: 5m
  sourceRef:
    kind: OCIRepository
    name: checkout-config
  path: ./config
  prune: true
```

- **`ref.tag: production`** follows the environment: Flux sees a new digest whenever varTrack pushes a changed file, and
  nothing when it pushes none.
- **To pin an apply**, use `ref.digest: sha256:...` (the digest a sync prints), or the immutable tag
  `production-<12 characters of the commit>`.
- **No secrets**: a file with a resolved `@secret` field is [refused](../sinks/oci.md#secrets).
