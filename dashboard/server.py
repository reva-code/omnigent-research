#!/usr/bin/env python3
"""
Live dashboard for this project. Same visual design as workflow-system's
original subprocess-pipeline dashboard (web/index.html, served by
core/ui_server.py — this project's sibling before this bundle was split out
into its own standalone folder) — index.html is reused byte-for-byte
unchanged, since its JS only depends on the event vocabulary below, not on
how those events are produced.

What's different: the old pipeline published events from in-process Python
code (core/events.py's EventBus) as the researcher/critic/omnigent modules
ran. This pipeline runs entirely inside Omnigent's own server — there is no
in-process code to hook into — so this server instead POLLS Omnigent's
local REST API (http://127.0.0.1:6767) every few seconds for the latest
`workflow_research` session and its child sessions/items, and translates
what it finds into the same event shapes the dashboard already understands
(run_started / agent_status / agent_action / critique / run_finished).

Consequences of that difference, so they don't come as a surprise later:
  - Updates arrive on a ~2s poll, not instantly on publish.
  - No system_info panel data is available from Omnigent's REST API, so that
    panel simply stays hidden (the dashboard's JS already handles that
    gracefully).

Single-run, no history: this dashboard only ever tracks the MOST RECENT
`workflow_research` session. The moment a newer one appears, the event bus's
backlog is wiped and a fresh `run_started` is published — the browser (open
or freshly loaded) clears every panel (cards, flow diagram, timeline,
preview) and starts over. There's no history page; nothing about a finished
run is persisted once a newer one starts.

Langfuse tracing: turns out Omnigent's own REST API DOES expose real
cost/token data per session (`total_cost_usd` / `usage_by_model` on
GET /v1/sessions/{id}) — confirmed by inspecting a full session dump, not
assumed. So this poller also pushes a real Langfuse trace per run: one root
span (the orchestrator) with one child span per sub-agent session
(researcher, critic-round-N), each carrying real usage/cost, using
Langfuse v4's `start_observation`/`.update()`/`.end()` (not the
`start_as_current_observation` context-manager style the old pipeline used,
since we're reconstructing spans from polled historical data rather than
wrapping a live call). Credentials come from `.env` (same Langfuse project
as workflow-system/.env); tracing silently no-ops if unset, same posture as
the old pipeline's core/observability.py.

Loopback-only by default (no auth on this server, so that's a deliberate
choice, not an oversight) — set DASHBOARD_HOST=0.0.0.0 to accept connections
from outside the machine/container (see k8s/deployment.yaml). Requires
`langfuse`, `python-dotenv`, and `requests`
in addition to the stdlib (the original ../../core/ui_server.py had no such
need) — `requests` is used only for reading data back from Langfuse's own
public API (see _langfuse_read_observation); Omnigent's API still goes
through plain urllib, unchanged.
"""
import itertools
import json
import os
import queue
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

import requests
import webbrowser
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

_PORT_RANGE = range(8865, 8885)  # separate range from the old pipeline's 8765-8785
_WEB_DIR = Path(__file__).parent / "web"
_INDEX_PATH = _WEB_DIR / "index.html"
# Local dev default is 127.0.0.1 (Omnigent running on the same machine). In a
# K8s pod, Omnigent still runs on the host Mac, not in the cluster — set
# OMNIGENT_API to something the pod can actually reach the host through (e.g.
# http://host.docker.internal:6767 for kind/Docker Desktop on Mac).
_OMNIGENT_API = os.environ.get("OMNIGENT_API", "http://127.0.0.1:6767")
_AGENT_NAME = "workflow_research"
_POLL_INTERVAL_S = 2


# ---- tiny in-process event bus (same shape as ../../core/events.py) -------

class EventBus:
    def __init__(self, backlog_size: int = 500):
        self._lock = threading.Lock()
        self._backlog = deque(maxlen=backlog_size)
        self._subscribers: dict[str, "queue.Queue[dict]"] = {}
        self._seq = itertools.count(1)
        self._sub_ids = itertools.count(1)

    def publish(self, event_type: str, **fields) -> dict:
        event = {"seq": next(self._seq), "ts": time.time(), "type": event_type, **fields}
        with self._lock:
            self._backlog.append(event)
            subs = list(self._subscribers.items())
        for sub_id, q in subs:
            try:
                q.put_nowait(event)
            except queue.Full:
                pass
        return event

    def reset(self) -> None:
        """Drop the backlog so a freshly-loaded browser tab doesn't replay a
        previous run's events. Live subscribers aren't touched here — they
        get the frontend-reset signal via the next run_started event."""
        with self._lock:
            self._backlog.clear()

    def subscribe(self, replay: bool = True):
        q: "queue.Queue[dict]" = queue.Queue(maxsize=2048)
        sub_id = str(next(self._sub_ids))
        with self._lock:
            if replay:
                for event in self._backlog:
                    q.put_nowait(event)
            self._subscribers[sub_id] = q
        return sub_id, q

    def unsubscribe(self, sub_id: str) -> None:
        with self._lock:
            self._subscribers.pop(sub_id, None)


_bus = EventBus()


# ---- Langfuse (real cost/token tracing, reconstructed from polled data) ---

_langfuse = None
_langfuse_checked = False


def _get_langfuse():
    """Return the Langfuse client singleton, or None if not configured.
    Mirrors ../../core/observability.py's get_client() posture: silently
    no-ops (never raises) when credentials are unset or init fails."""
    global _langfuse, _langfuse_checked
    if _langfuse_checked:
        return _langfuse
    _langfuse_checked = True

    pub = os.getenv("LANGFUSE_PUBLIC_KEY")
    sec = os.getenv("LANGFUSE_SECRET_KEY")
    if not pub or not sec:
        print("[dashboard] LANGFUSE_PUBLIC_KEY/SECRET_KEY not set — tracing disabled", file=sys.stderr)
        return None
    try:
        from langfuse import Langfuse
        _langfuse = Langfuse(
            public_key=pub,
            secret_key=sec,
            host=os.getenv("LANGFUSE_HOST") or os.getenv("LANGFUSE_BASE_URL", "https://cloud.langfuse.com"),
        )
        print("[dashboard] Langfuse tracing enabled", file=sys.stderr)
    except Exception as e:
        print(f"[dashboard] Langfuse init failed, tracing disabled: {e}", file=sys.stderr)
    return _langfuse


def _langfuse_read_observation(observation_id: str):
    """Read a single observation back from Langfuse's own public API — this
    is what the dashboard actually DISPLAYS (separate from what we export
    TO Langfuse). Returns (model, cost, tokens, duration_s) or None.

    Confirmed empirically that Langfuse only makes an observation queryable
    once its span has been ended (OTel exports on span-end, not on
    attribute updates) — a still-running span 404s here. That's expected,
    not an error: the caller just keeps retrying on later polls until it
    appears, which is why this function is cheap to call repeatedly and
    silent on failure."""
    pub = os.getenv("LANGFUSE_PUBLIC_KEY")
    sec = os.getenv("LANGFUSE_SECRET_KEY")
    if not pub or not sec:
        return None
    host = os.getenv("LANGFUSE_HOST") or os.getenv("LANGFUSE_BASE_URL", "https://cloud.langfuse.com")
    try:
        resp = requests.get(
            f"{host}/api/public/observations/{observation_id}",
            auth=(pub, sec), timeout=10,
        )
        if resp.status_code != 200:
            return None
        d = resp.json()
    except Exception:
        return None

    usage = d.get("usage") or {}
    tokens = (usage.get("input") or 0) + (usage.get("output") or 0)
    duration = None
    start, end = d.get("startTime"), d.get("endTime")
    if start and end:
        try:
            from datetime import datetime
            fmt = "%Y-%m-%dT%H:%M:%S.%fZ"
            duration = (datetime.strptime(end, fmt) - datetime.strptime(start, fmt)).total_seconds()
        except Exception:
            duration = None
    return d.get("model"), d.get("calculatedTotalCost") or 0.0, tokens, duration


def _dominant_usage(usage_by_model: dict) -> tuple[str | None, dict, float]:
    """Pick the model with the most total_tokens from a session's
    usage_by_model breakdown (sessions here use exactly one model in
    practice, but this is defensive if that ever isn't true). Returns
    (model_name, usage_details, cost_details_total) — usage_details keys
    match the style claude_cli.py already uses elsewhere in this project."""
    if not usage_by_model:
        return None, {}, 0.0
    model, usage = max(usage_by_model.items(), key=lambda kv: kv[1].get("total_tokens", 0))
    usage_details = {
        k: v for k, v in {
            "input": usage.get("input_tokens"),
            "output": usage.get("output_tokens"),
            "cache_read_input_tokens": usage.get("cache_read_input_tokens"),
            "cache_creation_input_tokens": usage.get("cache_creation_input_tokens"),
        }.items() if isinstance(v, (int, float))
    }
    return model, usage_details, usage.get("total_cost_usd", 0.0)


# ---- Omnigent auth ---------------------------------------------------------
#
# Omnigent's server requires a real login once it's running in "accounts"
# mode (confirmed directly: unauthenticated requests to /v1/sessions return
# 401 there). The dashboard logs in ONCE, as its own dedicated service
# account (not a real person's login), and reuses that token — this is the
# "dashboard authenticates as one fixed identity" scope: whoever has the
# dashboard's port sees whatever that one account can see (here: an admin
# account, so everything — same visibility as before accounts mode existed).
# Credentials come from env vars (OMNIGENT_USERNAME/PASSWORD), same posture
# as the Langfuse keys — never hardcoded, silently skips auth if unset (so
# this still works unmodified against a plain non-accounts Omnigent server).

_omnigent_token: str | None = None


def _omnigent_login() -> str | None:
    global _omnigent_token
    user = os.environ.get("OMNIGENT_USERNAME")
    pw = os.environ.get("OMNIGENT_PASSWORD")
    if not user or not pw:
        return None
    body = json.dumps({"username": user, "password": pw}).encode("utf-8")
    req = urllib.request.Request(
        f"{_OMNIGENT_API}/auth/login", data=body,
        headers={"Content-Type": "application/json"}, method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read())
        _omnigent_token = data["token"]
        print(f"[dashboard] logged in to Omnigent as {user!r}", file=sys.stderr)
    except Exception as e:
        print(f"[dashboard] Omnigent login failed for {user!r}: {e}", file=sys.stderr)
        _omnigent_token = None
    return _omnigent_token


def _api_get(path: str) -> dict:
    def _do_request() -> dict:
        req = urllib.request.Request(f"{_OMNIGENT_API}{path}")
        if _omnigent_token:
            req.add_header("Authorization", f"Bearer {_omnigent_token}")
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read())

    try:
        return _do_request()
    except urllib.error.HTTPError as e:
        if e.code == 401 and _omnigent_login() is not None:
            return _do_request()  # one retry with a fresh token
        raise


# ---- trigger a new run (teammate self-serve, zero local install) ---------
#
# The REST API can't start a session for this project's agent: it's an
# ad-hoc directory bundle (`omni run /app`), not a durably-registered agent
# with an agent_id (confirmed: SessionCreateRequest requires one, and our
# agent doesn't show up in /v1/agents on either the Mac or in-cluster
# server). The one proven path is `kubectl exec <omnigent-server pod> --
# omni run /app -p "<topic>"` — so the dashboard does that exec itself,
# server-side, using its own ServiceAccount (k8s/dashboard-rbac.yaml),
# meaning a teammate only ever needs the dashboard's URL, never kubectl.

_K8S_NAMESPACE = os.environ.get("POD_NAMESPACE", "omnigent-research")
_SA_DIR = "/var/run/secrets/kubernetes.io/serviceaccount"


def _kubectl_base_args() -> list[str] | None:
    """Prefix for every kubectl call, authenticated via this pod's own
    mounted ServiceAccount token. kubectl has no automatic in-cluster mode
    the way client libraries (e.g. the Python kubernetes client) do — the
    API server address, CA, and token must be passed explicitly. Returns
    None outside a pod (e.g. local dev), so /start can report a clear error
    instead of a confusing kubectl failure."""
    token_path = os.path.join(_SA_DIR, "token")
    ca_path = os.path.join(_SA_DIR, "ca.crt")
    if not os.path.exists(token_path):
        return None
    with open(token_path) as f:
        token = f.read().strip()
    return [
        "kubectl",
        "--server=https://kubernetes.default.svc",
        f"--certificate-authority={ca_path}",
        f"--token={token}",
        "-n", _K8S_NAMESPACE,
    ]


def _find_omnigent_pod(base: list[str]) -> str | None:
    try:
        result = subprocess.run(
            base + ["get", "pods", "-l", "app=omnigent-server",
                     "-o", "jsonpath={.items[0].metadata.name}"],
            capture_output=True, text=True, timeout=10,
        )
    except (subprocess.SubprocessError, OSError):
        return None
    name = result.stdout.strip()
    return name if result.returncode == 0 and name else None


def _trigger_research(topic: str) -> tuple[bool, str]:
    """Starts a new run against the shared in-cluster Omnigent server. Always
    list-based subprocess args — topic is its own argv element, never
    shell-interpolated — so arbitrary topic text (quotes, `;`, backticks,
    etc.) can't inject a second command. Fires and returns immediately
    (Popen, not run): the existing poll loop picks up the new session on its
    own once Omnigent creates it, same as a locally-triggered run."""
    base = _kubectl_base_args()
    if base is None:
        return False, "not running in-cluster (no ServiceAccount token found)"
    pod = _find_omnigent_pod(base)
    if pod is None:
        return False, "could not find the omnigent-server pod (check RBAC / labels)"
    cmd = base + ["exec", pod, "--", "omni", "run", "/app", "-p", topic]
    try:
        subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError as e:
        return False, f"failed to launch kubectl exec: {e}"
    return True, f"started against pod {pod}"


def _short(value, limit: int = 200) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _extract_text(item: dict) -> str:
    content = item.get("content")
    if isinstance(content, list):
        return "".join(
            c.get("text", "") for c in content
            if isinstance(c, dict) and c.get("type") in ("output_text", "input_text")
        )
    return ""


def _parse_critic_verdict(text: str):
    candidate = text.strip()
    if candidate.startswith("```"):
        lines = candidate.splitlines()
        candidate = "\n".join(lines[1:-1]) if len(lines) > 2 else candidate
    try:
        data = json.loads(candidate)
    except (json.JSONDecodeError, ValueError):
        return None
    return data if isinstance(data, dict) and "approved" in data else None


# ---- polling / translation (single current run, no history) ---------------

class _RunState:
    def __init__(self, session_id: str, topic: str):
        self.session_id = session_id
        self.topic = topic
        self.seen_item_ids: dict[str, set] = {}
        self.child_status: dict[str, str] = {}
        self.finished = False
        self.lf_root_span = None  # Langfuse span for the orchestrator/root
        self.lf_child_spans: dict[str, object] = {}  # child session id -> span
        self.lf_ended: set = set()  # child session ids whose span has been .end()'d
        # What the dashboard DISPLAYS, keyed "root" or child session id ->
        # (model, cost, tokens, duration_s), populated only once read back
        # successfully from Langfuse's own API (see _langfuse_read_observation) —
        # this is deliberately NOT the same data we export TO Langfuse.
        self.lf_display_cache: dict[str, tuple] = {}


def _start_run(session: dict) -> _RunState:
    """A new (or newer) run was detected — wipe the backlog so any freshly
    loaded browser tab starts clean, and publish run_started so any already
    open tab resets its own state too (see index.html's handleEvent)."""
    topic = session.get("title") or "Research run"
    _bus.reset()
    state = _RunState(session["id"], topic)
    _bus.publish(
        "run_started",
        topic=topic,
        omni=True,
        max_rounds=10,
        agents=[
            {"name": "researcher", "role": "Research Specialist"},
            {"name": "critic", "role": "Critic"},
        ],
    )
    lf = _get_langfuse()
    if lf is not None:
        trace_name = f"workflow_research: {topic}"
        # as_type MUST be "generation" (or "embedding"), not "agent" — found
        # by reading Langfuse v4's own SDK source: LangfuseObservationWrapper
        # .update() only attaches usage_details/cost_details when the
        # observation type is generation-like; for "agent"/"span"/other
        # types those fields are silently dropped. Confirmed with an
        # isolated repro against the real API before fixing this everywhere.
        state.lf_root_span = lf.start_observation(
            name=trace_name, as_type="generation", input={"topic": topic},
        )
        # The trace-level display name (shown in Langfuse's traces list)
        # isn't reliably inherited from the root span's own name once
        # children are nested under it — confirmed by checking a real trace
        # via Langfuse's API, where the list showed a child's name instead.
        # Setting this explicit OTel attribute (Langfuse's documented
        # convention, not a private hack) is the correct fix; it may still
        # not always take (open question, not chased further — cosmetic).
        state.lf_root_span._otel_span.set_attribute("langfuse.trace.name", trace_name)
    return state


def _poll_loop():
    current: _RunState | None = None
    while True:
        try:
            sessions = _api_get("/v1/sessions").get("data", [])
            candidates = [s for s in sessions if s.get("agent_name") == _AGENT_NAME]
            if candidates:
                latest = max(candidates, key=lambda s: s.get("created_at", 0))
                if current is None or current.session_id != latest["id"]:
                    current = _start_run(latest)
                # Keep polling a little past "finished": the root span only
                # gets .end()'d the moment we detect finish, and Langfuse
                # doesn't have anything queryable for it until a poll or two
                # AFTER that — stopping immediately on state.finished (the
                # original bug) meant the root node's real numbers never
                # populated, since nothing ever asked Langfuse for them again.
                if not current.finished or "root" not in current.lf_display_cache:
                    _poll_run(latest, current)
        except (urllib.error.URLError, OSError):
            pass  # omnigent server not reachable yet — keep trying
        except Exception as e:
            print(f"[dashboard] poll error: {e}", file=sys.stderr)
        time.sleep(_POLL_INTERVAL_S)


def _poll_run(session: dict, state: _RunState):
    sid = state.session_id

    # Root node display: the orchestrator's span only ends once the whole
    # run finishes (see the run-finished check below), so until then there
    # is nothing to read from Langfuse yet — show a running placeholder
    # (no numbers) rather than reusing Omnigent's numbers directly, per the
    # "details of traces need to come from Langfuse, not like this" ask.
    root_display = state.lf_display_cache.get("root")
    if root_display is None and state.finished and state.lf_root_span is not None:
        result = _langfuse_read_observation(state.lf_root_span.id)
        if result is not None:
            state.lf_display_cache["root"] = result
            root_display = result
    if root_display is not None:
        model, cost, tokens, duration = root_display
        _bus.publish(
            "session_summary", agent="orchestrator", title="orchestrator", status="done",
            model=model, cost=cost, tokens=tokens, duration=duration, root=True,
        )
    else:
        _bus.publish(
            "session_summary", agent="orchestrator", title="orchestrator",
            status="done" if state.finished else "running",
            model=None, cost=None, tokens=None, duration=None, root=True,
        )

    try:
        children = _api_get(f"/v1/sessions/{sid}/child_sessions").get("data", [])
    except Exception:
        children = []

    for child in children:
        cid = child["id"]
        tool = child.get("tool") or "agent"
        status = (
            "running" if child.get("busy")
            else "done" if child.get("current_task_status") == "completed"
            else "idle"
        )
        status_changed = state.child_status.get(cid) != status
        if status_changed:
            state.child_status[cid] = status
            _bus.publish("agent_status", agent=tool, status=status, message=child.get("session_name", ""))

        _sync_langfuse_child(state, child, status, status_changed)

        seen = state.seen_item_ids.setdefault(cid, set())
        try:
            items = _api_get(f"/v1/sessions/{cid}/items?limit=200&order=asc").get("data", [])
        except Exception:
            items = []
        for item in items:
            iid = item.get("id")
            if iid is None or iid in seen:
                continue
            seen.add(iid)
            _emit_item_event(tool, child, item)

    # Run-finished detection: was a brittle text pattern (looking for "#" or
    # "```markdown" in the orchestrator's latest message), which silently
    # never fires if the model phrases its final reply differently. Now:
    # the orchestrator's own session must be "idle" (not mid-turn/waiting on
    # a sub-agent) AND its latest assistant message must be substantial
    # (the final report + critique log is thousands of characters; the
    # short "dispatched, waiting..." status updates along the way are not,
    # and the orchestrator's session shows "idle" between those too, so
    # length is what actually distinguishes "truly done" from "waiting").
    _FINAL_REPORT_MIN_CHARS = 1500
    if not state.finished and session.get("status") == "idle":
        try:
            top_items = _api_get(f"/v1/sessions/{sid}/items?limit=20&order=desc").get("data", [])
        except Exception:
            top_items = []
        for item in top_items:
            if item.get("type") == "message" and item.get("role") == "assistant":
                text = _extract_text(item)
                if text and len(text) >= _FINAL_REPORT_MIN_CHARS:
                    state.finished = True
                    _bus.publish("run_finished", status="done", message="report complete", output=text)
                    _finish_langfuse_root(state, session, text)
                break


def _to_ns(unix_seconds) -> int | None:
    return int(unix_seconds * 1_000_000_000) if unix_seconds else None


def _sync_langfuse_child(state: _RunState, child: dict, status: str, status_changed: bool):
    """Export this child's real numbers TO Langfuse (from Omnigent, every
    poll while not yet ended), then separately decide what the dashboard
    DISPLAYS by reading back FROM Langfuse — which only has data once the
    span is ended, so a still-running child shows a running placeholder."""
    cid = child["id"]
    tool = child.get("tool") or "agent"
    title = child.get("title", tool)

    # ---- export direction: Omnigent -> Langfuse ----
    lf = _get_langfuse()
    if lf is not None and state.lf_root_span is not None and cid not in state.lf_ended:
        try:
            detail = _api_get(f"/v1/sessions/{cid}")
        except Exception:
            detail = {}
        export_model, usage_details, export_cost = _dominant_usage(detail.get("usage_by_model") or {})

        span = state.lf_child_spans.get(cid)
        if span is None:
            # as_type MUST be "generation" (or "embedding") for
            # usage_details/cost_details to actually attach — see the note
            # on the root span's creation for the full explanation.
            span = lf.start_observation(
                trace_context={"trace_id": state.lf_root_span.trace_id, "parent_span_id": state.lf_root_span.id},
                name=title,
                as_type="generation",
                model=export_model,
                input={"session_name": child.get("session_name")},
            )
            state.lf_child_spans[cid] = span

        span.update(
            model=export_model,
            usage_details=usage_details or None,
            cost_details={"total": export_cost} if export_cost else None,
            output=(child.get("last_message_preview") or "")[:2000],
        )
        if status == "done":
            span.end(end_time=_to_ns(child.get("updated_at")))
            state.lf_ended.add(cid)

    # ---- display direction: Langfuse -> dashboard ----
    display = state.lf_display_cache.get(cid)
    if display is None and cid in state.lf_ended:
        span = state.lf_child_spans.get(cid)
        if span is not None:
            result = _langfuse_read_observation(span.id)
            if result is not None:
                display = result
                state.lf_display_cache[cid] = display

    if display is not None:
        model, cost, tokens, duration = display
        _bus.publish(
            "session_summary", agent=tool, title=title, status="done",
            model=model, cost=cost, tokens=tokens, duration=duration, root=False,
        )
    else:
        _bus.publish(
            "session_summary", agent=tool, title=title, status=status,
            model=None, cost=None, tokens=None, duration=None, root=False,
        )


def _finish_langfuse_root(state: _RunState, session: dict, final_report: str):
    """`session` is the /v1/sessions LISTING entry (has updated_at) — the
    individual detail endpoint doesn't carry it, same as child sessions."""
    lf = _get_langfuse()
    if lf is None or state.lf_root_span is None:
        return
    try:
        detail = _api_get(f"/v1/sessions/{session['id']}")
    except Exception:
        detail = {}
    _, usage_details, cost = _dominant_usage(detail.get("usage_by_model") or {})
    state.lf_root_span.update(
        output=final_report[:2000],
        usage_details=usage_details or None,
        cost_details={"total": cost} if cost else None,
    )
    state.lf_root_span.end(end_time=_to_ns(session.get("updated_at")))
    lf.flush()


def _emit_item_event(tool: str, child: dict, item: dict):
    itype = item.get("type")

    if itype == "function_call":
        try:
            args = json.loads(item.get("arguments") or "{}")
        except (json.JSONDecodeError, TypeError):
            args = {}
        command = args.get("command", "")
        _bus.publish(
            "agent_action", agent=tool, status="running", action=f"shell({_short(command, 60)})",
            detail={"tool": "sys_os_shell", "input": {"command": command}, "result_excerpt": ""},
        )

    elif itype == "function_call_output":
        out = item.get("output")
        if isinstance(out, dict):
            out = out.get("stdout") or out.get("output") or ""
        _bus.publish("agent_log", agent=tool, level="info", message=_short(out, 200))

    elif itype == "message":
        text = _extract_text(item)
        if not text:
            return
        if tool == "critic" and item.get("role") == "assistant":
            verdict = _parse_critic_verdict(text)
            if verdict is not None:
                title = child.get("title", "")
                round_num = 0
                if "round-" in title:
                    try:
                        round_num = int(title.rsplit("round-", 1)[1])
                    except ValueError:
                        pass
                _bus.publish(
                    "critique", agent=tool, scope="full", round=round_num,
                    approved=verdict.get("approved", False), overall=verdict.get("overall", ""),
                    issues=verdict.get("issues", []), suggestions=verdict.get("suggestions", []),
                )
                return
        _bus.publish("agent_log", agent=tool, level="info", message=_short(text, 200))


# ---- HTTP server (mirrors ../../core/ui_server.py) -------------------------

class _Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def do_GET(self):
        if self.path == "/" or self.path == "/index.html":
            self._serve_file(_INDEX_PATH)
        elif self.path == "/events":
            self._serve_events()
        else:
            self.send_error(404)

    def do_POST(self):
        if self.path == "/start":
            self._handle_start()
        else:
            self.send_error(404)

    def _handle_start(self):
        length = int(self.headers.get("Content-Length", 0) or 0)
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            body = {}
        topic = (body.get("topic") or "").strip()
        if not topic or len(topic) > 500:
            self._json_response(400, {"ok": False, "message": "topic must be 1-500 characters"})
            return
        ok, message = _trigger_research(topic)
        self._json_response(202 if ok else 500, {"ok": ok, "message": message})

    def _json_response(self, status: int, payload: dict):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _serve_file(self, path: Path):
        try:
            body = path.read_bytes()
        except OSError:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _serve_events(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()

        sub_id, q = _bus.subscribe(replay=True)
        try:
            while True:
                try:
                    event = q.get(timeout=15)
                    payload = f"id: {event['seq']}\ndata: {json.dumps(event)}\n\n"
                except Exception:
                    payload = ": keepalive\n\n"
                self.wfile.write(payload.encode("utf-8"))
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            _bus.unsubscribe(sub_id)


def main():
    # Local dev default stays 127.0.0.1 — deliberately loopback-only, no
    # auth on this server. In a container (K8s pod), 127.0.0.1 only accepts
    # connections from inside that same container's network namespace —
    # kubelet's probes and other pods connect via the pod's real IP, which
    # gets refused otherwise (confirmed directly: this exact failure showed
    # up in `kubectl describe pod` before this was made configurable).
    # DASHBOARD_HOST=0.0.0.0 is set in k8s/deployment.yaml for that reason.
    host = os.environ.get("DASHBOARD_HOST", "127.0.0.1")
    _omnigent_login()  # proactive — avoids every process starting with one guaranteed 401
    for port in _PORT_RANGE:
        try:
            httpd = ThreadingHTTPServer((host, port), _Handler)
        except OSError:
            continue
        url = f"http://{host}:{port}/"
        threading.Thread(target=_poll_loop, daemon=True, name="omnigent-poll").start()
        print(f"[dashboard] live at {url}", file=sys.stderr)
        try:
            webbrowser.open(url)
        except Exception:
            pass
        httpd.serve_forever()
        return

    print("[dashboard] could not start (no free port in range 8865-8885)", file=sys.stderr)
    sys.exit(1)


if __name__ == "__main__":
    main()
