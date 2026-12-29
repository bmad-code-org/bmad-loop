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

   CLI profiles and plugins belong beside this policy, in `my-project/.bmad-loop/`. Plugin grants are kept outside the project: run `bmad-loop plugins enable <name>` in `my-project/` to record one.

2. Run `bmad-loop init` in `my-project/`. It installs the hooks and skills into the BMAD repository and leaves your policy as it is. Commit what it added there.
3. Say which repositories each item targets (next section).
4. Run `bmad-loop validate`, then `bmad-loop run`, both from `my-project/`.

Each repository must be clean and on the branch you want the work to land on. Sessions need `permission_mode = "bypass"`: the packaged sandbox profiles only grant the folder a session starts in, so a sandboxed run pauses before its first session.

## Group repositories by application (optional)

Use `[workspace.apps.<name>]` to describe how the repositories fit together. For example, a shop and an admin portal can have separate APIs and share sign-in. In this example the shop also has a mobile client.

```toml
[workspace]
enabled = true
bmad = "bmad-docs"

[workspace.repos]
shop_api = "shop-api"
shop_web = "shop-web"
shop_mobile = "shop-mobile"
admin_api = "admin-api"
admin_web = "admin-web"
auth = "auth-service"

[workspace.apps.shop]
backend = "shop_api"
frontend = ["shop_web", "shop_mobile"]
identity = "auth"

[workspace.apps.admin]
backend = "admin_api"
frontend = "admin_web"
identity = "auth"
```

Each role takes a repository name from `[workspace.repos]` or a nonempty list of distinct names. Choose your own role names. Application and role names start with a letter and may contain letters, digits, underscores and hyphens. A repository can serve several roles in one app. Listing it in two or more apps marks it as shared. Repositories can also stay ungrouped.

`validate` and `run --dry-run` show the groups and shared repositories. The mapping skill uses them to propose assignments. Dev and review sessions see the groups that include at least one assigned repository.

For example, `3-2-login: [shop_web, shop_api]` leaves the mobile client and shared auth service alone. Add `auth` explicitly if it needs changes or verification. A session targeting `auth` sees both applications. The item's `repos` still determines checkouts, checks and parallel ticket reservations. Keep using repository names in integration checks.

## Map items to repositories

Start your agent in the BMAD repository (`cd bmad-docs`), where `init` installed the skills, and run `/bmad-loop-map-repos` after planning. An agent started in the parent folder may not find the skill. It proposes the repositories for each item and saves what you approve. You can also write them by hand:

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

An edit or a commit in a code repository the item does not target pauses the run. It is neither committed nor undone. In a parallel run, another ticket landing there is expected and does not pause. A submodule folder there that holds files but was never initialized cannot be watched, so it pauses the run too: initialize the submodule or empty the folder.

## Checks

For every targeted repository, `[verify] commands` run first, then its `[workspace.verify]` commands, from that repository's checkout. A repository with neither gets the built-in checks only, and `validate` warns about it.

Each `[[workspace.integration]]` command runs once when the item targets all the repositories it names. It starts in the folder that holds them side by side, so `frontend/` and `backend/` are the versions under test.

An item needs a code change in at least one of its repositories. An unchanged one is still checked, but gets no commit.

The checks run again before anything lands whenever the merged result differs from what the item was checked on: a target branch moved, a commit hook changed the merge, or you merged a conflict by hand (`[scm] verify_candidate`).

On this second pass a check must leave tracked files as it found them. One that rewrites them, such as a code generator, pauses the run, because what passed is not what would land. Files Git does not track are ignored.

`bmad-loop confirm --reverify` runs the same commands in the item's code repositories.

## When a merge fails

Git cannot merge several repositories in one step. bmad-loop first merges and checks everything on the side, the BMAD documents included, so a conflict anywhere is found while every branch is still untouched. Then it lands the code repositories one at a time and the documents last. If one fails, the run pauses, the merges that worked stay, and the item is not marked done. `bmad-loop status` shows where each repository stands.

| The pause says                          | What to do                                                                                        |
| --------------------------------------- | ------------------------------------------------------------------------------------------------- |
| a branch does not merge into its target | Merge that branch in that repository yourself, then `bmad-loop resume <run-id>`                   |
| the merged code failed its checks       | Fix the cause on the target branch, then resume; the checks run again                             |
| the checks passed but changed a file    | Commit that change on the target branch, or stop the check from making it, then resume            |
| a repository must be clean              | Commit or stash your changes there, then resume                                                   |
| the BMAD documents are not merged       | Clear the cause it names, or merge the item's branch in the BMAD repository yourself, then resume |
| the target no longer contains a commit  | Its history was rewritten after the merge. Restore the commit, then resume                        |

A resume never repeats a merge that landed and starts no new session for finished code.

## Rejected and deferred work

A rejected attempt is saved in each code repository under `refs/attempt-preserve-dirty/`, and the next attempt starts from the original commit. With `isolation = "none"` this happens only under `[scm] rollback_on_failure`; otherwise the run pauses and tells you which commit to go back to.

When you resolve an escalation, commit any fix the next attempt needs on the target branch. With `isolation = "none"`, you share the checkout with the rejected attempt. Commit only your fix. The run sets uncommitted edits aside.

If your fix still includes any rejected commit in its history, the run pauses. Start with a clean checkout and use the two revisions in the pause message to run `git -C <repository> rebase --onto <original-base> <rejected-tip>`. This replays your commits on the original baseline without the rejected commits. Check the result, then run `bmad-loop resume <run-id>` from the workspace root.

A deferred item leaves one patch per repository in `.bmad-loop/runs/<run-id>/failed/<item>/`.

## Parallel tickets

`[scm] max_parallel` above 1 works in tickets mode with worktree isolation. Tickets run at the same time only when their code repositories do not overlap. A ticket holds its repositories until it has landed, and pauses if its assignment is changed to others after it was picked. One run can be active in a workspace at a time; a second one pauses.

## Limits

- A ticket is never re-cut in a workspace, so `[parallel] recut_attempts` has no effect. When its documents overlap another ticket's, the run pauses.
- Deferred-work sweeps are not available in a workspace. `bmad-loop sweep` and `[sweep] auto` are refused, because a ledger entry does not say which repositories it concerns.
