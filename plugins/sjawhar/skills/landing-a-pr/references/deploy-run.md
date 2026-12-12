# After the merge

Run `post-merge`: it owns delivery, the deploy run that carries the merge, and the proof that the change is live in production. While you watch that run, read "The deploy run" below. A deploy failure the change caused is yours: the work stays in verification until production is proven, and you do not hand that wait to the person who owns the work.

## The deploy run

`post-merge` finds the deploy run that carries the merge by ancestry, pins it, and diagnoses its failure. Also:

- If the pinned run is cancelled, superseded or gone, re-resolve it and check ancestry again. When a queue coalesces or replaces runs, account for every candidate run.
- Diagnose a failed run at the named job and step, folded outcomes included.
- Cite evidence from an intermediate (pre-squash) commit by its sha and PR number.
