---
trigger: always_on
description: Require data plots, raw query outputs, or git diffs instead of narrative explanations for discrepancies and code behavior.
---

# Evidence Over Narrative Rule

1. **No Narrative Rationalizations**: Never produce confident prose explanations for metric differences, scatter/spread variations, or behavior changes without primary artifacts.
2. **Every Explanation Needs Primary Evidence**:
   - **Data / Metric Differences**: Produce the **data plot** from raw DB/file values alongside the exact formula, sample count (`N`), filter predicate, and units.
   - **Behavior / Parameter Changes**: Show the exact **`git diff`** or verified source lines instead of paraphrasing.
3. **Multi-Value Metrics**: Whenever the same metric appears with different values across scripts, rounds, or commits, tabulate every value strictly from tool output (`value | unit | N | formula | file/commit`)—never bridge gaps by guessing.
