"""2026-12-24 audit, category 6: the per-task event buffer must be bounded by bytes. A long order printing
during an outage or a stalled server must not grow the worker without bound; protocol events and Codex
metering events are never dropped."""
from worker import event_buffer


def test_stdout_is_capped_and_oldest_events_are_dropped(monkeypatch):
    monkeypatch.setattr(event_buffer, "LIMIT", 1000)
    buf = event_buffer.Events()
    for i in range(50):
        buf.append({"kind": "stdout", "payload": {"type": "assistant", "text": "x" * 90, "i": i}})
    assert buf.size <= 1000
    assert buf.dropped > 0
    kept = [e["payload"].get("i") for e in buf.take()]
    kept = [i for i in kept if isinstance(i, int)]
    assert kept == sorted(kept) and kept[-1] == 49       # newest events survive, in order
    assert kept[0] > 0                                    # the oldest went first
    assert len(kept) < 50
    assert len(buf) == 0 and buf.size == 0


def test_take_reports_the_number_dropped_once(monkeypatch):
    monkeypatch.setattr(event_buffer, "LIMIT", 500)
    buf = event_buffer.Events()
    for i in range(20):
        buf.append({"kind": "stdout", "payload": {"type": "assistant", "text": "y" * 100}})
    dropped = buf.dropped
    batch = buf.take()
    notice = [e for e in batch if e["payload"].get("type") == "output_truncated"]
    assert len(notice) == 1 and notice[0]["payload"]["dropped"] == dropped
    assert buf.dropped == 0
    assert not [e for e in buf.take() if e["payload"].get("type") == "output_truncated"]


def test_protocol_and_meter_events_are_never_dropped(monkeypatch):
    def meter(event):
        return event["kind"] == "stdout" and event["payload"].get("type") == "usage"

    monkeypatch.setattr(event_buffer.codex_reporting, "is_meter_event", meter)
    monkeypatch.setattr(event_buffer, "LIMIT", 300)
    buf = event_buffer.Events()
    buf.append({"kind": "started", "payload": {"worker_id": "w"}})
    buf.append({"kind": "stdout", "payload": {"type": "usage", "tokens": 5}})
    for i in range(30):
        buf.append({"kind": "stdout", "payload": {"type": "assistant", "text": "z" * 100, "i": i}})
    buf.append({"kind": "commit", "payload": {"commit_sha": "abc"}})
    batch = buf.take()
    kinds = [(e["kind"], e["payload"].get("type")) for e in batch]
    assert ("started", None) in kinds and ("commit", None) in kinds
    assert ("stdout", "usage") in kinds
    assert buf.size == 0


def test_requeue_keeps_the_cap_and_the_dropped_count(monkeypatch):
    monkeypatch.setattr(event_buffer, "LIMIT", 400)
    buf = event_buffer.Events()
    for i in range(10):
        buf.append({"kind": "stdout", "payload": {"type": "assistant", "text": "q" * 100, "i": i}})
    batch = buf.take()
    dropped = sum(e["payload"].get("dropped", 0) for e in batch if e["payload"].get("type") == "output_truncated")
    buf.put_back(batch)
    assert buf.size <= 400
    assert buf.dropped >= dropped
    again = buf.take()
    assert again[0]["kind"] == "stderr" and again[0]["payload"]["dropped"] >= dropped > 0
    assert again[1:] and all(e["kind"] == "stdout" for e in again[1:])
    assert event_buffer.weight({"a": "bc"}) == 8 + 1 + 2
