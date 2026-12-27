# Multi-repository workspaces

A workspace runs one BMAD plan over several sibling Git repositories. The parent folder is not a repository. It holds one repository with the BMAD documents and one or more code repositories.

```text
my-project/                  run bmad-loop from here
├── .bmad-loop/
│   ├── policy.toml
│   └── runs/
├── bmad-docs/               Git repository: _bmad/, _bmad-output/
├── backend/                 Git repository
├── frontend/                Git repository
└── mobile/                  Git repository
```

One story or ticket can change any combination of the code repositories. A single dev session works on all of them, and a fresh review session reads their combined change.

## Set it up

1. Write `my-project/.bmad-loop/policy.toml`:

   ```toml
   [workspace]
   enabled = true
   bmad = "bmad-docs"

   [workspace.repos]
   backend = "backend"
   frontend = "frontend"
   mobile = "mobile"

   [workspace.verify]
   backend = ["uv run pytest -q"]
   frontend = ["npm test"]

   [[workspace.integration]]
   repos = ["backend", "frontend"]
   command = "npm --prefix frontend run test:login"
   ```

   Every path is a folder directly under the parent. The names on the left are the ones stories and tickets use.

2. Run `bmad-loop init` in `my-project/`. It installs the hooks and skills into the BMAD repository and leaves your policy as it is. Commit what it added there.
3. Say which repositories each item targets (next section).
4. Run `bmad-loop validate`, then `bmad-loop run`, both from `my-project/`.

Each repository must be clean and on the branch you want the work to land on. Sessions need `permission_mode = "bypass"`: the packaged sandbox profiles only grant the folder a session starts in, so a sandboxed run pauses before its first session.

## Map items to repositories

Ask your agent to run `/bmad-loop-map-repos` after planning. It proposes the repositories for each item and saves what you approve. You can also write them by hand:

| Work source         | Where                                      | Example                          |
| ------------------- | ------------------------------------------ | -------------------------------- |
| `sprint-status`     | `story-repos.yaml` beside the sprint board | `3-2-login: [backend, frontend]` |
| `stories`           | the item's entry in `stories.yaml`         | `repos: [backend, frontend]`     |
| `tickets` (BMAD v7) | the ticket's `[[entry]]` in `tickets.toml` | `repos = ["backend"]`            |

Commit the change in the BMAD repository. With a single code repository the assignment is optional. With several, an item without one pauses the run before any session starts, and the pause names the file to edit. `validate` lists such items ahead of time (`workspace.targets`).

## Where the work happens

`[scm] isolation` decides about the code repositories and defaults to `worktree` in a workspace:

- `worktree`: each item gets a worktree of each repository it targets, under `.bmad-loop/runs/<run-id>/code/<item>/`. Your checkouts change only when the finished work is merged. List gitignored files the checks need, such as `.env`, in `[scm] worktree_seed`; each repository's own copy is used.
- `none`: sessions edit your checkouts directly.

The BMAD documents always get a worktree, so an item shows as done only once its code has landed.

An edit in a code repository the item does not target pauses the run. The edit is neither committed nor undone.

## Checks

For every targeted repository, `[verify] commands` run first, then its `[workspace.verify]` commands, from that repository's checkout. A repository with neither gets the built-in checks only, and `validate` warns about it.

Each `[[workspace.integration]]` command runs once when the item targets all the repositories it names. It starts in the folder that holds them side by side, so `frontend/` and `backend/` are the versions under test.

An item needs a code change in at least one of its repositories. An unchanged one is still checked, but gets no commit.

When a target branch moved after the item started, the checks run again on the merged result before anything lands (`[scm] verify_candidate`).

## When a merge fails

Git cannot merge several repositories in one step. bmad-loop composes and checks every merge first, then lands the code repositories one at a time and the BMAD documents last. If one fails, the run pauses, the merges that worked stay, and the item is not marked done. `bmad-loop status` shows where each repository stands.

| The pause says                          | What to do                                                                      |
| --------------------------------------- | ------------------------------------------------------------------------------- |
| a branch does not merge into its target | Merge that branch in that repository yourself, then `bmad-loop resume <run-id>` |
| the merged code failed a command        | Fix the cause on the target branch, then resume; the checks run again           |
| a repository must be clean              | Commit or stash your changes there, then resume                                 |
| the BMAD documents are not merged       | Clear the cause it names, then resume; only the documents are retried           |
| the target no longer contains a commit  | Its history was rewritten after the merge. Restore the commit, then resume      |

A resume never repeats a merge that landed and starts no new session for finished code.

## Rejected and deferred work

A rejected attempt is saved in each code repository under `refs/attempt-preserve-dirty/`, and the next attempt starts from the original commit. With `isolation = "none"` this happens only under `[scm] rollback_on_failure`; otherwise the run pauses and tells you which commit to go back to.

A deferred item leaves one patch per repository in `.bmad-loop/runs/<run-id>/failed/<item>/`.

## Parallel tickets

`[scm] max_parallel` above 1 works in tickets mode with worktree isolation. Tickets run at the same time only when their code repositories do not overlap. A ticket holds its repositories until it has landed. One run can be active in a workspace at a time; a second one pauses.

## Limits

- Deferred-work sweeps are not available in a workspace. `bmad-loop sweep` and `[sweep] auto` are refused, because a ledger entry does not say which repositories it concerns.
