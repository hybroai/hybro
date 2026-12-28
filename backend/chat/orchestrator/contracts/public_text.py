"""Coalescing of public text that ``common/public_text.py`` has redacted."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime, timedelta

DEFAULT_COALESCE_INTERVAL_MS = 65
DEFAULT_COALESCE_MAX_UTF8_BYTES = 384


@dataclass(frozen=True, slots=True)
class PublicTextDelta:
    event_id: str
    content_index: int
    delta_index: int
    start_offset: int
    end_offset: int
    delta: str


class PublicTextCoalescer:
    """Coalesce sanitized text and assign restart-stable semantic identity."""

    def __init__(
        self,
        *,
        run_id: str,
        internal_turn_id: str,
        message_id: str,
        content_index: int = 0,
        start_offset: int = 0,
        next_delta_index: int = 0,
        interval_ms: int = DEFAULT_COALESCE_INTERVAL_MS,
        max_utf8_bytes: int = DEFAULT_COALESCE_MAX_UTF8_BYTES,
    ) -> None:
        self.run_id = run_id
        self.internal_turn_id = internal_turn_id
        self.message_id = message_id
        self.content_index = content_index
        self.offset = start_offset
        self.delta_index = next_delta_index
        self.interval = timedelta(milliseconds=interval_ms)
        self.max_utf8_bytes = max_utf8_bytes
        self._pending = ""
        self._last_flush_at: datetime | None = None

    def add(self, text: str, *, now: datetime) -> list[PublicTextDelta]:
        if text:
            self._pending += text
            if self._last_flush_at is None:
                self._last_flush_at = now
        deltas: list[PublicTextDelta] = []
        while len(self._pending.encode("utf-8")) >= self.max_utf8_bytes:
            deltas.append(self._flush_prefix(now=now, force_bound=True))
        if (
            self._pending
            and self._last_flush_at is not None
            and now - self._last_flush_at >= self.interval
        ):
            deltas.append(self._flush_prefix(now=now, force_bound=False))
        return deltas

    def timed_flush(self, *, now: datetime) -> list[PublicTextDelta]:
        """Flush pending safe text when the wall-clock timer fires."""

        if not self._pending:
            return []
        return [self._flush_prefix(now=now, force_bound=False)]

    def semantic_flush(self, *, now: datetime) -> list[PublicTextDelta]:
        deltas: list[PublicTextDelta] = []
        while self._pending:
            deltas.append(self._flush_prefix(now=now, force_bound=True))
        return deltas

    def flush(self, *, now: datetime) -> PublicTextDelta:
        if not self._pending:
            raise ValueError("cannot flush an empty public text coalescer")
        return self._flush_prefix(now=now, force_bound=True)

    def _flush_prefix(self, *, now: datetime, force_bound: bool) -> PublicTextDelta:
        if not self._pending:
            raise ValueError("cannot flush an empty public text coalescer")
        delta = self._bounded_prefix() if force_bound else self._pending
        self._pending = self._pending[len(delta) :]
        start = self.offset
        end = start + len(delta)
        digest = hashlib.sha256(delta.encode("utf-8")).hexdigest()[:24]
        identity = ":".join(
            (
                self.run_id,
                self.internal_turn_id,
                self.message_id,
                str(self.content_index),
                str(start),
                str(end),
                digest,
            )
        )
        result = PublicTextDelta(
            event_id=f"public:text:{hashlib.sha256(identity.encode()).hexdigest()}",
            content_index=self.content_index,
            delta_index=self.delta_index,
            start_offset=start,
            end_offset=end,
            delta=delta,
        )
        self.offset = end
        self.delta_index += 1
        self._last_flush_at = now
        return result

    def _bounded_prefix(self) -> str:
        used = 0
        chars: list[str] = []
        for char in self._pending:
            width = len(char.encode("utf-8"))
            if chars and used + width > self.max_utf8_bytes:
                break
            if not chars and width > self.max_utf8_bytes:
                raise ValueError("UTF-8 chunk bound is smaller than one code point")
            chars.append(char)
            used += width
        return "".join(chars)
