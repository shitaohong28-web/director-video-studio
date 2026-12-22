# Local profiles

Python 3.12+ is required. No cloud account is needed for configuration or metadata tasks.

Run `python tools/studio_profiles.py context --mode documentary --phase startup`.
The default is generic and contains no personal reference library.
Copy one of `examples/*.json`, edit preferences, then run
`python tools/studio_profiles.py install YOUR_PROFILE.json --activate`.
This writes outside the checkout to `%USERPROFILE%/.video-director` (or
`VIDEO_DIRECTOR_HOME`). The selected configuration never falls back to another
profile on error. Keep this directory outside every Git repository.

Precedence is core safety, necessary task rules, private user preferences,
project preferences, public defaults. Project preferences use the same schema
with `--project FILE`. Unknown keys fail validation. Budget and provider are
preferences; selecting a provider never authorizes spending or uploads.
Project rule packs participate in the same precedence: a user rule with the same
ID wins, and unique project rules remain available. Pack paths are relative to
the private home, including project rules. Use `index --project FILE` to discover
their IDs and `context --project FILE --rule-id ID` to load them within the bounds.
Native Reviewer dispatch includes the selected story, visual, subtitle and music
preferences alongside reviewer focus. Provider, budget and scheduling settings
are not part of that creative review packet.
The existing engine still enforces media isolation, independent native review,
and exact-version human FINAL approval.

Private rule packs have relative paths under the private directory and exact
SHA-256 hashes. The startup context contains identity, counts and an index hash.
`--phase edit|review|research|generate` loads up to 20 applicable rules and 10000
characters (8 rules by default). `index --mode MODE --role ROLE` lists local IDs;
`--rule-id ID` permits targeted loading from the local profile index. Index output
is paginated (20 default, 40 maximum); use `--domain`, `--offset` and `--limit`.
Director and Reviewer select their own roles; they do not receive the whole corpus.
`--job JOB` saves the selected context and rule IDs without touching a frozen Job.
Use a project profile per task; do not change a profile midway through a frozen
production. Old context receipts remain immutable and inspectable.

`install` saves prior versions under `profiles/revisions`. Use `rollback REVISION`
to restore one. `migrate V1.json --out V2.json` upgrades a v1 configuration into a
new file; invalid/unknown fields stop migration. Core upgrades never write to the
private directory. Personal memory and media remain local.

Media installation uses `environment.example.json` as a field guide. Fill actual
local paths and save `environment.json` in the private home, then use the existing
`studio_local.py` launcher. Do not put credentials in this file. An existing
installation can preserve its prior runtime locations. Fresh media setup and
offline isolation must be verified before media production is enabled.
The launcher requires a dedicated code-only Git checkout. For an extracted source
archive, initialize a local Git repository there before media setup; a remote or
commit is not required. Keep private data and media outside that checkout.
