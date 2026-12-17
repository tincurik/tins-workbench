"""FSRS scheduling for study/rehearse, standard library only. It replaces the `fsrs` package, one stranger's import inside the Workbench server ("rebuild our tools
carefully"). Same names and the same card dicts, so study/items.jsonl needs no change. Rehearsal runs with no learning or relearning steps, so those are all that is here.
Number for number the same as py-fsrs 6.3.2 (test_fsrs_lite.py).
"""
import enum
import math
import random
import time
from datetime import datetime, timedelta, timezone

DEFAULT = (0.212, 1.2931, 2.3065, 8.2956, 6.4133, 0.8334, 3.0194, 0.001, 1.8722, 0.1666, 0.796, 1.4835, 0.0614, 0.2629, 1.6483, 0.6014, 1.8729, 0.5425, 0.0912, 0.0658, 0.1542)
S_MIN, D_MIN, D_MAX = 0.001, 1.0, 10.0
FUZZ = ((2.5, 7.0, 0.15), (7.0, 20.0, 0.1), (20.0, math.inf, 0.05))


class State(enum.IntEnum):
    Learning = 1
    Review = 2
    Relearning = 3


class Rating(enum.IntEnum):
    Again = 1
    Hard = 2
    Good = 3
    Easy = 4


class Card:
    def __init__(self, card_id=None, state=State.Learning, step=None, stability=None, difficulty=None, due=None, last_review=None):
        if card_id is None:
            card_id = int(datetime.now(timezone.utc).timestamp() * 1000)
            time.sleep(0.001)                                 # two cards made in a row keep different ids
        self.card_id = card_id
        self.state = state
        self.step = 0 if state == State.Learning and step is None else step
        self.stability = stability
        self.difficulty = difficulty
        self.due = due or datetime.now(timezone.utc)
        self.last_review = last_review

    def to_dict(self):
        return {"card_id": self.card_id, "state": self.state.value, "step": self.step, "stability": self.stability, "difficulty": self.difficulty,
                "due": self.due.isoformat(), "last_review": self.last_review.isoformat() if self.last_review else None}

    @classmethod
    def from_dict(cls, d):
        return cls(card_id=int(d["card_id"]), state=State(int(d["state"])), step=d["step"], stability=float(d["stability"]) if d["stability"] else None,
                   difficulty=float(d["difficulty"]) if d["difficulty"] else None, due=datetime.fromisoformat(d["due"]),
                   last_review=datetime.fromisoformat(d["last_review"]) if d["last_review"] else None)


class Scheduler:
    def __init__(self, desired_retention=0.9, learning_steps=(), relearning_steps=(), maximum_interval=36500, enable_fuzzing=True, parameters=DEFAULT):
        if learning_steps or relearning_steps:
            raise ValueError("fsrs_lite has no learning steps: rehearsal never used them")
        self.w = tuple(parameters)
        self.retention = desired_retention
        self.max_ivl = maximum_interval
        self.fuzz = enable_fuzzing
        self.decay = -self.w[20]
        self.factor = 0.9 ** (1 / self.decay) - 1

    def get_card_retrievability(self, card, now=None):
        if card.last_review is None or card.stability is None:
            return 0
        now = now or datetime.now(timezone.utc)
        return (1 + self.factor * max(0, (now - card.last_review).days) / card.stability) ** self.decay

    def review_card(self, card, rating, now=None):
        """(a new card, the rating): the old card is left as it was."""
        if now is not None and now.tzinfo != timezone.utc:
            raise ValueError("datetime must be timezone-aware and set to UTC")
        now = now or datetime.now(timezone.utc)
        c = Card(card.card_id, card.state, card.step, card.stability, card.difficulty, card.due, card.last_review)
        days = (now - c.last_review).days if c.last_review else None
        if c.stability is None or c.difficulty is None:
            c.stability = self._s_init(rating)
            c.difficulty = self._d_init(rating)
        else:
            c.stability = self._short(c.stability, rating) if days is not None and days < 1 else self._next_s(c.difficulty, c.stability, self.get_card_retrievability(c, now), rating)
            c.difficulty = self._next_d(c.difficulty, rating)
        c.state, c.step = State.Review, None
        c.due = now + timedelta(days=self._fuzzed(self._interval(c.stability)))
        c.last_review = now
        return c, rating

    def _s_init(self, r):
        return max(self.w[r - 1], S_MIN)

    def _d_raw(self, r):
        return self.w[4] - math.e ** (self.w[5] * (r - 1)) + 1

    def _d_init(self, r):
        return min(max(self._d_raw(r), D_MIN), D_MAX)

    def _interval(self, s):
        return min(max(round((s / self.factor) * (self.retention ** (1 / self.decay) - 1)), 1), self.max_ivl)

    def _short(self, s, r):
        inc = math.e ** (self.w[17] * (r - 3 + self.w[18])) * s ** -self.w[19]
        if r != Rating.Again:
            inc = max(inc, 1.0)
        return max(s * inc, S_MIN)

    def _next_d(self, d, r):
        delta = -(self.w[6] * (r - 3))
        moved = d + (10.0 - d) * delta / 9.0
        return min(max(self.w[7] * self._d_raw(Rating.Easy) + (1 - self.w[7]) * moved, D_MIN), D_MAX)

    def _next_s(self, d, s, ret, r):
        if r == Rating.Again:
            w = self.w
            out = min(w[11] * d ** -w[12] * ((s + 1) ** w[13] - 1) * math.e ** ((1 - ret) * w[14]), s / math.e ** (w[17] * w[18]))
        else:
            w = self.w
            hard = w[15] if r == Rating.Hard else 1
            easy = w[16] if r == Rating.Easy else 1
            out = s * (1 + math.e ** w[8] * (11 - d) * s ** -w[9] * (math.e ** ((1 - ret) * w[10]) - 1) * hard * easy)
        return max(out, S_MIN)

    def _fuzzed(self, days):
        if not self.fuzz or days < 2.5:
            return days
        delta = 1.0
        for start, end, f in FUZZ:
            delta += f * max(min(float(days), end) - start, 0.0)
        low, high = round(days - delta), round(days + delta)
        low, high = max(2, low), min(high, self.max_ivl)
        low = min(low, high)
        return min(round(random.random() * (high - low + 1) + low), self.max_ivl)
