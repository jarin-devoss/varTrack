# Feed Terraform from a Git repository

Terraform reads its variables from files. varTrack's [Git sink](../sinks/git.md) commits a `.tfvars` file next to the
`.tf` files, and whatever already runs Terraform for that repository (a CI job, Atlantis, HCP Terraform) plans and
applies the commit:

```text
config file in Git  ->  varTrack  ->  commit in the infrastructure repository  ->  terraform plan / apply
```

varTrack does not run Terraform and writes no `.tf` file.

## The varTrack side

```cue
datasources: [{
  git: {
    tag:       "infra"
    url:       "https://github.com/acme/infra.git"
    branch:    "main"
    base_path: "environments"                          // nothing is written outside it
    token: {ref: {path: "git/infra", key: "token"}}    // may push to this repository
  }
}]

rules: [{
  platform:             "github"
  datasource:           "git-infra"
  repositories:         ["acme/checkout"]              // exactly one
  file_name:            "terraform.yaml"
  file_format:          "tfvars"                       // written as terraform.tfvars
  branch_map:           {main: "production", develop: "staging"}
  destination_template: "checkout/{env}"
}]
```

A push to `main` of `acme/checkout` with this `terraform.yaml`:

```yaml
replicas: 3
image_tag: "1.4.2"
zones: [eu-west-1a, eu-west-1b]
tags:
  team: checkout
```

commits `environments/checkout/production/terraform.tfvars` to `acme/infra`:

```hcl
replicas = 3
image_tag = "1.4.2"
zones = [
  "eu-west-1a",
  "eu-west-1b",
]
tags = {
  team = "checkout"
}
```

A source file that is already `terraform.tfvars` needs no `file_format`, and is committed byte for byte.

## The Terraform side

Declare the variables once, in `environments/checkout/<env>/`:

```hcl
variable "replicas"  { type = number }
variable "image_tag" { type = string }
variable "zones"     { type = list(string) }
variable "tags"      { type = map(string) }
```

Terraform loads `terraform.tfvars` from the folder it runs in without being told.

## Have a person review first

With `push_branch: "vartrack/{env}"` on the datasource, varTrack commits to that branch instead of `main`. Open a pull
request from it, so the plan is read before anything is applied. varTrack does not open the pull request: your pipeline
or a person does.

## Rules to follow

- **Every top-level key is a variable name.** `app.name` or `1st` cannot be one, and the sync fails naming the key.
- **No secrets.** A file with a resolved `@secret` field is [refused](../sinks/git.md#secrets). Let Terraform read secrets
  from your secret manager.
- **Edits by hand are reported.** The [drift check](../sinks/git.md#drift-pruning-and-edits-by-hand) reads the branch
  written to, and says who changed the file.
