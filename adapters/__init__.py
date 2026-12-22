"""Engine adapters for Interpres-Atom 2.0 (see docs/v2/ARCHITECTURE.md)."""

from adapters.base import (
    AdapterError,
    DocumentAdapter,
    EngineNotConfigured,
    EngineRejected,
    EngineTimeout,
    EngineUnavailable,
    HealthInfo,
    InputTooLarge,
    JobNotFound,
    JobResult,
    JobState,
    JobStatus,
    ResultNotReady,
    TooManyJobs,
    UnsupportedInput,
)

__all__ = [
    "AdapterError",
    "DocumentAdapter",
    "EngineNotConfigured",
    "EngineRejected",
    "EngineTimeout",
    "EngineUnavailable",
    "HealthInfo",
    "InputTooLarge",
    "JobNotFound",
    "JobResult",
    "JobState",
    "JobStatus",
    "ResultNotReady",
    "TooManyJobs",
    "UnsupportedInput",
]
