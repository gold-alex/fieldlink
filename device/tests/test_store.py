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


# --- regressions from an independent review of the device code ---------------------


def test_revive_puts_dead_lettered_readings_back_in_order(tmp_path):
    store = Store(tmp_path / "state.db")
    for _ in range(4):
        store.enqueue(reading())
    store.settle([], {1: "400 schema", 2: "400 schema"})
    assert [r["seq"] for r in store.peek(10)] == [0, 3]
    assert store.revive([1, 2, 99]) == 2
    assert [r["seq"] for r in store.peek(10)] == [0, 1, 2, 3]
    assert store.dead_letters() == []


def test_dead_letters_that_fall_off_the_table_are_counted(tmp_path, monkeypatch):
    import fieldlink.store as store_module

    monkeypatch.setattr(store_module, "MAX_DEAD", 3)
    store = Store(tmp_path / "state.db")
    for _ in range(5):
        store.enqueue(reading())
    for seq in range(5):
        store.settle([], {seq: "rejected"})
    assert store.stats()["dead"] == 3 and store.stats()["dead_evicted"] == 2


def test_advance_epoch_moves_past_the_backends_and_keeps_the_counter(tmp_path):
    store = Store(tmp_path / "state.db", now=lambda: 1_000)
    store.enqueue(reading())
    assert store.advance_epoch(5_000) == 5_001  # the clock is behind: go one past the backend's
    assert store.advance_epoch(10) == 5_001  # never backwards
    assert store.enqueue(reading())["seq"] == 1 and store.pending() == 2


def test_a_cleared_setting_falls_back_to_the_default(tmp_path):
    store = Store(tmp_path / "state.db")
    store.set_setting("interval_s", 2.0)
    store.clear_setting("interval_s")
    assert store.get_setting("interval_s") is None and store.get_setting("interval_s", 10) == 10


def test_sampling_and_sending_threads_can_share_the_store(tmp_path):
    import threading

    store = Store(tmp_path / "state.db")
    errors = []

    def sampler():
        try:
            for _ in range(300):
                store.enqueue(reading())
        except Exception as e:
            errors.append(e)

    def sender():
        try:
            for _ in range(300):
                batch = store.peek(20)
                store.mark_attempt([r["seq"] for r in batch])
                store.settle([r["seq"] for r in batch])
        except Exception as e:
            errors.append(e)

    threads = [threading.Thread(target=sampler), threading.Thread(target=sender)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    store.settle([r["seq"] for r in store.peek(1000)])
    assert store.pending() == 0 and store.next_seq == 300
