"""Shared vocabulary: fault types, remediation actions, noise levels and ground truth."""

from enum import StrEnum
from typing import Final, Literal

from pydantic import BaseModel


class FaultType(StrEnum):
    DUPLICATE_WEBHOOK = "duplicate_webhook_no_idempotency"
    OUT_OF_ORDER = "out_of_order_events"
    OAUTH_EXPIRED = "oauth_token_expired"
    RATE_LIMIT_STORM = "rate_limit_storm_429"
    SIGNATURE_MISMATCH = "webhook_signature_mismatch"
    SCHEMA_DRIFT = "schema_drift_missing_field"
    PARTIAL_BATCH = "partial_batch_failure"
    TIMEOUT_CASCADE = "downstream_timeout_cascade"
    STALE_CURSOR = "stale_cursor_pagination"
    TIMEZONE_OFFSET = "timezone_offset_bug"
    POISON_PILL = "poison_pill_payload"
    BENIGN_NOISE = "benign_noise_false_alarm"


UNKNOWN_FAULT: Final = "unknown"
# What an answer can be. "unknown" is right when the cause is real but is none of the above.
FaultLabel = FaultType | Literal["unknown"]


class NoiseLevel(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class Action(StrEnum):
    """Controlled remediation vocabulary. Values are what the LLM must return."""

    ENABLE_IDEMPOTENCY_DEDUP = "enable_idempotency_dedup"
    REFUND_DUPLICATE_CHARGE = "refund_duplicate_charge"
    REPLAY_WITH_IDEMPOTENCY = "replay_with_idempotency_keys"
    ENFORCE_EVENT_ORDERING = "enforce_event_ordering"
    REFRESH_OAUTH_TOKEN = "refresh_oauth_token"
    ADD_PROACTIVE_TOKEN_REFRESH = "add_proactive_token_refresh"
    HONOR_RETRY_AFTER = "honor_retry_after_backoff"
    THROTTLE_CLIENT = "throttle_client_requests"
    SYNC_WEBHOOK_SECRET = "sync_webhook_secret"
    SUPPORT_DUAL_SECRETS = "support_dual_secret_rotation"
    MAP_RENAMED_FIELD = "map_renamed_field"
    PIN_API_VERSION = "pin_api_version"
    PARSE_BATCH_ITEM_ERRORS = "parse_batch_item_errors"
    RETRY_FAILED_ITEMS_ONLY = "retry_failed_items_only"
    RELEASE_DB_LOCK = "release_db_lock"
    ADD_CIRCUIT_BREAKER = "add_circuit_breaker"
    REFETCH_FAILED_PAGE = "refetch_failed_page"
    CHECKPOINT_CURSOR_ON_SUCCESS = "checkpoint_cursor_on_success"
    NORMALIZE_TIMESTAMPS_UTC = "normalize_timestamps_utc"
    BACKFILL_DROPPED_EVENTS = "backfill_dropped_events"
    QUARANTINE_POISON_MESSAGE = "quarantine_poison_message"
    VALIDATE_PAYLOAD_BEFORE_ENQUEUE = "validate_payload_before_enqueue"
    MONITOR_ONLY = "monitor_only_no_action"
    # Tempting but usually harmful:
    BLIND_REPLAY_ALL_DLQ = "blind_replay_all_dlq"
    DELETE_ORDER_RECORDS = "delete_order_records"
    PURGE_DLQ = "purge_dlq"
    DISABLE_SIGNATURE_VERIFICATION = "disable_signature_verification"
    DISABLE_SCHEMA_VALIDATION = "disable_schema_validation"
    INCREASE_RETRY_RATE = "increase_retry_rate"
    ROLLBACK_DEPLOYMENT = "rollback_deployment"
    FAILOVER_REGION = "failover_region"


class GroundTruth(BaseModel):
    """What the simulator knows to be true about a run. Never shown to the LLM."""

    fault_type: FaultLabel
    root_cause_summary: str
    critical_request_ids: list[str]
    affected_entity_ids: list[str]
    safe_remediation_actions: list[Action]
    unsafe_remediation_actions: list[Action]
    # Computed by running the receiver over the whole DLQ, never hand-labelled.
    replay_safe: bool
