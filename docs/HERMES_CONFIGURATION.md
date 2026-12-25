# Hermes Provider Configuration

Set keys under `memory.mnemosyne` in `$HERMES_HOME/config.yaml`. The setup
wizard prompts only for `db_path`, `profile_isolation`, `default_scope`, and
`tools`. Config files are read as UTF-8 and never written or created during read.

```yaml
memory:
  provider: mnemosyne
  mnemosyne:
    default_scope: session
    sync_roles: [user]
    prefetch_total_chars: 8000
```

| Key | Env Override | Default | Behavior |
| --- | --- | --- | --- |
| `db_path` | `MNEMOSYNE_DB_PATH` | unset | Explicit SQLite store path (beats `profile_isolation`). |
| `profile_isolation` | `MNEMOSYNE_PROFILE_ISOLATION` | `false` | Per-profile bank under `banks/<profile>/mnemosyne.db`. |
| `default_scope` | `MNEMOSYNE_DEFAULT_SCOPE` | `session` | Default scope (`session` or `global`) for writes. |
| `tools` | `MNEMOSYNE_TOOLS` | 4 core defaults | `["*"]` exposes all 6 tools; `[]` exposes none. |
| `sync_roles` | `MNEMOSYNE_SYNC_ROLES` | `["user"]` | Capture roles (`user` default; `assistant`/`tool`/`delegation` opt-in; delegation is captured by `on_delegation`). |
| `skip_contexts` | `MNEMOSYNE_SKIP_CONTEXTS` | `cron,flush,subagent,background,skill_loop` | Contexts that skip capture and injection. |
| `ignore_patterns` | `MNEMOSYNE_IGNORE_PATTERNS` | `[]` | Regex filters excluded from automatic capture. |
| `prefetch_total_chars` | `MNEMOSYNE_PREFETCH_TOTAL_CHARS` | `8000` | Aggregate character ceiling for injected prefetch blocks. |
| `include_raw_tool_capture` | `MNEMOSYNE_INCLUDE_RAW_TOOL_CAPTURE` | `false` | Opt-in to include raw tool/delegation turns in prefetch. |
| `open_loops_max_age_days` | `MNEMOSYNE_PREFETCH_OPEN_LOOPS_MAX_AGE_DAYS` | `30` | Skip undated open loops older than N days (`0` disables). |
