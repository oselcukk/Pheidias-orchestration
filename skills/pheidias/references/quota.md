# Quota

How the chef handles subscription quota. Reading windows and judging
whether a reading is valid belong to the sibling
[`limit`](../../limit/SKILL.md) skill; the policy lives here.

## When to read

- Read quota through the `limit` skill, called by its name. Do not hard-code
  a path to its script.
- Read once before every wave that opens more than one lane or agent, and
  every 30–45 minutes during long work. One reading per wave, not one per lane.
  A small single-wave job with only mode A sub-agents may skip it.
- If quota cannot be read, or a window comes back unknown, ask the user for
  the numbers before launching. Unknown is not empty.
- heighliner keeps one reading per wave for 30 minutes; see
  [fleet.md](fleet.md#pre-check).

## Threshold

The default threshold is 90% of any window. If the local layer sets a
different value, it takes precedence.

At or above the threshold, narrow the work: run fewer lanes in parallel, or run
them sequentially. See [routing.md](routing.md) for dropping a tier and which
classes never drop.

## Acting on a reading

See the `limit` skill for which window binds and when a reading is valid. Here,
the reset time matters as much as the percentage.

| Reading | Do |
|---|---|
| Every window of the pool below the threshold | Use the pool normally. Do not hedge or narrate the number. |
| A window at or above the threshold | Narrow the work (above). Report the number once. |
| A window at the limit with a short reset | Wait for the reset: launch nothing new on that pool and tell the user when it resets. Do not hand off, and do not start a long run that would be cut short. |
| A window at the limit with a long reset | Use the fallback in [routing.md](routing.md) for the next lane that starts. |
| Every usable pool at the limit, or a window unknown | Delegate nothing. Report the numbers and ask the user. |

## Pools

- A running lane never switches providers ([routing.md](routing.md)). A lane
  that hits its quota limit ends in the `quota` state ([fleet.md](fleet.md)), and the
  chef decides what follows from the table above.
- A mode C lane on the chef's own provider draws on the chef's pool
  ([herdr.md](herdr.md)); count it when you read quota for a wave.
- On a Claude chef, the chef and its sub-agents share one pool. When that pool
  runs out, the chef stops too; warn the user on a dedicated line when the
  pool nears the threshold, not just in the final report.
- A harness can hold pools of its own for another provider's models; agy is
  the case in point ([limit](../../limit/SKILL.md)).
