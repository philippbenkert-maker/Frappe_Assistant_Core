# AGENTS.md

## Required development and closeout rules

### Branches and worktrees

- Start from the repository's declared integration branch. Refresh the owned remote's tracking refs with `git fetch --prune` and verify the starting commit. Keep the canonical checkout clean for integration and releases.
- Use one named task branch and one worktree per independent task. Continue related work in its existing worktree while the task is open. Record the purpose and closeout for any additional integration or recovery branch. After integration, start new work from the current target.
- At handoff, commit the verified state and push it to its matching branch on the owned remote. Record an owner, a recoverable commit, the blocker and the next decision in the PR or task for held or blocked work.

### Testing, integration and closeout

- Start with the affected contracts and regression tests during development. At integration and release, run all checks required by the repository against the exact target commit. Reuse builds or test results only for the same commit and compatible inputs, toolchains and runtime conditions. Repository-specific protections, checks and release rules still apply. Run fresh checks wherever the repository requires them.
- At closeout, record the target commit, test evidence and proof of integration. For a squash, cherry-pick or replacement, verify the content actually represented at the current branch tip. Branch age and push status alone cannot establish integration.
- Remove the completed task worktree through Git without force and retire the local and owned remote task branches once their tips are demonstrably integrated or explicitly discontinued with their exact state preserved through a durable archive ref. Check for unsaved and untracked files, local or unique commits, active builds, other checkouts, open PRs and release dependencies first. Preserve protected, operational and third-party refs. Regularly review open exceptions against fresh refs.

### Build outputs and storage

- Put generated outputs in designated, task-owned locations. After a successful run, retain the required evidence and remove disposable output. Keep only useful diagnostics for failed runs and assign them a retention period. Store signed artifacts, rollback data and release evidence in the designated retention location.
- Share compatible dependency caches and bound their size. Check free space before large builds. Preview cleanup and limit it to verified, regenerable paths within approved output roots with no active users. Protect sources, user data, unsaved work, live tests and release evidence.

- Apply this policy to the owned fork and follow the repository's contribution and CI rules for upstream submissions. [Contribution guide](Contributing.md)
