# Kubernetes ConfigMap Sink

varTrack writes config values directly into a Kubernetes ConfigMap. Changes pushed to Git are reflected in the cluster automatically — no manual `kubectl apply` needed.

---

## Configuration

```cue
datasources: [{
  configmap: {
    tag:        ""
    namespace:  "default"
    kubeconfig_path: "/path/to/kubeconfig"    // optional — uses in-cluster config if omitted
  }
}]
```

---

!!! note "Orchestrator image"
    This sink needs the Kubernetes Python client, which the orchestrator image leaves out by default. Build it with `--build-arg KUBERNETES_CLIENT=kubernetes==31.0.0`.

## Destination template

The `destination_template` controls the ConfigMap name:

```cue
rules: [{
  platform:             "github"
  datasource:           "configmap"
  file_name:           "app-settings.yaml"
  branch_map:           {main: "production"}
  destination_template: "myapp-{env}"
}]
```

| Push branch | ConfigMap created/updated |
|---|---|
| `main` | `myapp-production` |
| `develop` | `myapp-staging` |

Two rules may write to one cluster, each its own ConfigMaps. The config does not load when two rules on one ConfigMap datasource have the same `destination_template`: they would overwrite each other on every sync.

Config keys are stored as ConfigMap data entries. By default (`key_format: "flat"`) a nested key is joined with `_`;
`key_format: "dot"` keeps the dots:

```yaml
apiVersion: v1
kind: ConfigMap
metadata:
  name: myapp-production
  namespace: default
data:
  database_host: "mongo.prod.internal"
  max_connections: "50"
  feature_dark_mode: "true"
```

---

## Unchanged ConfigMaps

A sync reads the ConfigMap first and does not replace it when its data already is the file's, so its
`resourceVersion` stays and nothing that watches it reacts. The ConfigMap then keeps the labels of the write that
made it, the source commit among them, so that label can name an older commit than the last sync.
`sync_mode: "GIT_UPSERT_ALL"`, or **Write even if nothing changed** in the web UI's *Sync* panel, replaces it anyway.

---

## Drift detection

The watcher asks the orchestrator each poll; the orchestrator reads the ConfigMap's data and compares it with what it last synced from Git — a changed or missing key is drift ([Drift Detection](../concepts/drift-detection.md)).

```cue
rules: [{
  platform:   "github"
  datasource: "configmap"
  file_name: "app-settings.yaml"
  branch_map: {main: "production"}
  self_heal:  true
}]
```
