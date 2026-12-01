# Chef: Hermes

Open this only when your session has a `delegate_task` tool — that is, when
Hermes is the chef. Hermes is a restricted chef: it works only with its own
models and its own sub-agents. It does not use heighliner or Herdr and does
not delegate to another provider, so [fleet.md](../fleet.md),
[herdr.md](../herdr.md), and [providers/](../providers/) do not apply. Its
sub-agents still follow the core rules on splitting, boundaries, and
verification ([SKILL.md](../../SKILL.md)).

The class table and gates are the same for every chef; only the mechanics
below differ.

## Slots instead of tiers

Hermes fixes its models per slot in its own config, not per call, so the
tier mapping does not apply. The local layer names the model in each slot.

| Slot | Takes |
|---|---|
| main (the chef) | judgment, synthesis, the report to the user; classes 6 and 13 (high risk) and 9 |
| sub-agent (`delegate_task`) | classes 1–5, 12 |
| review (`/review`) | classes 7, 8, 10 |
| cron | routine and scheduled work |
| image reading | reading images and screenshots |
| helpers | Hermes's own side tasks; no class |

Class 11 (image generation) has no slot. When a class needs a stronger model
than its slot provides, tell the user; do not hand it off to another provider.

For heavy work, switch the main model only at the start of a session;
switching mid-session resets the cache.

## Delegating

- **Tool-call threshold.** A task that needs more tool calls than the
  threshold goes to `delegate_task`; the chef writes the goal and judges the
  result. The default is 5; the local layer can change it.
- **Parallel.** Pass independent pieces as `tasks=[...]` in one
  `delegate_task` call. At most 3 run at once (`max_concurrent_children: 3`);
  the rest queue. Redirect a running sub-agent with `action=steer`, stop it
  with `action=stop`.
- **Boundaries.** Hermes has no ownership or worktree mechanism. OWNS and
  DO-NOT-TOUCH live in the goal text and are checked with `/review`. Parallel
  writes to the same repo require separate folders or branches.
- **Output.** Keep `verify_on_stop` on and ask for structured output with
  `output_schema`.

## Gates

- Verifier: `/review`. Acceptance check: `verify_on_stop`.
- The other gates follow [verify.md](../verify.md) using Hermes's own
  models; any gate that verify.md assigns to another provider is
  unavailable here, so inform the user.

## Approvals and quota

- Any action affecting the outside world (sending, publishing, deleting,
  linking an account) waits for approval. Never use `--yolo`. At an approval
  prompt, choose "session", never "always" ("always" writes a permanent
  allowlist entry).
- Read quota with Hermes's own `/usage`: the `limit` skill reads only
  Claude, Codex and agy subscriptions, not the pools behind Hermes's slots.
  Act on the reading as in [quota.md](../quota.md). When quota runs out, cron
  jobs wait for the reset instead of retrying.
