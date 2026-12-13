# Git Sink

varTrack commits files to a Git repository. Argo CD, a Terraform pipeline, Atlantis or anything else that reads Git picks them up from there.

```
acme/checkout  ──push──▶  varTrack  ──commit──▶  acme/deploy  ◀──reads──  Argo CD
  values.yaml                                      apps/checkout/production/values.yaml
```

varTrack writes the **values**. The `Application`, the chart and Terraform's `.tf` files are written once by a person and stay in the deploy repository.

---

## Configuration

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

A push to `main` of `acme/checkout` commits `apps/checkout/production/values.yaml` to `acme/deploy`:

```
varTrack: github/git-deploy production from acme/checkout@1a2b3c4

Vartrack-Source: acme/checkout@1a2b3c4d5e6f...
Vartrack-Rule: github/git-deploy
Vartrack-Tenant: default
```

`Vartrack-Source` names the commit that was applied: after a push, the
[newest commit of the branch](../concepts/index.md#a-push-applies-the-newest-commit-of-its-branch), which can be newer
than the pushed one.

### Datasource settings

All of them belong to the datasource, in `config.cue`. A rule or a tenant's `bundle.json` chooses only `destination_template` and `file_format`.

| Field | |
|---|---|
| `url` | The repository written to, `https://…`, with no user name in it. Required |
| `branch` | The branch committed to; it must exist. `{env}` is the environment. Required |
| `push_branch` | Commit to this branch instead, so a person can review before it reaches `branch`. Created from `branch` when missing |
| `base_path` | The folder nothing is written outside of |
| `token` | A token that may push to the repository. Required |
| `author_name`, `author_email` | Who the commits are by (default `varTrack <vartrack@localhost>`) |
| `commit_message` | The first line: `{env}`, `{rule}`, `{tenant}` and `{source}` only |
| `commit_body` | Added to every commit, such as `[skip ci]` |
| `insecure_skip_verify` | Allow `http://`, and do not check the certificate |
| `timeout` | The longest one git command may take (default 5 minutes) |

A second repository is a second datasource (`tag`).

---

## What is written

- **The file under its own name**, in the folder `base_path` + `destination_template`.
- **In its own format**, or the one [`file_format`](../configuration/formats.md#converting-a-file-file_format) names. As it is in Git, byte for byte, when nothing changed it; else rendered, keeping numbers, booleans and lists ([What a file sink writes](../configuration/formats.md#what-a-file-sink-writes)).
- **One commit per environment**, after every file of the sync succeeded. A file that fails means nothing is pushed.
- **No commit when nothing changed.** The sync reports `written: 0`.
- A push refused because the branch moved is made again on the new tip, up to five times. A protected branch, a branch that requires signed commits, a token without permission and a server hook fail at once, with that reason. Commits are not signed.

Terraform reads `.tfvars`: name the source file `terraform.tfvars`, or set `file_format: "tfvars"`.

---

## Argo CD

Point Argo CD at the folders with one `ApplicationSet` that an administrator owns. A new environment folder becomes a new `Application` with nobody writing one:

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

!!! warning "varTrack never writes an `Application`"
    Whoever can write an `Application` chooses its project, cluster and namespace. Argo CD's own guidance is that only administrators create `ApplicationSets`. varTrack commits values into folders that an administrator's `ApplicationSet` already reads, so someone who can push config cannot move a workload somewhere else.

[The full demo](../guides/full-demo.md) runs this on k3s, with an `ApplicationSet` over a chart kept in the deploy repository.

---

## Safety

A rule is **refused when it loads**, with the reason in the log and the web UI, when:

- it names more than one repository in `repositories`, or a pattern;
- it has several environments and `{env}` is in neither `destination_template` nor the branch written to;
- its folder would be the repository's root, leave `base_path`, or be one that git or a CI system reads (`.git…`, `.github`, `.gitlab-ci.yml`);
- the repository and branch written to are read by any rule: the two would feed each other;
- another git rule writes the same folder of the same branch;
- the datasource has no token, or its URL is not `https://`.

A symbolic link or submodule in the repository is never written through. The token is used for the datasource's URL only, is never part of a URL or a command line, and no other token takes its place.

### Secrets

A file with a resolved `@secret` field is **refused**, naming the fields: a secret committed to Git stays in its history, even after a later commit removes it. Use a secrets operator in the cluster for secrets.

varTrack knows a secret by the file's CUE schema: a field marked `@secret` there. An `@secret(...)` text in a field the
schema does not mark is not fetched, and is committed as it is written in the source repository.

---

## Drift, pruning and edits by hand

- The [drift check](../concepts/drift-detection.md) reads the branch written to. When someone changed a file by hand, it says who, and in which commit.
- `self_heal: true` commits Git's values over a hand edit. It is off unless the rule says.
- With [pruning](../concepts/sync-strategies.md#what-prune-deletes), a file the rule no longer reads is deleted, unless someone changed it since varTrack wrote it.
- Files a person keeps in the same folder are neither read nor deleted.
- A changed `destination_template` leaves the old folder in place; the sync says so.
