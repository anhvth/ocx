---
name: pr-worktree-loop
description: Ship a change end-to-end in an isolated git worktree: open a draft PR, loop through implementation, tests, and independent/adversarial review until approved, merge the PR, and clean up the local worktree and branch. Use when asked to implement in a worktree with a PR review loop, merge, and cleanup.
---

# PR Worktree Loop

End-to-end workflow for shipping a focused change without disturbing the primary checkout.

```
create worktree -> open Draft PR -> loop [implement + test -> push -> independent/adversarial review] -> ready & merge -> sync main & clean worktree
```

## 1. Check Git hygiene & create an isolated worktree off `origin/main`

Before editing anything, inspect the primary checkout and fetch upstream:

```bash
git status --short --branch
git fetch origin --prune
```

- Back up dirty or diverged work and preserve unrelated local changes — never use destructive resets or force-push.
- Never work directly in the primary checkout or bundle unrelated local commits into the PR branch.

```bash
branch="<user>/<short-slug>"                      # e.g. anhvth/fix-transient-models-503
wt="../$(basename "$PWD")-wt-<short-slug>"        # sibling dir so it never appears untracked
git worktree add -b "$branch" "$wt" origin/main
cd "$wt"
```

If an existing local commit should seed the PR, cherry-pick **only** that commit (`git cherry-pick <sha>`). Leave unrelated local commits on the primary checkout untouched.

## 2. Open a Draft PR early

Push the initial branch commit and open a **draft** PR so review, CI, and diff tracking anchor on GitHub from the start:

```bash
git push -u origin "$branch"
gh pr create --draft --base main --head "$branch" \
  --title "<type>(<scope>): <concise summary>" \
  --body "<why, what changed, verification>"
```

If opening the draft PR before writing code, create an empty seed commit (`git commit --allow-empty -m "wip: <summary>"`), push, open `--draft`, and replace/squash it once implementation starts.

## 3. Loop: Implement → Verify → Independent / Adversarial Review

Repeat until the reviewer returns **`APPROVE`** with zero blocking findings:

1. **Implement & test in the worktree**
   - Keep edits minimal, scoped to the PR, and compliant with repo rules (`AGENTS.md`).
   - Add focused regression tests using isolated temp dirs/mocks (never touch live user configs or services).
   - Run the full test suite and formatting checks before every push:
     ```bash
     uv run pytest -q && git diff --check origin/main..HEAD
     ```
   - Commit cleanly and `git push` to update the draft PR.

2. **Run an independent review (adversarial + merge readiness)**
   - **Never self-approve.** Delegate review to a fresh, read-only reviewer:
     - **Codex adversarial review** (challenges design, edge cases, security, races):
       ```bash
       node "$HOME/.claude/plugins/cache/openai-codex/codex/1.0.6/scripts/codex-companion.mjs" \
         adversarial-review --wait --model gpt-6.3-astra --base origin/main "<focus areas>"
       ```
     - **Independent merge-review subagent** (fresh conversation context inspecting `git diff origin/main..HEAD`, running `uv run pytest -q` and `git diff --check`, and returning a strict `APPROVE` or `BLOCK` verdict).
   - The reviewer must NOT edit files, push, or merge.

3. **Resolve every blocking finding**
   - For each `critical`, `high`, or concrete `medium`/regression finding: fix the root cause, add a regression test proving the failure cannot recur, re-run tests, push, and **re-submit to the reviewer**.
   - Do not exit the loop while any `BLOCK` or unresolved critical/high finding remains.

## 4. Mark Ready and Merge

Only after tests pass, `git diff --check` is clean, and the independent reviewer returns **`APPROVE`**:

```bash
gh pr ready <PR_NUMBER>
gh pr merge <PR_NUMBER> --squash
gh pr view <PR_NUMBER> --json state,mergedAt,url
```

Use `--squash` unless the repo or user requests a merge commit or rebase. Confirm `state == "MERGED"`. (Avoid `--delete-branch` while the branch is still checked out in a worktree; delete the remote branch if not auto-deleted by GitHub, then remove the worktree and local branch in step 5.)

## 5. Sync `main`, Clean Up Worktree, and Leave Git Clean

Return to the primary checkout, remove the worktree and merged branch, and sync `main` with `origin/main`:

```bash
cd /path/to/primary-repo
git worktree remove "$wt"
git branch -D "$branch" 2>/dev/null || true        # -D needed after squash-merge
git push origin --delete "$branch" 2>/dev/null || true
git fetch origin --prune
```

Sync primary `main` without losing unrelated local work (never use destructive resets or force-push):
- If `main` has no unpushed local commits: `git pull --ff-only origin main`
- If `main` has unrelated local commits ahead of `origin/main`: `git rebase origin/main` (resolve only unambiguous conflicts; preserve unrelated commits and report any blockers).

Leave Git clean after every change — confirm the remote tip and verify zero untracked/modified files or leftover worktrees:

```bash
git worktree list                 # only the primary checkout remains
git status --short --branch       # clean working tree, synced with origin/main
git log -n 2 --oneline            # confirm merged remote tip
```

## Guardrails

- **Always keep `git status` clean:** shared changes must not remain local, untracked, or unpushed; never use destructive resets (`git reset --hard`) or force-push.
- **One concern per PR:** never sweep unrelated local commits or dirty files from the primary checkout into the worktree branch.
- **Keep live services untouched during the loop:** test against isolated paths/ports; only restart a live service after merge if the user asks.
- **No silent skips:** if a reviewer blocks, fix and re-review; if a finding is intentionally declined, get explicit user sign-off before merging.
