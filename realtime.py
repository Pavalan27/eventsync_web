"""Thread-safe Server-Sent Events (SSE) broadcaster for real-time EventSync updates."""

from __future__ import annotations

import json
import queue
import threading
from datetime import datetime, timezone


class LiveBroker:
    """In-process pub/sub broker fanning out state changes to connected SSE clients."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subscribers: set[queue.Queue[str]] = set()
        self._seq = 0

    @property
    def subscriber_count(self) -> int:
        with self._lock:
            return len(self._subscribers)

    @property
    def sequence(self) -> int:
        with self._lock:
            return self._seq

    def subscribe(self) -> queue.Queue[str]:
        q: queue.Queue[str] = queue.Queue(maxsize=64)
        with self._lock:
            self._subscribers.add(q)
        return q

    def unsubscribe(self, q: queue.Queue[str]) -> None:
        with self._lock:
            self._subscribers.discard(q)

    def publish(self, event_type: str, payload: dict) -> int:
        """Broadcast an SSE frame to all connected subscribers."""
        now_iso = (
            datetime.now(timezone.utc)
            .replace(tzinfo=None)
            .isoformat(timespec="seconds")
            + "Z"
        )
        with self._lock:
            self._seq += 1
            seq = self._seq
            envelope = {
                "seq": seq,
                "event_type": event_type,
                "server_time": now_iso,
                "payload": payload,
            }
            frame = f"id: {seq}\nevent: {event_type}\ndata: {json.dumps(envelope)}\n\n"
            dead: list[queue.Queue[str]] = []
            for q in self._subscribers:
                try:
                    q.put_nowait(frame)
                except queue.Full:
                    # Drop oldest frame if a slow client lags behind, then retry.
                    try:
                        q.get_nowait()
                        q.put_nowait(frame)
                    except queue.Empty:
                        pass
                    except queue.Full:
                        dead.append(q)
            for q in dead:
                self._subscribers.discard(q)
            return seq


live_broker = LiveBroker()
