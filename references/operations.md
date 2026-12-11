# Operations

## Command shape

Global options must precede the subcommand:

```bash
skills-papa --home ~/.local/share/skills-papa --json status
```

Without `--apply`, commands that can mutate state only print their plan. Exit code `2` means validation, conflict, or state failure. `doctor` exits `1` when integrity problems are found.

## Initialize and inspect

```bash
skills-papa init
skills-papa init --apply
skills-papa audit
skills-papa doctor
skills-papa status
```

Override a target during initialization when needed:

```bash
skills-papa init --target codex=~/.codex/skills --apply
```

## Migrate existing skills

Migration adopts valid existing skills without changing the live directories. Divergent target versions are retained as target-specific manifests; invalid occurrences are reported and skipped. Skills listed in `config.owner_managed_skills` are also reported and skipped, protecting client-bundled or integrity-checked skills from later adoption.

```bash
skills-papa migrate
skills-papa migrate --apply
skills-papa doctor
skills-papa sync --on-conflict backup
skills-papa sync --on-conflict backup --apply
```

Review invalid entries before applying. Migration preserves existing `library-profile` and `library-overlay` registrations, including when `--replace` is supplied. Use `upgrade <skill>` to publish those sources.

## Add and upgrade

Local source:

```bash
skills-papa add ./my-skill --target codex --target claude --sync
skills-papa add ./my-skill --target codex --target claude --apply --sync
```

With `--sync`, the preview checks destination conflicts. Applying creates one transaction for both registration and deployment. When replacing a registration, list every current target you want to keep. Use `disable` for a target you intend to retire.

Remote sources use `vercel-labs/skills` by default. The provider handles GitHub, GitLab, generic Git, archives, well-known sources, and existing Git/`gh` authentication, but installs only into Papa's temporary project:

```bash
skills-papa add owner/repository --skill my-skill --sync
skills-papa add owner/repository --skill my-skill --apply --sync
```

Use direct Git resolution only as an intentional fallback:

```bash
skills-papa add owner/repository --skill my-skill --fetcher native
```

`--fetcher skills-cli` remains a compatibility alias for `--fetcher vercel`.

Check the registered source. This is a dry run and reports source availability, old/new content manifests, declared versions, enabled targets, and any migrated target variants that would be retired:

```bash
skills-papa upgrade my-skill
```

Apply the reviewed upgrade atomically:

```bash
skills-papa upgrade my-skill --apply
```

Skills Papa stages every enabled deployment before changing a live target. It then records replaced directories under `backups/<upgrade-transaction>/<target>/<skill>/` and commits the registry in the same transaction. A staging or deployment error restores the previous registry and deployments. Use `rollback <upgrade-transaction> --apply` to restore a completed upgrade.

### Local library profiles and invocation

If `doctor` reports extra Python bytecode only, preview `upgrade <skill>`. When the source and every managed file still match, the plan offers to replace that deployment and back up the previous tree including its cache. Other changes still require reconciliation.

For a registered local library profile, edit the base tree or the matching host
overlay, run `upgrade <skill>`, review the host changes, and apply with
`--apply`. Disabled profiles remain available for later enablement. Do not
point a profile at a deployed directory with `--source`.

Invocation policy persists independently of source versions. A policy file
must use explicit names, for example:

```json
{"codex":{"example":"manual"},"claude":{"example":"auto"},"codex-universal":{"shared":"manual"}}
```

Run `skills-papa --json invocation policy.json` to preview, then repeat with
`--apply`. `inherit` removes a local override. An invocation transaction
preserves the source manifests and returns a rollback ID. Codex explicit-only
uses the sidecar; `codex-universal` writes the same Codex-specific sidecar to
the universal deployment without changing other frontmatter. Claude Code
global overrides and OpenCode permission denials may still affect visibility.

Migration intentionally records `origin.type=migration`, which has no remote update address. Establish a canonical upstream without editing the registry:

```bash
skills-papa upgrade my-skill --source ./maintained/my-skill
skills-papa upgrade my-skill --source owner/repository --subdir path/to/skill
skills-papa upgrade my-skill --source owner/repository --apply
```

An accepted replacement source becomes the source for later checks. If the skill was migrated with target-specific variants, the dry run lists them in `retired_target_variants`; apply replaces enabled targets with the new canonical source while preserving target enablement.

Check every registered skill:

```bash
skills-papa upgrade --all
```

`--all` is check-only. Unavailable sources are reported per skill and do not stop other checks. Review and apply each upgrade separately so every write has its own rollback boundary.

The older command remains an alias for the same atomic behavior:

```bash
skills-papa update my-skill
skills-papa update my-skill --apply
```

`update --no-sync --apply` is refused because changing the registered source without its enabled deployments would break the atomic upgrade guarantee. Use `add --replace` only when a deliberate source-only replacement is required.

Declare an optional version in skill frontmatter for clearer reports:

```yaml
metadata:
  version: 2.1.0
```

The content manifest remains authoritative. A changed version with unchanged files is not possible because the version declaration is itself part of `SKILL.md`; a changed repository revision with identical skill files is recorded as a provenance-only upgrade.

## Import Vercel lock provenance

Importing a lock file links sources only to skills already registered in Papa. It never calls Vercel's installer, registers absent skills, or changes enabled targets and deployments.

```bash
skills-papa import-lock --scope global
skills-papa import-lock --scope global --apply

skills-papa import-lock --scope project
skills-papa import-lock /path/to/skills-lock.json --scope project --apply
```

Defaults:

- global: `$XDG_STATE_HOME/skills/.skill-lock.json` when `XDG_STATE_HOME` is set, otherwise `~/.agents/.skill-lock.json`;
- project: `./skills-lock.json`.

The dry run groups entries as linked, current, not registered, conflicting, or invalid. Migration and prior Vercel origins are replaceable by default. Replacing a local or native Git authority requires `--replace-origin`. Invalid entries block apply unless the user deliberately accepts partial import with `--skip-invalid`.

Applying creates an `import-lock-*` registry transaction. It can be passed to `rollback`; since no deployment is changed, rollback restores only the previous registry source associations.

## Enable, disable, and remove

```bash
skills-papa enable my-skill --target codex
skills-papa enable my-skill --target codex --apply
skills-papa enable my-skill --target codex --on-conflict backup --apply

skills-papa disable my-skill --target claude
skills-papa disable my-skill --target claude --apply

skills-papa remove my-skill
skills-papa remove my-skill --apply
```

`disable` retains the registered source. `remove` unregisters the skill and backs up managed deployments; immutable objects remain available for transaction recovery.

## External ownership exclusions

After removing a client-owned skill from Papa and restoring it with the owner's native installer, make the ownership boundary persistent:

```bash
skills-papa exclude computer-use --owner orca \
  --reason "bundled and integrity-checked by Orca"
skills-papa exclude computer-use --owner orca \
  --reason "bundled and integrity-checked by Orca" --apply
```

Excluded names cannot be added or migrated. Their live directories remain visible under `audit.owner_managed`, but Papa does not render, synchronize, upgrade, disable, or remove them. `include NAME --apply` removes the guard without adopting the directory; run `migrate` or `add` separately after reviewing the ownership transfer.

All replaced or removed deployments are moved to `~/.local/share/skills-papa/backups/<transaction>/<target>/<skill>/`. Target skill roots contain only active deployments; Skills Papa does not create sibling `.backup-*` or `.bak` entries. `audit` reports any such entries left by older tools or manual workflows as legacy in-place backups.

## Rollback and crash recovery

Roll back the most recent compatible completed transaction:

```bash
skills-papa rollback sync-YYYYMMDDTHHMMSSZ-xxxxxxxx
skills-papa rollback sync-YYYYMMDDTHHMMSSZ-xxxxxxxx --apply
```

The rollback preview checks the current registry revision, live paths and backups. A `sync --apply` with no changes preserves the revision.

If a process stopped during a transaction, use the unfinished transaction ID reported by `doctor`. An interrupted rollback has its own `rollback-…` ID. Previewing `recover` on that ID shows the remaining work. Unrelated writes stay blocked until the incomplete transaction has been resolved.

```bash
skills-papa recover sync-YYYYMMDDTHHMMSSZ-xxxxxxxx
skills-papa recover sync-YYYYMMDDTHHMMSSZ-xxxxxxxx --apply
skills-papa doctor
```

## Export for editing

Export a copy of a registered snapshot when you need to inspect or edit its files. Choose a destination path that does not exist yet.

```sh
skills-papa export my-skill ./editable-my-skill
skills-papa export my-skill ./editable-my-skill --apply
```

For a regular registration, preview `add ./editable-my-skill --replace --sync` with every target you intend to keep. For a library profile, bring the reviewed edits into the base or matching overlay and preview `upgrade my-skill`. This preserves the other hosts’ source variants.

## User and project scopes

For an existing installation, add an explicitly chosen user target with `init --target workbuddy=…` or `init --target cindy=…`. Check for overlaps with real roots such as Universal first. For a project the target directory must lie inside the project, and a single enrollment selects one physical root.

```sh
skills-papa --project "$project" init --target "workbuddy=$project/.workbuddy/skills"
skills-papa --project "$project" init --target "workbuddy=$project/.workbuddy/skills" --apply
skills-papa --project "$project" --host workbuddy --root "$project/.workbuddy/skills" status
skills-papa --project "$project" --host workbuddy adopt my-skill --target workbuddy
```

Preview `adopt` and use its tree fingerprint and registry revision when applying. The deployment stays in its original directory, with its file and directory modes. For later releases, edit the adopted source shown in the result and preview `upgrade` in the same scope. Papa checks the deployment for independent edits before writing. For a fresh project skill use `add --target <host> --sync` in the selected scope. Use `rollback` against the exact registry that issued its transaction.

WorkBuddy author policy accepts `auto`, `manual` and `inherit` via `invocation` in the selected registry. The installed file’s declaration and WorkBuddy’s user override are separate. A user override can still restrict a project skill.

For a Cindy reference, preview `binding adopt <name> --target cindy --path <native-skill-directory>`, then repeat with `--apply`. A user-owned external source must be explicitly approved using its exact `--source-root` when it is not a registered deployment. `binding list --target cindy` lists IDs, paths, validation results and native activation. `binding disable <id>` and `binding enable <id>` accept `--target cindy` and use Cindy's activation preferences keyed by physical source. Multiple Cindy engine paths that resolve to that same source share the native switch. Binding transactions have their own `binding rollback` and `binding recover` commands. The original file, source link, and other clients' invocation metadata stay intact.

In the Cindy user scope, `binding import-engines --target cindy` previews activation references for verified physical Claude and Codex skill deployments already registered in this inventory. Applying the batch registers those references together. Cindy activation preferences and skill files are unchanged by the import.

## Local distribution and project sources

```sh
skills-papa --json inspect-local "$source"
skills-papa --json deploy-local "$source" --target claude
skills-papa --project "$project" --host kiro --root "$project/.kiro/skills" --json deploy-local "$source" --target kiro
```

Use the same destination on apply. A preview includes a source fingerprint, the destination identity and the registry revision. A changed origin, destination or registration requires a new preview. Each successful destination has a reversible transaction. An ordinary `sync` reads the registered snapshot. To publish a changed local package from the same location, preview `deploy-local` again.

The console starts distribution with one selected skill. Each destination is a client and a user or project scope. Historical universal publications can supply a source. `deploy-local` accepts only client targets. Cindy Codex and Cindy Pi have separate user-level targets. For Cindy Pi, enroll the skills directory of a local Pi package registered in its managed package store. Pi and ZCode also support project skills. Use `init --target HOST=PATH --reader HOST` to enroll an additional reader on a physical root. Scope selectors and paths identify a project independently of its display name. Where the client also loads inherited or shared skills, confirm the winning path in the client.

`project-link adopt` records a discovery link or a named vendor-controlled project source without changing its contents. The catalog retains the original link target, declared version and invocation metadata. `project-link list` distinguishes source drift from a missing or redirected entry. A link transaction rolls back that catalog entry. File updates remain with the original maintainer, and a prior Cindy native activation binding continues to use its own transaction history.
