---
name: skills-papa
description: Install, inventory, sync, upgrade, and roll back local agent skills with Skills Papa. Use it to manage shared skills, check which agent can find a skill, or change automatic invocation. 适用于盘点、安装、同步、更新本机技能，以及排查技能发现和自动调用。
metadata:
  version: 0.3.4+local.20261130.6
  local_revision: 2026-11-30.6
  skills-papa/target-policies: '{"claude":true,"codex":true,"opencode":true}'
---
# Skills Papa

Use the installed `skills-papa` CLI to manage shared agent skills. Papa tracks a skill’s source, the targets that receive it and the files each target should contain. Host discovery and automatic invocation are separate checks.

## Inspect the current installation

- Run `skills-papa --json status` for registrations and deployment hashes, `--json audit` for configured roots and directly installed entries, or `--json doctor` for integrity and unfinished transactions.
- For a discovery question, use the client in the requested project. Check which path wins, whether it is enabled and whether the client advertises it to the model. In a managed installation, Papa’s own shared entry may live at `~/.agents/skills/skills-papa`. Get the bulk deployment roots from `audit`.
- If the CLI is unavailable in a fresh environment with Python 3.11+ and PyYAML, run `PYTHONPATH="<skill-directory>/src" python3 -B -m skills_papa --json status`. The local managed CLI normally runs independently of its host copies.

## Distribute a local skill

Start with one skill. From its details, distribute that exact directory or registered version to the selected clients. From the home page, search by name or paste its local path. Use the local console’s distribution preview or `deploy-local <absolute-skill-directory> --target <host>`. The preview identifies the source, destination and required action. Apply the reviewed plan to the explicitly selected hosts and project roots. The distribution targets are actual clients. Papa lists each client separately and identifies any other readers of its native folder before applying. The generic library publication is kept for historical consumers. Unrelated copies with the same name retain their existing ownership.

Use `scopes` to find the project owner and readers. Specify `--project`, `--host` and `--root` before the subcommand when a project has multiple roots. Adopt physical project directories without replacing their files. Track project-local discovery links or vendor-maintained directories with `project-link`; keep the original source intact.

## Choose the operation by source

- **Install and deploy.** Preview `add <source> --target <host> --sync`. Repeat with the same arguments and `--apply` to register and publish in one transaction.
- **Publish edited library files.** Read the registered origin. For a library profile, edit reviewed material in `library/<name>/base/<name>` or the matching `overlays/<host>`. Preview `upgrade <name>` and apply the reviewed changes. A source replacement would discard the profile’s host variants.
- **Restore or update.** Use `sync` to redeploy a registered snapshot. Use `upgrade` to compare it with its maintained source. For a regular registration, supply `--source` only when changing that source. `upgrade --all` checks sources individually and can fetch remote content.
- **Change invocation.** Preview `invocation policy.json`. Select the exact skill and host with `auto`, `manual` or `inherit`. Use `codex-universal` for a Codex override on a registered universal fallback. Check client-level disable rules and permissions when verifying the result. Client-owned skills and Pi extensions retain their own configuration and update mechanisms.

Kiro and Antigravity have dedicated targets at `~/.kiro/skills` and `~/.gemini/config/skills`. Use `--target kiro` or `--target antigravity` for their own deployments. Kiro selects relevant skills with its native loader. Antigravity accepts a per-skill declaration that disables automatic model selection; the slash-command setting is separate. An older IDE-directory link may follow the managed Antigravity copy.

Qoder has a dedicated target at `~/.qoder/skills`. Use `--target qoder` for Qoder-specific deployments. Check both the dedicated path and the shared fallback when verifying effective discovery.

WorkBuddy and Cindy use both user and project scopes. Inspect `skills-papa --json scopes` before changing a project. Select its exact project, host and native root with `--project`, `--host` and `--root` before the subcommand. Use `adopt` for an existing owned physical directory. For a Cindy skill already maintained by a project or another local source, `binding` can manage Cindy activation without replacing the source or its discovery link. Host templates and plugin files remain with their original owners. See [scoped adoption and activation](references/operations.md#user-and-project-scopes).

After an applied change, keep the transaction ID, rerun the preview, and verify the affected deployment or client list. Use `rollback <id>` for a completed compatible transaction and `recover <id>` for an interrupted one. Both accept `--apply` after preview.

[Operations](references/operations.md) · [Host compatibility](references/compatibility.md) · [Remote sources and lock import](references/vercel-skills.md)
