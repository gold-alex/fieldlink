import sqlite3

import pytest

from fieldlink.store import Store


def reading(ts=1):
    return {"ts": ts, "temp_c": 20.0, "on_mains": True}


def test_seq_is_monotonic_and_survives_restart(tmp_path):
    path = tmp_path / "state.db"
    store = Store(path)
    assert [store.enqueue(reading())["seq"] for _ in range(3)] == [0, 1, 2]
    epoch = store.epoch
    store.settle([0, 1, 2])
    store.close()

    reopened = Store(path)
    assert reopened.epoch == epoch
    # The outbox is empty, yet the counter did not start over.
    assert reopened.enqueue(reading())["seq"] == 3


def test_a_new_state_file_gets_a_newer_epoch(tmp_path):
    first = Store(tmp_path / "a.db", now=lambda: 1_000_000)
    second = Store(tmp_path / "b.db", now=lambda: 1_000_500)
    assert second.epoch > first.epoch
    assert second.next_seq == 0


def test_unsent_readings_survive_a_crash(tmp_path):
    path = tmp_path / "state.db"
    store = Store(path)
    for i in range(5):
        store.enqueue(reading(ts=i))
    del store  # no close(): the process just died

    reopened = Store(path)
    assert [r["seq"] for r in reopened.peek(10)] == [0, 1, 2, 3, 4]
    assert reopened.pending() == 5


def test_peek_is_oldest_first_and_does_not_remove(tmp_path):
    store = Store(tmp_path / "s.db")
    for i in range(5):
        store.enqueue(reading(ts=i))
    assert [r["seq"] for r in store.peek(2)] == [0, 1]
    assert store.pending() == 5
    store.settle([0, 1])
    assert [r["seq"] for r in store.peek(10)] == [2, 3, 4]
    assert store.oldest_ts() == 2


def test_rejected_readings_are_kept_for_inspection(tmp_path):
    store = Store(tmp_path / "s.db")
    for _ in range(3):
        store.enqueue(reading())
    store.settle([0, 2], dead={1: "temp_c out of range"})
    assert store.pending() == 0
    dead = store.dead_letters()
    assert [(d["seq"], d["reason"]) for d in dead] == [(1, "temp_c out of range")]
    assert dead[0]["reading"]["seq"] == 1


def test_outbox_is_bounded_and_drops_the_oldest(tmp_path):
    store = Store(tmp_path / "s.db", max_outbox=3)
    for _ in range(5):
        store.enqueue(reading())
    assert [r["seq"] for r in store.peek(10)] == [2, 3, 4]
    assert store.stats()["dropped"] == 2
    assert store.next_seq == 5


def test_enqueue_is_atomic(tmp_path):
    store = Store(tmp_path / "s.db")
    store.enqueue(reading())
    with pytest.raises(TypeError):
        store.enqueue({"ts": object()})  # cannot be serialised
    # The failed enqueue consumed no seq and left no transaction open.
    assert store.next_seq == 1
    assert store.enqueue(reading())["seq"] == 1


def test_settings_round_trip(tmp_path):
    path = tmp_path / "s.db"
    store = Store(path)
    assert store.get_setting("interval_s", 10) == 10
    store.set_setting("interval_s", 30.0)
    store.set_setting("acks", ["a", "b"])
    store.close()
    again = Store(path)
    assert again.get_setting("interval_s") == 30.0
    assert again.get_setting("acks") == ["a", "b"]
    assert sqlite3.connect(path).execute("PRAGMA journal_mode").fetchone()[0] == "wal"
