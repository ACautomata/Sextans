from __future__ import annotations

import time
from uuid import uuid4

from application.ratelimit.model import RateLimitDecision, RateLimitRule

_SLIDING_WINDOW_SCRIPT = """
local key = KEYS[1]
local now = tonumber(ARGV[1])
local window = tonumber(ARGV[2])
local limit = tonumber(ARGV[3])
local member = ARGV[4]

redis.call('ZREMRANGEBYSCORE', key, '-inf', now - window)
local count = redis.call('ZCARD', key)
if count >= limit then
  local oldest = redis.call('ZRANGE', key, 0, 0, 'WITHSCORES')
  local retry = 1
  if oldest[2] then
    retry = math.ceil(tonumber(oldest[2]) + window - now)
    if retry < 1 then retry = 1 end
  end
  return {0, 0, retry}
end
redis.call('ZADD', key, now, member)
redis.call('EXPIRE', key, window + 1)
return {1, limit - count - 1, 0}
"""


class RedisSlidingWindowLimiter:
    """Atomic Redis sorted-set sliding window rate limiter."""

    def __init__(self, client, prefix: str = "ratelimit") -> None:
        self._client = client
        self._prefix = prefix
        self._script = client.register_script(_SLIDING_WINDOW_SCRIPT)

    def hit(
        self, rule: RateLimitRule, key: str, now: float | None = None
    ) -> RateLimitDecision:
        moment = time.time() if now is None else now
        member = f"{moment}:{uuid4().hex}"
        allowed, remaining, retry_after = self._script(
            keys=[f"{self._prefix}:{rule.name}:{key}"],
            args=[moment, rule.window_seconds, rule.limit, member],
        )
        return RateLimitDecision(
            allowed=bool(allowed),
            remaining=int(remaining),
            retry_after=int(retry_after),
        )
