"""Local scheduling policy. A declared model name is not an execution receipt.

The historical active_review_mode denotes the *requested* adapter only. Nothing
here authorizes data transfer or claims a provider has viewed any content.
"""
from __future__ import annotations

import re
from typing import Any

SCHEMA_VERSION = 1

MODE_STANDARD = "standard_evidence_plus_human"
MODE_ASTRA_NATIVE_AV = "gpt_6_3_astra_native_av"

ASTRA_MODEL_RE = re.compile(r"^(?:openai/)?gpt[-_.\s]?6\.3[-_.\s]?astra(?:[-_.\s][a-z0-9._-]+)?$", re.IGNORECASE)


def is_gpt_6_3_astra(model_name: str | None) -> bool:
    """精确识别 GPT-6.3 Astra 系列模型标识，拒绝泛化关键词误匹配。"""
    if not isinstance(model_name, str) or not model_name.strip():
        return False
    return bool(ASTRA_MODEL_RE.fullmatch(model_name.strip()))


def detect_review_capabilities(
    model_name: str | None = None,
    *,
    enable_native_av: bool = False,
    privacy_policy: str = "LOCAL_MEDIA_ONLY",
    media_consent: dict[str, Any] | None = None,
    media_sha256: str | None = None,
    plan_hash: str | None = None,
) -> dict[str, Any]:
    """执行确定性审片能力检测，并在条件不满足时安全降级到标准转录+指标+人工流程。"""
    raw_model = (model_name or "").strip() or "unspecified-model"
    astra_capable = is_gpt_6_3_astra(raw_model)

    downgrade_reasons: list[str] = []
    if not astra_capable:
        downgrade_reasons.append("MODEL_WITHOUT_NATIVE_AV: 当前模型非 GPT-6.3 Astra，保持标准转录+指标+人工看听流程。")
    if not enable_native_av:
        downgrade_reasons.append("NATIVE_AV_NOT_OPTED_IN: 用户未显式启用可选原生音视频审片模式。")
    if privacy_policy != "USER_AUTHORIZED_NATIVE_AV":
        downgrade_reasons.append(
            f"PRIVACY_BOUNDARY_{privacy_policy}: 当前处于本地隔离媒体边界，禁止外发原始音视频帧或音频流。"
        )

    consent_valid = False
    if isinstance(media_consent, dict):
        c_sha = str(media_consent.get("media_sha256") or "").strip().lower()
        c_by = str(media_consent.get("authorized_by") or "").strip()
        c_scope = str(media_consent.get("scope") or "").strip()
        c_acct = str(media_consent.get("account_boundary") or "").strip()
        sha_matches = bool(
            isinstance(media_sha256, str) and re.fullmatch("[a-f0-9]{64}", media_sha256)
            and c_sha == media_sha256
            and isinstance(plan_hash, str) and re.fullmatch("[a-f0-9]{64}", plan_hash)
            and ("plan_hash" not in media_consent or media_consent["plan_hash"] == plan_hash)
        )
        if (
            media_consent.get("granted") is True
            and bool(c_by)
            and c_scope in {"candidate_review", "review", "fictional_public_showcase_review"}
            and c_acct == "user_owned_account"
            and bool(c_sha)
            and sha_matches
        ):
            consent_valid = True
        else:
            downgrade_reasons.append("MEDIA_CONSENT_INVALID_OR_STALE: 媒体外发授权缺失、未绑定当前候选哈希或未声明用户自有账号边界。")
    elif enable_native_av and astra_capable:
        downgrade_reasons.append("MISSING_MEDIA_CONSENT: 启用原生音视频审片须提供绑定当前候选哈希的用户显式授权。")

    native_av_active = bool(astra_capable and enable_native_av is True and privacy_policy == "USER_AUTHORIZED_NATIVE_AV" and consent_valid)
    active_mode = MODE_ASTRA_NATIVE_AV if native_av_active else MODE_STANDARD

    return {
        "schema_version": SCHEMA_VERSION,
        "declared_model": raw_model,
        "model_supports_native_av": astra_capable,
        "native_av_requested": bool(enable_native_av),
        "privacy_policy": privacy_policy,
        "media_consent_verified": consent_valid,
        "active_review_mode": active_mode,
        "execution_status": "NOT_RUN",
        "provider_verified": False,
        "raw_media_disclosure": False,
        "consent_scope": c_scope if consent_valid else None,
        "downgraded": not native_av_active and bool(enable_native_av or astra_capable),
        "downgrade_reasons": [] if native_av_active else downgrade_reasons,
        "binding": {
            "media_sha256": media_sha256,
            "plan_hash": plan_hash,
        },
        "capabilities": {
            "transcript_and_structure_audit": True,
            "deterministic_signal_metrics": True,
            "native_audio_video_inspection": native_av_active,
            "can_claim_real_audiovisual_viewing": False,
            "human_continuous_viewing_required": True,
            "human_final_approval_required": True,
        },
        "account_and_privacy_boundary": {
            "credentials_stored_in_repo": False,
            "account_ownership": "user_owned_account_only",
            "silent_media_upload_allowed": False,
        },
        "claim_boundary": (
            "已核对申请中的候选标识。尚未调用模型，未传输或观看音视频。"
            "需要真实执行记录和本人完整看听。"
            if native_av_active
            else "当前采用标准审片模式（本地转录 + 音画量化指标 + 人工连续看听）；"
                 "严禁将纯文本模型推断冒充真实视听观看或口型验收。"
        ),
    }


def build_native_av_review_contract(
    *,
    plan_hash: str,
    media_sha256: str,
    capability_report: dict[str, Any],
    focus_ranges: list[list[float]] | None = None,
) -> dict[str, Any]:
    """为审片器构造版本绑定的审片执行契约，防跨版本复用或冒充原生视听。"""
    if any(not isinstance(v, str) or not re.fullmatch("[0-9a-f]{64}", v) for v in (plan_hash, media_sha256)):
        raise ValueError("NATIVE_AV_CONTRACT_UNBOUND: 必须绑定精确 plan_hash 与 media_sha256")
    active = capability_report.get("active_review_mode") == MODE_ASTRA_NATIVE_AV
    cap_bind = capability_report.get("binding") or {}
    if cap_bind.get("media_sha256") and cap_bind["media_sha256"] != media_sha256:
        raise ValueError("STALE_CAPABILITY_BINDING: 能力授权绑定与当前候选媒体哈希不一致")
    if cap_bind.get("plan_hash") and cap_bind["plan_hash"] != plan_hash:
        raise ValueError("STALE_PLAN_BINDING: 能力授权绑定与当前计划哈希不一致")

    if active and (cap_bind.get("media_sha256") != media_sha256 or cap_bind.get("plan_hash") != plan_hash
                   or capability_report.get("privacy_policy") != "USER_AUTHORIZED_NATIVE_AV"
                   or capability_report.get("media_consent_verified") is not True
                   or not is_gpt_6_3_astra(capability_report.get("declared_model"))):
        raise ValueError("NATIVE_AV_CONTRACT_UNBOUND: missing exact request binding")
    if not active:
        return {
            "schema_version": SCHEMA_VERSION,
            "status": "FALLBACK_TO_STANDARD_EVIDENCE_AND_HUMAN",
            "active_review_mode": MODE_STANDARD,
            "plan_hash": plan_hash,
            "media_sha256": media_sha256,
            "raw_media_disclosure": False,
            "downgrade_reasons": capability_report.get("downgrade_reasons") or [],
            "allowed_evidence": ["subtitles", "transcript_anchors", "deterministic_signal_metrics", "chunk_sync_inventory"],
            "human_final_approval_required": True,
        }

    return {
        "schema_version": SCHEMA_VERSION,
        "status": "READY_FOR_USER_AUTHORIZED_NATIVE_AV_REVIEW",
        "active_review_mode": MODE_ASTRA_NATIVE_AV,
        "declared_model": capability_report.get("declared_model"),
        "plan_hash": plan_hash,
        "media_sha256": media_sha256,
        "raw_media_disclosure": False,
        "execution_status": "NOT_RUN",
        "provider_verified": False,
        "account_boundary": "user_owned_account_only",
        "focus_ranges": focus_ranges or [],
        "inspection_dimensions": [
            "native_lipsync_observation",
            "native_audio_clarity_and_pacing",
            "native_visual_continuity_and_cuts",
            "subtitle_readability_on_frame",
        ],
        "prohibitions": [
            "禁止跳过版本哈希校验复用旧候选审片结论",
            "禁止绕过人工最终批准直接生成 FINAL_MASTER.mp4",
            "禁止将未经用户授权的第三方素材外发至云端",
        ],
        "human_final_approval_required": True,
    }
