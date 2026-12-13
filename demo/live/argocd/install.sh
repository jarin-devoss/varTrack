#!/bin/sh
# Installs Argo CD (core: no API server or web UI) on the demo's k3s and applies applicationset.yaml. Runs in the k3s
# image, for its kubectl, after live-seed has made the deploy repository and Argo CD's read token. Safe to run again.
set -eu

export KUBECONFIG=/live-state/kubeconfig
VERSION=v3.1.16

echo "installing Argo CD ${VERSION} ..."
kubectl create namespace argocd --dry-run=client -o yaml | kubectl apply -f -
kubectl apply -n argocd --server-side --force-conflicts \
    -f "https://raw.githubusercontent.com/argoproj/argo-cd/${VERSION}/manifests/core-install.yaml" >/dev/null

# Gitea runs beside the cluster, on the Compose network: give its name inside the cluster.
ip=$(ping -c 1 -W 2 gitea | sed -n '1s/^[^(]*(\([0-9.]*\)).*/\1/p')
[ -n "$ip" ] || { echo "gitea's address was not found" >&2; exit 1; }
kubectl apply -n argocd -f - <<EOF
apiVersion: v1
kind: Service
metadata: {name: gitea}
spec:
  ports: [{port: 3000}]
---
apiVersion: v1
kind: Endpoints
metadata: {name: gitea}
subsets:
  - addresses: [{ip: ${ip}}]
    ports: [{port: 3000}]
EOF

kubectl create secret generic deploy-repo -n argocd --dry-run=client -o yaml \
    --from-literal=type=git \
    --from-literal=url=http://gitea:3000/vartrack-demo/deploy.git \
    --from-literal=username=demo-admin \
    --from-file=password=/live-state/git-sink/argocd-token \
    | kubectl label --local -f - argocd.argoproj.io/secret-type=repository -o yaml \
    | kubectl apply -f -

kubectl rollout status -n argocd deployment/argocd-repo-server --timeout=600s
kubectl rollout status -n argocd deployment/argocd-applicationset-controller --timeout=600s
kubectl apply -f /live/argocd/applicationset.yaml
echo "Argo CD is watching vartrack-demo/deploy"
