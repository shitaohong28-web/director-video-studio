# Review, revision and FINAL

REVIEW_READY dispatches the existing independent Reviewer through workflow
advance/claim, fresh native spawn, identity/event binding and completion. Initial
review is independent; source context is opened only after it is sealed. Reuse
only hash/dependency-valid reports. Current profile changes require a new review.
See modules/video-reviewer-agent/WORKFLOW_CONTRACT.md for exact interfaces.

The original verdict is immutable; delivery routing is separate. Explicit
perception gaps can route a technical candidate to human review but never become
perceptual PASS. Director consumes only executable DIRECTOR_REVISION_TASK entries,
creates a new version, uses patch/resume and returns actual REVISION_DIFF. At most
two evidenced and authorized automatic rounds; uncertain benefit preserves the
current version. Pilot/allow_revisions=false cannot be silently escalated.

Human FINAL requires origin=human_user, decision=approve, watched_full=true,
the actual approval statement, review_sha256, plan_hash and a sealed native
userMessage for the exact current media/Plan token. The explicit statement is
`我已完整观看 REVIEW-媒体hash前12位-Planhash前12位，批准生成 FINAL`
or the exact English statement in the current delivery report. General consent
to production or repository work cannot authorize FINAL. New content invalidates
old approval. P0 Final Gate copies byte-identical media, verifies SHA-256 and
freezes Plan/Patch/Chunk revision. FINALIZED is read only. No automatic FINAL.
