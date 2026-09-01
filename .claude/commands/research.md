---
description: Run the omnigent-research multi-agent pipeline (researcher + critic) on a topic
argument-hint: topic="<your topic>" [rounds=N]
allowed-tools: Bash(omni run:*), Bash(cd:*)
---

You are launching the `omnigent-research` project's multi-agent pipeline
(an orchestrator that delegates to a `researcher` sub-agent, then runs a
bounded critique/revise loop against a `critic` sub-agent — see
`/Users/nehagaba/omnigent-research/config.yaml` and
`skills/critique-loop/SKILL.md` for how it actually works).

## Parse the arguments

Raw arguments: $ARGUMENTS

- `topic="..."` (required) — the research topic. If the user just typed a
  topic with no `topic=`/`rounds=` key at all (e.g. `/research AI agents in
  2026`), treat the whole argument string as the topic.
- `rounds=N` (optional, default 10) — max critique/revise rounds. Only
  include an override note in the dispatch message below if this differs
  from 10; the skill's own default cap is already 10.

## Run it

Run this exact command via Bash, with a long timeout (at least 600000ms —
a full run with several revision rounds can take several minutes) since it
blocks until the whole pipeline finishes:

```
cd /Users/nehagaba/omnigent-research && omni run . -p "<topic>[. Use a maximum of <rounds> critique rounds instead of the skill's default cap of 10, if rounds was overridden.]"
```

Tell the user before running that this will take a few minutes. Once the
command completes, show its full output back to the user verbatim, in a
code block — it already contains the complete final report and the
round-by-round critique log. Do not summarize, shorten, or paraphrase it.
