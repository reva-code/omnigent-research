---
name: critique-loop
description: Run a bounded critique/revise loop between the researcher and critic sub-agents until the critic approves the report or a safety cap of rounds is reached. Use after the researcher's first report is in hand, before presenting anything to the user.
---

# critique-loop — bounded researcher/critic revision loop

You already have the researcher's report (either the opening ANSWER-mode
report, or the latest revision). This skill drives the critique/revise
rounds that follow, up to a safety cap, then hands back the final report
plus a round-by-round log.

## Safety cap

**Maximum 10 rounds.** If round 10's critique still isn't approved, stop
anyway and treat the round-10 draft as the final "best effort" report —
never loop indefinitely.

## Procedure

For `round_number` starting at 1:

1. Dispatch the current report to `critic` via `sys_session_send`. Give it a
   fresh title each round (e.g. `<topic-slug>-critic-round-<N>` — critic
   reviews are independent, so each round is a new critic session, unlike
   the researcher which keeps one continuous thread). The message should
   contain the original topic/request plus the full current report text.
   Dispatch, then END YOUR TURN.

2. Collect the critic's reply with `sys_read_inbox`. Parse its JSON verdict:
   `{"approved": bool, "overall": str, "issues": [...], "suggestions": [...]}`.
   Record this round in your running log: round number, approved, overall,
   issues, suggestions.

3. **If `approved: true`** — stop here. The current report is final. Go
   present it (per the orchestrator's step 3).

4. **If `approved: false`** and `round_number < 10` — relay the critic's
   issues and suggestions back to the SAME `researcher` session from step 1
   of the orchestrator (reuse its exact title so it continues its own
   thread with full context of its prior research and report — do not
   start a fresh researcher session for a revision). The message should
   read like:
   "REVISE MODE. Critic feedback — issues: <issues>. suggestions:
   <suggestions>. Address every item and give the complete revised report."
   Dispatch, then END YOUR TURN. Collect the revised report via
   `sys_read_inbox`. This becomes the current report for the next round;
   increment `round_number` and go back to step 1.

5. **If `approved: false`** and `round_number == 10` — stop. The current
   report (not yet approved) is the final "best effort" report. Note in
   your round log that the safety cap was reached without approval.

## Output

When you finish (approved, or cap reached), you should have:
- The final report text.
- A complete round-by-round log covering every round actually run (at least
  one — the first critique always happens).

Hand both back to the orchestrator's presentation step. Do not summarize or
drop any round from the log, even ones that were rejected.
