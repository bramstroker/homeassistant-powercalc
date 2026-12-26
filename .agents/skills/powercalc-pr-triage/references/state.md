# Local triage state

Use `.powercalc-triage/state.json` in the original checkout, or pass `--state PATH` to reuse that file
from another worktree. State is private to the checkout and scoped by repository and login. Acknowledgments
also include item kind and number. These commands leave GitHub unchanged.

## Permanent discussion cutoff

Check `discussion_cutoffs` for the repository and login. For a fresh Powercalc setup, restore the requested
cutoff only if missing. Do not overwrite an existing setting or apply it to unrelated repositories.
The setup command also returns a full report for its selected scope.

```sh
uv run --no-project python .agents/skills/powercalc-pr-triage/scripts/check_replies.py --ignore-discussions-before '2026-09-01T00:00:00+02:00'
```

The helper stops at the first older discussion in descending opening order. Older discussions stay outside
the totals and their threads are never fetched. PRs and issues are unaffected. Verify `discussions_ignored_before`.

## Mark work handled

Only on explicit request, choose one kind and one or more numbers.

```sh
uv run --no-project python .agents/skills/powercalc-pr-triage/scripts/check_replies.py --kind discussion --acknowledge 1234 1235
```

For an explicitly requested backlog cleanup, use `--kind KIND --acknowledge-before TIMESTAMP`.
This includes all matching open items created strictly before that instant, even with recent activity.
Use the user's timezone offset when known. Bare dates mean midnight UTC.

Acknowledgments record current comment URLs and commit SHAs. New human activity can bring an item back
subject to the latest response. Edits to known comments do not. Report `acknowledged_count`, the scope
and any cutoff. State is replaced atomically only after successful retrieval. Preserve invalid state and
report the error. Run state changes separately from the read-only `--queue` and `--number` options.
