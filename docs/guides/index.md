# Guides

Step-by-step tasks, by who does them. Each guide links to the reference pages for the
details.

| You are | You want to | Guide |
|---|---|---|
| A team whose configuration lives in Git | Have a repository's config files synced, and check them in CI | [Onboard a config repository](onboard-a-repository.md) |
| A team running several services on varTrack | Get your own rule settings, presets and schemas | [Add a tenant](add-a-tenant.md) |
| The team running Argo CD | Have Argo CD deploy values from Git | [Feed Argo CD from a Git repository](argo-cd.md) |
| The team running Flux | Have Flux apply values from Git | [Feed Flux from a ConfigMap](flux.md), or [from an OCI artifact](flux.md#feed-flux-from-an-oci-artifact) |
| The team running Terraform | Have Terraform plan and apply values from Git | [Feed Terraform from a Git repository](terraform.md) |
| The team running varTrack | Get a deployment ready for production | [Production checklist](../operations/production-checklist.md) |
| The team running varTrack | Upgrade from v0.2.x | [Upgrading](../operations/upgrading.md) |
| Anyone | Find out why a sync did not happen, or did something unexpected | [Troubleshooting](../operations/troubleshooting.md) |
| Anyone trying varTrack | See every sink, two Git servers and rules built in layers, in the web UI | [The full demo](full-demo.md) |

New to varTrack? Start with [Getting started](../getting-started.md), then
[Configuration files](../configuration/index.md) for where each setting lives.
