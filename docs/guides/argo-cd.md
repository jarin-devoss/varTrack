# Feed Argo CD from a Git repository

Argo CD deploys what is in a repository. varTrack's [Git sink](../sinks/git.md) commits the values of a config file into a
deploy repository, so Argo CD needs nothing from varTrack and varTrack needs no access to Argo CD:

```text
config file in Git  ->  varTrack  ->  commit in the deploy repository  ->  Argo CD  ->  cluster
```

## The varTrack side

```cue
datasources: [{
  git: {
    tag:       "deploy"
    url:       "https://github.com/acme/deploy.git"
    branch:    "main"
    base_path: "apps"                                  // nothing is written outside it
    token: {ref: {path: "git/deploy", key: "token"}}   // may push to this repository
  }
}]

rules: [{
  platform:             "github"
  datasource:           "git-deploy"
  repositories:         ["acme/checkout"]              // exactly one
  file_name:            "values.yaml"
  branch_map:           {main: "production", develop: "staging"}
  destination_template: "checkout/{env}"
}]
```

A push to `main` of `acme/checkout` commits `apps/checkout/production/values.yaml`, and a push to `develop` commits
`apps/checkout/staging/values.yaml`. Every setting of the datasource is on the [Git sink page](../sinks/git.md).

## The Argo CD side

Point Argo CD at the folders with one `ApplicationSet` that an administrator owns. A new environment folder becomes a new
`Application` with nobody writing one:

```yaml
apiVersion: argoproj.io/v1alpha1
kind: ApplicationSet
metadata:
  name: checkout
  namespace: argocd
spec:
  generators:
    - git:
        repoURL: https://github.com/acme/deploy.git
        revision: main
        directories:
          - path: apps/checkout/*
  template:
    metadata:
      name: "checkout-{{path.basename}}"
    spec:
      project: apps            # written out, never taken from the repository
      sources:
        - repoURL: https://github.com/acme/charts.git
          targetRevision: main
          path: checkout
          helm:
            valueFiles:
              - "$values/apps/checkout/{{path.basename}}/values.yaml"
        - repoURL: https://github.com/acme/deploy.git
          targetRevision: main
          ref: values
      destination:
        server: https://kubernetes.default.svc
        namespace: "checkout-{{path.basename}}"
```

The chart is in its own repository, written once by a person. Only the values move. Two sources with a `$values`
reference need Argo CD 2.6 or later.

!!! warning "varTrack never writes an `Application`"
    Whoever can write an `Application` chooses its project, cluster and namespace. Argo CD's own guidance is that only
    administrators create `ApplicationSets`. varTrack commits values into folders that an administrator's
    `ApplicationSet` already reads, so someone who can push config cannot move a workload somewhere else.

## Rules to follow

- **No secrets.** A file with a resolved `@secret` field is [refused](../sinks/git.md#secrets): a secret committed to Git
  stays in its history. Use a secrets operator in the cluster.
- **One source repository for each rule**, named in full in `repositories`, and `{env}` in `destination_template` when
  the rule has several environments. A rule that breaks either is [refused when it loads](../sinks/git.md#safety).

## When Argo CD picks up a change

Argo CD looks at the deploy repository every few minutes. To react at once, give the deploy repository a webhook to
Argo CD.

[The full demo](full-demo.md#argo-cd-deploys-what-vartrack-commits) runs all of this on k3s, with an `ApplicationSet`
over a chart kept in the deploy repository.

---

## From a registry instead

Argo CD can also read an OCI artifact: give the [OCI sink](../sinks/oci.md) the rule, and point an `Application` at the
repository.

```yaml
apiVersion: argoproj.io/v1alpha1
kind: Application
metadata:
  name: checkout
  namespace: argocd
spec:
  project: default
  source:
    repoURL: oci://ghcr.io/acme/checkout-config
    targetRevision: production        # a tag, or a digest such as sha256:...
    path: config
  destination:
    server: https://kubernetes.default.svc
    namespace: checkout
```

- **`targetRevision`** is the moving tag of the environment, or a digest to pin a sync.
- **`path`** is varTrack's `base_path` and `destination_template` inside the artifact.
- **The registry's login** is a repository of type `oci` in Argo CD, with the user name and token of a registry
  account that may pull.
