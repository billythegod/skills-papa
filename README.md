# Skills Papa

Skills Papa keeps a local inventory of agent skills, records their sources, and publishes copies for Codex, Claude Code, OpenCode, Qoder, Kiro, Antigravity, WorkBuddy, Cindy and clients that read a shared skills directory. The CLI runs on macOS and Linux with Python 3.11 or later.

[中文使用说明](#中文使用说明) · [Command reference](references/operations.md) · [Host compatibility](references/compatibility.md) · [Remote sources](references/vercel-skills.md)

## Install and inspect

From a source checkout, run `uv tool install .` to install the CLI, or `uv run --isolated --project . skills-papa --help` for a one-off run. On a machine with an existing managed installation, start with its installed CLI.

```sh
skills-papa --version
skills-papa --json status
skills-papa --json audit
skills-papa --json doctor
```

For a new inventory, run `skills-papa init` to preview its settings, then `skills-papa init --apply`. Set all custom target paths in that single initialization command. The default state directory is `~/.local/share/skills-papa`. To isolate a second inventory, use `--home` before the subcommand and give it separate deployment directories.

`status` compares registered deployments with their recorded hashes. `audit` inspects entries directly under the configured target roots, including unmanaged and externally owned entries. `doctor` checks stored objects, manifests, recorded deployments and unfinished transactions. To verify discovery or automatic invocation, inspect the client’s actual skill list and effective policy.

## Add, publish and restore

```sh
skills-papa add ./my-skill --target codex --target claude --sync
skills-papa add ./my-skill --target codex --target claude --sync --apply
skills-papa upgrade my-skill
skills-papa upgrade my-skill --apply
```

The two `add` commands use the same targets and sync options, so the preview checks the deployment conflicts that the apply would encounter. A successful `add --sync --apply` returns one transaction for registration and deployment. Plain `add --apply` only registers the source. For a skill that already exists in a host, preview `migrate` first. Use `exclude` to reserve a skill name for its vendor.

A library profile keeps its maintained source under `library/<name>/base/<name>` with optional per-host overlays. Edit the base or overlay and preview `upgrade <name>`. A `sync` redeploys the registered snapshot. For a regular local or remote source, `upgrade` checks that source for changes. `upgrade --all` is a check across registered sources. Remote checks may download content to a temporary project.

Replaced directories go to `backups/<transaction>/<target>/<name>/`. Preview `rollback <transaction-id>` for a completed transaction or `recover <transaction-id>` for an interrupted one. Apply the same command with `--apply` after checking its plan. A rollback must be compatible with the current registry and files. Version labels identify releases. File hashes establish what was published.

## Host roots and invocation

| Target | New installation default |
|---|---|
| Codex | `~/.codex/skills` |
| Claude Code | `~/.claude/skills` |
| OpenCode | `~/.config/opencode/skills` |
| Qoder | `~/.qoder/skills` |
| Kiro | `~/.kiro/skills` |
| Antigravity | `~/.gemini/config/skills` |
| Universal | `~/.agents/skills` |

Existing installations can override these roots in `config.json`. In a managed installation, `~/.agents/skills/skills-papa` can serve as Papa’s own shared entry while bulk universal deployments use a separate root. Use `skills-papa --json audit` for the effective locations. Each host controls which entry it advertises and when it reads the instructions.

### WorkBuddy and Cindy scopes

Enroll WorkBuddy and Cindy using their verified native paths. Their roots are explicit because a project can use a different directory and Cindy may share an engine directory. By default, WorkBuddy uses `~/.workbuddy/skills`, and the Cindy SkillHub user entry is `~/.agents/skills`. The shared root can also be discovered outside Cindy.

`skills-papa scopes` lists user and project inventories. Select a project by its real path, host and native root. Repeated names in different projects have separate sources, deployment records and history. Existing editable directories use `adopt`. A Cindy activation binding controls use of an existing physical source in Cindy without changing the underlying folder. [Scoped operations](references/operations.md#user-and-project-scopes)

### Distribute a selected local version

The local control console can distribute a discovered skill, a registered snapshot or a local skill directory. Select user destinations, or select an existing project and its client directories. A preview lists independent writes, unchanged destinations and conflicts. One selection can include several projects. The history identifies the registry and transaction for each completed write.

The CLI entry points are `inspect-local` and `deploy-local`. Project scopes support Codex, Claude Code, OpenCode, Qoder, Kiro and Antigravity alongside WorkBuddy and Cindy. Compatible clients may read one physical root. Papa records one writer and its readers so that two clients do not independently overwrite the same directory. Pi and ZCode can also use their native project skills directories. Cindy Codex and Cindy Pi have separate user targets. [Local distribution and project sources](references/operations.md#local-distribution-and-project-sources)

## 中文使用说明

Skills Papa 在本机记录技能的来源、各宿主使用的版本和已发布的文件。已有安装可直接用 `skills-papa --version` 核对版本，用 `status` 查看已登记的技能，用 `doctor` 检查部署是否与登记一致。如果问题是“这个 agent 为什么没用某个技能”，还要查看它在当前项目里实际发现了哪份文件，以及该技能是否允许自动调用。

**把已有技能分发给其他客户端。** 命令行可使用 `inspect-local` 和 `deploy-local`；如果安装了本地控制台，也可以在技能详情点“分发此技能”，或从首页输入技能名称或路径。可同时选择用户级和项目级目标。确认前能看到实际写入路径、会跳过哪些位置，以及同名冲突的原因。项目技能保留自己的版本和调用设置，共用同一目录的客户端只写一次。

**安装技能。** 初次使用先预览并执行 `init`。添加技能时，在预览和执行两条命令里都保留相同的 `--target` 和 `--sync`，这样预览就会检查同名冲突。现有目录可以先用 `migrate` 查看接管计划。厂商自行维护的技能由其安装器更新，可用 `exclude` 登记归属。

**在 Qoder 安装。** 使用 `--target qoder` 把技能部署到 `~/.qoder/skills`。停用专属部署后，如果共享目录里还有同名技能，Qoder 仍可能列出它。QoderWork 使用自己的目录。

**在 Kiro 或 Antigravity 安装。** 用 `--target kiro` 或 `--target antigravity` 选择对应的用户目录。停用会移除该目标的专属部署，重新启用可恢复。Antigravity 支持单项禁止模型自动选用；Kiro 的技能选择由客户端管理。

**管理 WorkBuddy 和 Cindy 项目。** 先用 `scopes` 确认项目和技能目录。每个项目根独立登记，即使多个项目都安装了同名技能，也能分别预览、更新和回滚。WorkBuddy 的已有实体目录可以原位接管。Cindy 的项目入口若指向已有源码，可登记为引用，单独控制 Cindy 是否允许该来源参与任务。厂商内置技能、模板和自动生成的入口仍由原所有者维护。

**更新技能。** 本地底库的通用内容在 `base/<技能名>`，宿主专用文件在 `overlays/<宿主>`。改完后用 `upgrade <技能名>` 看本次将发布哪些目标，确认后加 `--apply`。只想恢复已经发布的版本时用 `sync`。普通本地目录或远程仓库登记的技能，直接检查其登记来源即可。

**恢复部署。** 被替换的目录存放在集中备份下。已完成的事务用 `rollback` 预览恢复范围，意外中断的事务用 `recover`。两者都会核对当前状态。保留命令返回的事务号，便于找到对应目录和日志。

## Development

Run the tests in a source checkout. Disabling bytecode and pytest’s cache also makes this suitable for comparing a copy with a registered snapshot.

```sh
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src uv run --isolated --no-project \
  --with 'pytest>=8.3,<10' --with 'PyYAML>=6.0.2,<7' \
  pytest -q -p no:cacheprovider tests
```

[MIT license](LICENSE)
