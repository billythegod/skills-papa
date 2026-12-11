# Compatibility

## Preserving host invocation differences during an upgrade

When retired migration variants differ only in intentional invocation settings,
record the verified current host values in the canonical source before upgrading:

```yaml
metadata:
  skills-papa/target-policies: '{"codex":true,"claude":false}'
```

The metadata value must be a JSON string, keeping the portable metadata field
compatible with the Agent Skills string-to-string convention. Its JSON object
maps `codex`, `claude`, `opencode`, `qoder`, or `antigravity` to boolean `allow_implicit_invocation`
values. JSON `false` is an explicit override, not an absent value. Arrays,
nulls, nested objects, numeric or string booleans, unknown hosts, duplicate
hosts, and a YAML mapping in place of the JSON string are rejected before
deployment. An empty JSON object means no overrides.

A named target overrides the generic
sidecar/frontmatter invocation flag; other targets retain existing conversion
rules. Universal emits no host invocation flag and retains the original metadata
string unchanged for future upgrades. Use this
only to preserve verified settings or implement a requested policy change, not
to infer explicit-only mode from sensitive operations. Preserve unrelated
sidecar fields. This annotation does not enable a disabled deployment or permit
external actions.

User and project distribution select a concrete client. Independent Pi and Cindy Pi have different user locations. Trusted Pi projects can load `.pi/skills`. Cindy Codex has a dedicated user skills directory in its own Codex home. The two Codex clients both load `.codex/skills` in a project. The installed Antigravity Hub loads project `.agent/skills` and the shared `.agents/skills`. Each client uses its own preferred location when selected for distribution. ZCode and EWorkCode both load project `.zcode/skills`. See the console preview for additional readers of a location.

## Codex

The generated `SKILL.md` retains `name`, `description`, `license`, `allowed-tools`, and `metadata`. Claude's `disable-model-invocation` is removed from frontmatter and converted to:

```yaml
policy:
  allow_implicit_invocation: false
```

inside `agents/openai.yaml`. Existing valid Codex sidecar fields are preserved.

## Claude Code

Claude-specific frontmatter such as `argument-hint`, `allowed-tools`, `model`, `context`, `hooks`, and `disable-model-invocation` is retained. A Codex invocation policy is converted back when the Claude field is absent.

## OpenCode

OpenCode gives `metadata.opencode/autoinvoke` precedence over `disable-model-invocation`. When publishing an explicit OpenCode override, Papa sets an effective policy that agrees with the requested mode. Codex sidecars are omitted. Unsupported fields appear in adapter warnings. [OpenCode skill rules](https://opencode.ai/docs/skills/)

## Qoder

Qoder’s dedicated user target is `~/.qoder/skills`. For an existing inventory, preview `skills-papa init --target qoder=~/.qoder/skills` and apply it to enroll the missing root. Adding the target leaves the default installation targets intact. Use `--target qoder` when publishing specifically to Qoder.

The installed Qoder worker reads `disable-model-invocation` and `user-invocable`. A manual policy allows explicit use while suppressing model selection. User or project restrictions may still apply. Check the selected skill path in the installed worker, including the `~/.agents/skills` fallback. Removing a dedicated deployment leaves separately discovered copies available. QoderWork has its own skill inventory.

[Qoder IDE skills](https://docs.qoder.com/extensions/skills) · [Shared user discovery](https://docs.qoder.com/qoder/skills)

## Kiro and Antigravity

Use `kiro` for the Kiro user directory and `antigravity` for the Antigravity App global directory. Existing inventories can enroll these roots with one `init` command:

```sh
skills-papa init --target "kiro=$HOME/.kiro/skills" --target "antigravity=$HOME/.gemini/config/skills"
```

Inspect the result, then repeat with `--apply`. The configured default installation targets are preserved. A new install with no explicit host still uses those defaults.

The installed Antigravity App reads `disable-model-invocation` independently of `disable-slash-command`. Papa's `manual` setting disables automatic model selection. The slash-command switch is retained. For Kiro, Papa manages the presence and contents of the dedicated deployment. Any preserved invocation flag in a Kiro source is an author declaration, not proof that the Kiro client enforces it.

The primary Antigravity directory is `~/.gemini/config/skills`. Standalone IDE installations can also discover `~/.gemini/antigravity/skills`. A compatibility symlink into a dedicated deployment follows that deployment when it is enabled or disabled. The Gemini CLI skill directory has a separate owner.

A Kiro or Antigravity source profile can preserve a previous boolean declaration with `"frontmatter": {"disable-model-invocation": true}`. This keeps the body linked to the maintained base so edits to the instructions can continue to propagate. [Kiro skill scope](https://kiro.dev/docs/skills/) · [Antigravity skill locations](https://antigravity.google/docs/skills/)

## WorkBuddy and Cindy

Enroll `workbuddy` and `cindy` with explicit roots. A typical WorkBuddy user root is `~/.workbuddy/skills`, while its desktop projects can have `.workbuddy/skills`. Cindy's SkillHub installs user imports to `~/.agents/skills` and uses existing engine-specific user and project locations. Exclusions and project policies still belong to their native owner. Keep shared links in place when another client resolves them by their real path. WorkBuddy exposes a model-invocation declaration and user overrides. Cindy uses a separate native activation preference keyed by the source’s real path. [User and project scopes](operations.md#user-and-project-scopes)

## Universal

The universal target uses the portable subset: `name`, `description`, `license`, `compatibility`, `allowed-tools`, and `metadata`. Agent-specific invocation policy is deliberately omitted and reported as a warning.

## Codex and universal duplicate discovery

Codex can discover both its configured Codex root and the universal root. When the same skill name exists in both, prevent duplicate slash-menu entries without removing the universal deployment:

1. Resolve the live Codex and universal roots from `skills-papa status` or `audit`. Do not assume default paths when configuration says otherwise.
2. Read each `SKILL.md` version declaration. Also inspect Skills Papa's expected and actual manifests, because equal version labels do not prove equal content. Target-specific rendered tree hashes may legitimately differ; compare each deployment with its own expected hash and distinguish adapter output from unmanaged drift.
3. If either version is missing, the versions differ, or equal labels hide substantive non-adapter differences, do not synchronize, hide, or choose a winner automatically. Report both paths and versions plus a focused summary of changed frontmatter, instructions, sidecars, scripts, and support-file inventory. Ask the user which copy or upstream should become authoritative, then use the reviewed Skills Papa dry-run and apply workflow to reconcile it.
4. If the versions and managed content are equivalent, preserve the universal deployment and ensure Codex configuration contains exactly one entry for the universal `SKILL.md`:

   ```toml
   [[skills.config]]
   path = "/absolute/universal/root/skill-name/SKILL.md"
   enabled = false
   ```

   This is a Codex-only discovery override. Do not disable the universal target in Skills Papa.
5. Before changing Codex configuration, save a timestamped copy under Skills Papa's centralized backup directory. Preserve every unrelated setting and existing skill override. After editing, run `codex --strict-config --version` and, when available, inspect `codex debug prompt-input diagnostic`; a fresh skill list should show one enabled entry. A disabled duplicate can still appear in the raw enumeration. Existing sessions may need to be restarted to refresh their menu.

In a managed installation, the shared Papa entry can have its own stable physical `SKILL.md`. Some clients normalize symlink paths before applying disable rules. Check the resolved path before disabling a duplicate so the rule keeps the intended entry enabled.

## Storage behavior

Original bytes are stored once in a content-addressed object store. Target-specific `SKILL.md` and sidecars are small generated files. On macOS, support files use APFS clone-on-write; Linux requests reflink-or-copy. Ordinary copies are the safe fallback. Hardlinks are disabled by default because a writable hardlink could corrupt the object store; explicitly set `SKILLS_PAPA_ALLOW_HARDLINKS=1` only for immutable filesystems and reviewed workflows.

## Boundaries

- Supported hosts are macOS and Linux; the state lock uses `flock`.
- Input symlinks are rejected to prevent path escape.
- The built-in adapters cover Codex, Claude Code, OpenCode, Qoder, Kiro, Antigravity, and universal roots. Revalidate after those products change their schemas.
- Removed objects are retained for recovery in version 0.3; destructive garbage collection is intentionally not implemented yet.
- Client-owned skills can be marked in `config.owner_managed_skills`; they bypass every target adapter and remain byte-for-byte under their native owner.

A physical project skill directory has one write owner. Codex and Antigravity can both discover `.agents/skills`, and OpenCode can discover project skills from Claude, shared and OpenCode directories. A host can override a shared source with a dedicated one. The console lists confirmed targets and their known readers; a project-specific policy still applies at runtime. [Project distribution](operations.md#local-distribution-and-project-sources)
