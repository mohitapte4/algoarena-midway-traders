"""Indicators for the team bot. Plain state, no I/O, no clock, no globals."""


class EMA:
    """Exponential moving average, updated in O(1) per price (Week 6)."""

    def __init__(self, span=20):
        self.span = span
        self.alpha = 2.0 / (span + 1)
        self.value = None
        self.n = 0

    def update(self, price):
        """Fold one price in and return the new average."""
        self.n += 1
        if self.value is None:
            self.value = price
        else:
            self.value += self.alpha * (price - self.value)
        return self.value

    @property
    def ready(self):
        """True once the average has seen `span` prices (warm-up done)."""
        return self.n >= self.span
