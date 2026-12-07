"""Process-local quotas for the voice WebSocket."""

from time import monotonic


class TokenBucket:
    def __init__(self, rate, burst):
        self.rate = rate
        self.burst = self.tokens = burst
        self.updated = monotonic()

    def allow(self, cost=1):
        now = monotonic()
        self.tokens = min(self.burst, self.tokens + (now - self.updated) * self.rate)
        self.updated = now
        if self.tokens < cost:
            return False
        self.tokens -= cost
        return True


class ConnectionLimits:
    def __init__(self, settings):
        self.rate = settings.connect_per_minute / 60
        self.burst = settings.connect_burst
        self.total = TokenBucket(settings.connect_global_per_minute / 60,
                                 settings.connect_global_burst)
        self.clients = {}

    def allow(self, peer):
        if not self.total.allow():
            return "global_budget"
        if peer not in self.clients:
            # Reclaim only fully replenished buckets so rotating IPs cannot reset a quota.
            if len(self.clients) >= 4096:
                now = monotonic()
                self.clients = {
                    key: bucket for key, bucket in self.clients.items()
                    if now - bucket.updated < (bucket.burst - bucket.tokens) / bucket.rate
                }
                if len(self.clients) >= 4096:
                    return "peer_capacity"
            self.clients[peer] = TokenBucket(self.rate, self.burst)
        if not self.clients[peer].allow():
            return "peer_budget"
        return None
