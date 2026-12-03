# PR Reviewer

A GitHub Action that reviews every pull request for security risk before a human approves it, and scans the repo itself every night.

It thinks about the whole change first: what is changing, which trust boundaries it crosses, the worst case, the blast radius, and what happens when it fails. Then it checks twelve dimensions line by line. Anything it cannot prove becomes a question for the author, not a guess.

## What it does

- On every pull request, forks included: scans the added lines, posts one review comment, and sets the `PR Reviewer` status. REQUEST CHANGES sets the status to failure.
- Every night at 02:00 UTC: scans the whole repo. On anything Critical or High it updates the one open "Nightly security scan findings" issue, or opens it. When the scan is clean, it closes it.
- On demand: Actions tab, PR Reviewer, Run workflow.

## The twelve dimensions

Secrets, injection, access control, authentication, cryptography, supply chain, resource exhaustion, errors and logging, concurrency, configuration, CI and workflows, privacy (including screen, clipboard, input, and camera access in desktop and mobile apps). `SKILL.md` lists every check. `examples/dimensions/` has a dirty diff and a safe look-alike for each one.

## Files

- `workflow/pr-review-trigger.yml`: the PR trigger. Copy it to `.github/workflows/`.
- `workflow/pr-review.yml`: the review and the nightly scan. Copy it to `.github/workflows/`.
- `scripts/review.py`: the scanner. Copy it to `.github/scripts/review.py`.
- `examples/`: dirty and clean diffs for testing.
- `tests/test_review.py`: a dirty line and a safe look-alike for every rule, plus tests for redaction, suppression, determinism, and speed on crafted input.
- `SKILL.md`: the same rules, for Claude Code and Cursor.

On this repo the workflows are already deployed in `.github/`.

## How to see it run

1. Turn on branch protection: Settings, Branches, rule for the default branch, "Require status checks to pass before merging", select `PR Reviewer`. It shows up after the first PR run.
2. Open a test pull request that adds a line such as `os.system("ls " + name)` in a `.py` file. Within a minute the bot comments with REQUEST CHANGES and the `PR Reviewer` status fails.
3. Push a fix. The same comment updates and the status turns green.
4. Actions tab, PR Reviewer, Run workflow, to see the nightly scan now.

## Security design

- No `pull_request_target`. GitHub blocks it by default in public repositories from December 2, 2026. The trigger runs on `pull_request` with no permissions, and the review runs on `workflow_run`, which always uses the workflow file from the default branch.
- The scanner comes from the default branch. The PR is read as diff text through the API. PR code is never checked out, installed, built, or run.
- Nothing from the PR is pasted into a script. Values pass through `env` and are validated.
- Actions are pinned to a full commit SHA. Each job gets only the token scopes it needs. No secrets.
- If the trigger is removed or the review fails, the required status never turns green, so the PR cannot merge. It fails closed.
- The scanner is standard-library Python, reads text only, and gives the same output for the same input. A clean review is not proof the code is safe.
