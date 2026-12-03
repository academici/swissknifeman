## Bundle Verification Notes

- Keep changes scoped, deterministic, and backed by automated test evidence.
- **Anti-Wait Law:** On regular task cards, run only fast delta checks (syntax lint, naming/PSR-4 lint, targeted unit tests); reserve heavy full-suite gates and container builds for designated checkpoints and the final phase.
- **Separate Fix Commits:** After Round 1 review requests changes, commit fixes as a separate `fix(<ID>): ...` commit (never `--amend` or squash) so both `feat(<ID>)` and `fix(<ID>)` remain auditable.
- **Offline Reviews & Tiered Routing:** Run code reviewers offline (`web_search = "disabled"`), route targeted fix rounds (`BOUNDED_FIX`) to a fast/economy model, and step down reviewer effort on Round 2+ re-reviews of corrected findings.
- **Proactive Pipelining:** Launch the next card with a disjoint locked write set in an isolated git worktree while the current card is in review; merge sequentially via `--ff-only` and remove temporary worktrees immediately.
