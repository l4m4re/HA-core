# Home Assistant release synchronization

The official Home Assistant Core repository is configured as the `upstream`
remote. Keep `ha-core-release` as a clean pointer to an official stable tag.
Project branches carry local commits and are rebased onto that tag only through
a separate candidate branch/worktree. Never clean, stash-all, or rewrite an
active dirty worktree to make a release sync fit.

## Advance the clean release pointer

Fetch official tags, select the intended stable release, and verify its commit
before moving the release branch:

```bash
git fetch upstream --tags
git tag --sort=-version:refname --list '20*' | head
release_tag=2026.11.3 # Set to the reviewed official stable tag.
git show -s --format='%H %cs %s' "$release_tag"
git merge-base --is-ancestor ha-core-release "$release_tag"
```

Advance only by fast-forward. Do not push the branch until a human has reviewed
the selected release and the resulting local state:

```bash
release_tag=2026.11.3 # Set to the reviewed official stable tag.
git status --short --branch
git switch ha-core-release
git merge --ff-only "$release_tag"
```

## Rehearse a project-branch rebase

Keep the source branch and its worktree intact. Create a local candidate from
the project branch, then rebase only that candidate:

```bash
release_tag=2026.11.3 # Set to the reviewed official stable tag.
project_branch=codex/zaba22-original-rehosting
old_base_tag=2026.9.2
candidate_branch=codex/ha-core-release-candidate
candidate_path=/tmp/ha-core-release-candidate
git worktree add -b "$candidate_branch" "$candidate_path" "$project_branch"
git -C "$candidate_path" rebase --onto "$release_tag" "$old_base_tag"
```

When entering the candidate worktree, use the repository setup instructions
with an isolated virtual environment so the shared environment is not switched
while the source branch remains active:

```bash
cd "$candidate_path"
env -u VIRTUAL_ENV UV_PROJECT_ENVIRONMENT=.venv script/setup
```

Resolve each conflict using both the upstream release and the local contract;
then run targeted tests for changed Core components and project tooling, plus
Ruff/format checks for changed Python files. Inspect the complete candidate
diff, including generated files and gitlinks. Transfer only reviewed tracked
changes needed by the candidate. Leave unrelated external repositories,
untracked research data, and dirty submodule worktrees in place.

Do not switch the primary workspace or publish a rewritten branch until the
candidate is verified, every dirty/untracked path collision is understood,
and a human has reviewed the change. Keep Growatt and broker implementation
changes in their own repositories; update gitlinks only as a separate,
reviewed change. Never store or apply submodule patch files here.
