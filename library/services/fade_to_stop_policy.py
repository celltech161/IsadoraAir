"""Shared limits for saved Fade to Stop silence recovery."""

from dataclasses import asdict, dataclass

TIMEOUT_MIN = 5
TIMEOUT_MAX = 120
TIMEOUT_STEP = 5
THRESHOLD_MIN = -70
THRESHOLD_MAX = -35


@dataclass(frozen=True)
class SilenceRecovery:
    enabled: bool = True
    timeout_s: int = 30
    threshold_dbfs: int = -55

    def payload(self):
        return asdict(self)

    @classmethod
    def parse(cls, value):
        if not isinstance(value, dict) or set(value) != {"enabled", "timeout_s", "threshold_dbfs"}:
            raise ValueError("Invalid silence recovery policy")
        policy = cls(**value)
        if not (
            type(policy.enabled) is bool
            and type(policy.timeout_s) is int and TIMEOUT_MIN <= policy.timeout_s <= TIMEOUT_MAX
            and (policy.timeout_s - TIMEOUT_MIN) % TIMEOUT_STEP == 0
            and type(policy.threshold_dbfs) is int and THRESHOLD_MIN <= policy.threshold_dbfs <= THRESHOLD_MAX
        ):
            raise ValueError("Invalid silence recovery policy")
        return policy
