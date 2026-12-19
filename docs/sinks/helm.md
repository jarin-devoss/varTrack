# Helm Sink

varTrack writes config values to a Helm release. Git becomes the source of truth for Helm chart configuration.

---

## Configuration

```cue
datasources: [{
  helm: {
    tag:        ""
    namespace:  "default"
    kubeconfig_path: "/path/to/kubeconfig"   // optional — uses in-cluster config if absent
  }
}]
```

---

!!! note "Orchestrator image"
    This sink runs the `helm` CLI, which the orchestrator image leaves out by default. Build it with `--build-arg HELM_VERSION=v3.16.3`.

## Destination template

The `destination_template` sets the Helm release name:

```cue
rules: [{
  platform:             "github"
  datasource:           "helm"
  file_name:           "app-settings.yaml"
  branch_map:           {main: "production"}
  destination_template: "myapp-{env}"
}]
```

| Push branch | Helm release updated |
|---|---|
| `main` | `myapp-production` |
| `develop` | `myapp-staging` |

Two rules may write to one cluster, each its own releases. The config does not load when two rules on one Helm datasource have the same `destination_template`: they would overwrite each other on every sync.

---

## Upgrade strategies

```cue
datasources: [{
  helm: {
    release_name:     "myapp"
    chart_name:       "./charts/myapp"
    upgrade_strategy: "INSTALL_OR_UPGRADE"
  }
}]
```

| Strategy | What it runs |
|---|---|
| `INSTALL_OR_UPGRADE` | `helm upgrade --install --create-namespace RELEASE CHART --set …` — installs the release the first time, upgrades it after |
| `FULL_UPGRADE` | `helm upgrade RELEASE CHART --set …` — chart and values; the release must already exist |
| `VALUES_ONLY` | `helm upgrade RELEASE CHART --reuse-values --set …` — sets varTrack's values on the existing release and keeps its other values; the release must already exist |
| unset | No Helm command: the values are written to a [values file](#the-values-file) (`values_file_path` on the Helm datasource, default `values.yaml`) for other tooling to apply; the file is replaced in one rename, so a reader never sees a half-written one |

`chart_version` adds `--version` and `chart_repo` adds `--repo`. Values go in as `--set` flags; `helm_values_mode: "file"` in the rule passes them as a values file instead.

```bash
# INSTALL_OR_UPGRADE, release myapp-production
helm upgrade --install --create-namespace myapp-production ./charts/myapp \
  --namespace default --history-max 10 \
  --set database.host=mongo.prod.internal \
  --set maxConnections=50
```

---

## The values file

Without an `upgrade_strategy`, and with `helm_values_mode: "file"`, the values are YAML in the shape the config file has: an int stays an int, `false` a boolean and a list a list. A `.env`, `.properties` or INI file has only text, and is nested by its dotted keys (`image.tag=1.25` is `image: {tag: "1.25"}`).

A rule with several environments needs a values file for each. Put `{env}` in the path:

```cue
datasources: [{
  helm: {
    values_file_path: "/srv/values/values-{env}.yaml"
  }
}]
```

A character that could not be part of a file name becomes `_`, so the environment `feature/x` is `values-feature_x.yaml`.

!!! warning "A rule with several environments and no `{env}` is refused"
    Its environments would overwrite each other's values. The rule is not loaded, and the log and the web UI say why. A rule counts as having several environments when `branch_map` or `file_path_map` names two, or when it has `branch_as_env`, `pr_as_env` or `tag_as_env`.

With `helm_values_mode: "file"`, a float with no fraction (`1.0`) reads back from a release as `1`, which the drift check reports. Quote it in the file to keep it as text.

---

## Chart configuration

```cue
datasources: [{
  helm: {
    chart_name:    "myapp"
    chart_version: "1.2.3"     // optional — pin chart version
    chart_repo:    "https://charts.myorg.com"
  }
}]
```

---

## Upgrade options

```cue
datasources: [{
  helm: {
    wait:            true    // wait for all resources to be ready
    wait_timeout:    "5m"   // timeout for --wait
    atomic:          true    // roll back on failure
    force:           false   // force resource updates
    cleanup_on_fail: true    // delete new resources if upgrade fails
    no_hooks:        false   // skip pre/post-upgrade hooks
    max_history:     10      // number of release versions to keep
  }
}]
```

---

## Unchanged releases

A sync that would change nothing leaves the release at its revision, so a push to a file the release does not take its
values from, a second delivery of a webhook or a heal that finds the values in place adds nothing to `helm history`.
The task says *release myapp-production left at revision 7*.

The release is upgraded when any of these is true:

- it is not installed;
- its last revision is not `deployed` (a failed or pending upgrade);
- it is on another chart: the `chart_version` pinned as an exact version, or the version in a local chart's
  `Chart.yaml`;
- varTrack applied it differently last time: another chart, repository, strategy, flag, namespace or cluster, or a
  file of a local chart changed. A digest of these is kept in Redis after each upgrade that succeeded, for 90 days;
  with no record the release is upgraded;
- its values differ from Git's. With `VALUES_ONLY` only the values varTrack sets are compared.

If the release cannot be read, it is upgraded, and the file's result says why.

A remote chart whose `chart_version` is unset or a range (`^1.2`) is not checked against the repository: a newer chart
published there does not by itself upgrade the release. Pin an exact version and change it to roll a chart out.

To upgrade anyway, tick **Write even if nothing changed** in the web UI's *Sync* panel, or set
`sync_mode: "GIT_UPSERT_ALL"` on the rule to upgrade on every sync.

---

## Drift detection

The watcher asks the orchestrator each poll; the orchestrator reads the release's current values and compares them with what it last synced from Git — a changed or missing key is drift ([Drift Detection](../concepts/drift-detection.md)).

```cue
rules: [{
  platform:   "github"
  datasource: "helm"
  file_name: "app-settings.yaml"
  branch_map: {main: "production"}
  self_heal:  true
}]
```
