# omnigent-research

A two-agent research pipeline — a **researcher** that searches the web and
writes a report, and a **critic** that reviews it and sends it back for
revisions (up to 10 rounds) — built as a native [Omnigent](https://github.com)
multi-agent bundle, traced live in [Langfuse](https://langfuse.com), and
shown on a live dashboard. Runs entirely in Kubernetes.

This is written so **anyone can deploy their own independent copy** — your
own cluster, your own secrets, your own Claude subscription. Nothing here
depends on any other deployment; there is no shared central instance.

## What you'll need

- **Docker**, installed and running.
- **`kubectl`**, pointed at a Kubernetes cluster you control. Any of these
  work:
  - A cloud VM running [k3s](https://k3s.io) (cheapest — a single small VM,
    `curl -sfL https://get.k3s.io | sh -`, takes a couple of minutes).
  - A managed cluster (GKE / EKS / AKS / DOKS).
  - `kind` on your own machine, for local testing only (see
    `k8s/kind-config.yaml` — not suitable for anything beyond your own
    laptop, since it's not reachable by anyone else).
- **A container registry** you can push to (Docker Hub, GitHub Container
  Registry, etc.) and are logged in to (`docker login ...`).
- **A Langfuse account** (free tier at cloud.langfuse.com, or self-hosted) —
  for tracing/cost data.
- **A Claude subscription**, with the `claude` CLI installed, so you can run
  `claude setup-token` (see step 2 below). Every research run this
  deployment executes uses *your own* subscription's usage — it does not use
  a shared pay-per-token API key, and does not use anyone else's account.

## Setup

### 1. Get the code and your own `.env`

```
cp .env.example .env
```

Open `.env` and fill in every value — see the comments in `.env.example`
for exactly where each one comes from (Langfuse dashboard, `claude
setup-token`, and a username/password you choose yourself). **Never commit
`.env`** — it's already git-ignored.

### 2. Get your Claude Code OAuth token

In a real terminal, on any machine with a browser:

```
claude setup-token
```

Approve it in the browser that opens. Paste the printed token into
`.env` as `CLAUDE_CODE_OAUTH_TOKEN`. This is what lets Omnigent spawn real
`claude` processes inside a container with no interactive login available —
authenticated against your actual subscription, not a separate API key.

### 3. Create the namespace, RBAC, and your Secret

```
kubectl apply -f k8s/namespace.yaml
kubectl create secret generic langfuse-creds --from-env-file=.env -n omnigent-research
kubectl apply -f k8s/dashboard-rbac.yaml
```

The Secret is always created imperatively from your own `.env` like this —
never written into a committed YAML file.

### 4. Build, push, and deploy

```
./deploy.sh <your-registry>/<your-namespace>
```

Example: `./deploy.sh docker.io/yourusername`. This builds both images,
pushes them to your registry, and applies every manifest (substituting your
image names in automatically). See `deploy.sh` itself if you'd rather run
these steps by hand.

### 5. Find your dashboard's address

```
kubectl get svc omnigent-dashboard -n omnigent-research
```

- If your Service is `NodePort` (the default in `k8s/service.yaml`): reach
  it at `<your-node's-IP>:30080`.
- If you changed it to `LoadBalancer` for a cloud cluster: `kubectl get svc`
  shows an `EXTERNAL-IP` — use that instead, same port.

Open that address in a browser. Type a topic into "Start Research" and
watch the flow diagram, timeline, and report build live.

## A note on exposure

None of this deployment adds authentication in front of the dashboard
itself (Omnigent's own login is separate and only guards Omnigent's API,
not the dashboard UI). Anyone who can reach the address above can view runs
and trigger new ones. For anything beyond a small trusted team on a private
network, put this behind a VPN, an IP allowlist, or a reverse proxy with
its own auth — don't expose it directly to the open internet as-is.

## Project layout

```
config.yaml                  orchestrator agent (dispatches researcher -> critique loop)
agents/researcher/           researcher sub-agent + its search/fetch scripts
agents/critic/               critic sub-agent (structured JSON verdicts)
skills/critique-loop/        the bounded revise/critique loop, as an Omnigent skill
.claude/commands/research.md a Claude Code slash command that triggers a run
dashboard/                   live web dashboard (polls Omnigent, reads Langfuse, serves the UI)
k8s/                         all Kubernetes manifests
Dockerfile.omnigent          the Omnigent server+runner image
deploy.sh                    one-command build/push/deploy for your own registry+cluster
```

## Troubleshooting

- **`omni run` can't find search.py/fetch.py** — the researcher's prompt
  hardcodes an absolute path (rewritten to `/app/...` at image build time by
  `Dockerfile.omnigent`'s `sed` step). This only matters if you're running
  the bundle directly on a machine outside Docker (`omni run .`) — in that
  case the path in `agents/researcher/config.yaml` needs to match wherever
  you actually cloned this repo.
- **Dashboard shows 0 sessions despite runs happening** — check
  `OMNIGENT_USERNAME`/`PASSWORD` in your `.env` match the identity actually
  running `omni run` (usually the same account as
  `OMNIGENT_ACCOUNTS_INIT_ADMIN_USERNAME`). Admin status alone does not make
  every session visible — only sessions that account owns or was granted
  access to.
- **`/start` fails with "could not find the omnigent-server pod"** — check
  `kubectl get pods -n omnigent-research -l app=omnigent-server` shows a
  running pod, and that `k8s/dashboard-rbac.yaml` was applied.
