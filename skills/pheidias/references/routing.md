# Routing rules

The class table and tier mapping live in [SKILL.md](../SKILL.md#routing). This
file covers the rules the table cannot express: escalation, effort, second
opinions, code versus image models, and fallbacks.

## Escalation

"One tier up" means the next tier of the same provider, at medium effort.
Raising the effort is not an escalation.

The Gemini column is the exception: its top tier is the standard model at high
effort, so standard · high and top are the same call. Bulk and fast
share one model, so escalating from bulk goes straight to standard; escalating
from standard means raising the effort. There is no tier above top: if top
falls short, ask the user. The Gemini column is not yet tested.

## Effort

Medium is the default. Low is generally not used. High may be used without
asking on precision work. Use anything above high (xhigh, max, ultra) only with
the user's approval. The chef does not weigh effort case by case: it picks the
class and reads the effort from the table.

**Escalating tier instead of effort.** When high falls short, raise the tier rather
than the effort:

| Where | Rule |
|---|---|
| bulk and fast, every provider | Never above high. If high falls short, go to the next tier · medium. |
| standard, Claude | If high falls short, go to top · medium. |
| standard, Codex | If high falls short, go to top · medium. |
| top, Codex | Never at low. |
| Gemini | No Gemini model above the mapping is used; see Escalation. |

## Second opinion

Route class 10 to the first available option in this order:

1. the top tier · medium of another installed provider;
2. on the chef's own provider, a model other than the chef's;
3. the chef's own model in a fresh context, noted as such in the report.

Do not give the peer your conclusion. See [briefs.md](briefs.md) for brief
shape and report format. A peer on another provider, like any work there, is
a heighliner lane ([fleet.md](fleet.md#heighliner)), never a direct CLI call.

## Code or image model

Draw with code (class 4 or 5) when the image requires exact sizes, ratios, or
positions, will be edited later, is generated from data, or will be animated. Use an
image model (class 11) when it needs photographic or painterly realism. When
a job needs both, split it into two lanes. See [image.md](image.md) for image
generation.

## Fallback

Two triggers, two different fallbacks.

**Near the quota threshold** (see [quota.md](quota.md) for thresholds and check
frequency): drop one tier on the same provider and narrow the work
(fewer parallel lanes, running them sequentially). Only classes 1, 2, 4, 5, and 12
may drop a tier. Where no lower tier exists (class 3 is already
at bulk; on Gemini, fast and bulk share one model), narrow the work or ask the
user. Classes 6, 7, 8, 9, 10, and 13 never drop a tier; ask the user instead. Class 11
follows its own rule in [image.md](image.md).

**When a pool or a model's window is exhausted:** first try the same model through
another harness that offers it with a separate pool (for example, Claude models
inside agy: [providers/agy.md](providers/agy.md)), then the same tier on
another installed provider. Choose the fallback when the lane starts; a
running lane never switches providers.

