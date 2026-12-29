# Video Director

Use `.agents/skills/video-director/SKILL.md`, which routes to the sole canonical
`modules/video-director-agent/skill/SKILL.md`. The root native Agent is Director;
Python and Skills are tools, not Agent instances. Reuse the existing P0/P1,
Orkas/FFmpeg/Whisper, cache, manifests and workflow coordinator.

Read the current task/state first. Load only applicable rules and delta QA.
Creative preferences come from `tools/studio_profiles.py`; personal memory,
environment and assets live outside Git. Do not read archived personal rules as
public defaults. Record the actual profile/rule IDs used for decisions.

Safety and evidence gates cannot be overridden by preferences: native independent
Reviewer, fresh initial context, hash/task-bound sealed receipts; no invented
observations; verified offline local media processing; explicit bounded consent
for external generation; exact-media-and-plan native human approval before FINAL.
Historical FINAL, raw sources and approved versions are immutable. Use original
state/Plan/QA and cache mechanisms, preserve Full Render fallback, limit evidence
based automatic revisions to at most two rounds, and stop repeated checks after
the affected scope passes. Human-First browser control remains mandatory.

New tasks get independent output roots. Resume a specified mutable Job; frozen
Jobs are read only. No automatic publishing, uploads, purchases or model downloads.

## Portable client entry

For macOS, read MACOS.md and launch Studio.command. Use studio_local for
the two supported macOS interview workers only. Require a live, deny-by-default
macOS isolation receipt for both parent and child. Fail closed when unavailable.
Keep the production and native review pipeline on its certified Windows host.
Never use a Mac receipt in place of Windows AppContainer evidence, or vice versa.

For a user installing on Windows x64, start with Studio.cmd and AGENT_CLIENTS.md.
For an authorized Windows preview pilot, use portable review-setup --check,
review-start and review-task as described in DEPENDENCIES.md. Keep both native
tasks in the original Director session. A ready task is still unreviewed.
Use only the task prompt, independent context and actual invocation records.
Never use this path for a production job, approval, revision or distribution.
For tool-only hosts, use director-video over MCP stdio or the local function
adapter. Ask for studio_status and studio_demo first. Only plan a transcript the
operator chose by name in the private inbox. Installing a client, authorizing
a tool, using a paid model and approving a specific preview are separate actions.
Never use a shell to issue your own permit or approve personal client settings.
Only a user-supplied permit_id may start studio_preview. Return relative output
paths, the actual status and remaining human checks. Do not send local transcripts
or media to providers. A tool handshake or a local check cannot certify a native
reviewer. See AGENT_CLIENTS.md for configuration scopes and recovery.
