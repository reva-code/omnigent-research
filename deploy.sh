#!/usr/bin/env bash
# Builds, pushes, and deploys this project to whatever Kubernetes cluster
# your current `kubectl` context points at — the one-command version of the
# manual steps in README.md, for anyone deploying their OWN independent copy
# of this project (own cluster, own registry, own secrets).
#
# Usage:
#   ./deploy.sh <your-registry>/<your-namespace>
#
# Example (Docker Hub):
#   ./deploy.sh docker.io/yourusername
# Example (GitHub Container Registry):
#   ./deploy.sh ghcr.io/yourusername
#
# Prerequisites this script assumes are already done (see README.md):
#   - You're logged in to the registry (`docker login ...`)
#   - `kubectl` is pointed at YOUR cluster (`kubectl config current-context`)
#   - You've created the namespace + langfuse-creds Secret from your own
#     .env (see README.md step 3) — this script does not touch secrets

set -euo pipefail

if [ $# -ne 1 ]; then
  echo "Usage: $0 <your-registry>/<your-namespace>" >&2
  echo "Example: $0 docker.io/yourusername" >&2
  exit 1
fi

REGISTRY="$1"
DASHBOARD_IMAGE="${REGISTRY}/omnigent-dashboard:latest"
OMNIGENT_IMAGE="${REGISTRY}/omnigent-server:latest"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

echo "==> Building images"
docker build -t "$DASHBOARD_IMAGE" -f "$SCRIPT_DIR/dashboard/Dockerfile" "$SCRIPT_DIR/dashboard"
docker build -t "$OMNIGENT_IMAGE" -f "$SCRIPT_DIR/Dockerfile.omnigent" "$SCRIPT_DIR"

echo "==> Pushing images to $REGISTRY"
docker push "$DASHBOARD_IMAGE"
docker push "$OMNIGENT_IMAGE"

echo "==> Applying namespace + RBAC"
kubectl apply -f "$SCRIPT_DIR/k8s/namespace.yaml"
kubectl apply -f "$SCRIPT_DIR/k8s/dashboard-rbac.yaml"

echo "==> Applying Omnigent server (image: $OMNIGENT_IMAGE)"
sed "s#\${OMNIGENT_IMAGE}#${OMNIGENT_IMAGE}#g" "$SCRIPT_DIR/k8s/omnigent-deployment.yaml" | kubectl apply -f -
kubectl apply -f "$SCRIPT_DIR/k8s/omnigent-service.yaml"

echo "==> Applying dashboard (image: $DASHBOARD_IMAGE)"
sed "s#\${DASHBOARD_IMAGE}#${DASHBOARD_IMAGE}#g" "$SCRIPT_DIR/k8s/deployment.yaml" | kubectl apply -f -
kubectl apply -f "$SCRIPT_DIR/k8s/service.yaml"

echo "==> Waiting for rollout"
kubectl rollout status deployment/omnigent-server -n omnigent-research --timeout=180s
kubectl rollout status deployment/omnigent-dashboard -n omnigent-research --timeout=90s

echo "==> Done. Dashboard Service:"
kubectl get svc omnigent-dashboard -n omnigent-research
