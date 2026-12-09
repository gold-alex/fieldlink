"""Power-cut fault injection against the REAL device/esp32/storage.py.

A fake `esp32` module (NVS) is injected before storage is imported, so the
module under test is byte-for-byte the one that runs on the board. A power cut
is modelled as an exception raised at one specific durable point inside one
storage operation:

- NVS.commit(), either just before it applies the staged change (uncommitted
  writes are lost, as on real flash) or just after;
- os.rename(tmp, outbox), either just before (the old file is still in place)
  or just after (the new file is).

After each cut, a brand-new NVSStorage is built over the surviving NVS
contents and file (a "reboot") and the pending lines are compared with what
the backend has NOT yet accounted for: a cut may replay already-accounted
readings (duplicates at the backend) but must never lose or hide an unsent
reading, and two different readings must never carry the same seq.
"""

import contextlib
import importlib
import json
import os
import sys
import types
from typing import ClassVar

import pytest

CUT_BEFORE = "before"
CUT_AFTER = "after"

#: Every durable point in a storage operation: the k-th NVS commit, cut just
#: before or just after it applies, for k beyond anything one operation does;
#: plus the single os.rename, cut before or after.
CUT_POINTS = [("commit", idx, when) for idx in range(4) for when in (CUT_BEFORE, CUT_AFTER)] + [
    ("rename", when) for when in (CUT_BEFORE, CUT_AFTER)
]


class PowerCut(Exception):
    """The power went here: nothing after this point ran."""


class FakeNVS:
    """esp32.NVS semantics: staged writes, commit() makes them durable.

    One durable backing dict per namespace, shared across instances (flash
    contents survive a reboot; staged-but-uncommitted writes do not).
    """

    durable: ClassVar[dict] = {}

    def __init__(self, namespace):
        self._backing = self.durable.setdefault(namespace, {})
        self._staged = {}
        self._armed = None  # (commit index, when), index counted from arming
        self._commits = 0

    @classmethod
    def wipe(cls):
        cls.durable = {}

    def arm_commit_cut(self, idx, when):
        self._armed = (idx, when)
        self._commits = 0

    def set_i32(self, key, value):
        if not -(2**31) <= value < 2**31:
            raise OverflowError(key)
        self._staged[("i", key)] = value

    def get_i32(self, key):
        k = ("i", key)
        if k in self._staged:
            return self._staged[k]
        if k in self._backing:
            return self._backing[k]
        raise OSError(key)

    def set_blob(self, key, data):
        self._staged[("b", key)] = bytes(data)

    def get_blob(self, key, buf):
        k = ("b", key)
        data = self._staged.get(k, self._backing.get(k))
        if data is None:
            raise OSError(key)
        buf[: len(data)] = data
        return len(data)

    def commit(self):
        if self._armed is not None and self._commits == self._armed[0]:
            when = self._armed[1]
            self._armed = None
            if when == CUT_BEFORE:
                self._staged = {}  # the cut loses everything uncommitted
                raise PowerCut("nvs commit cut before apply")
            self._backing.update(self._staged)
            self._staged = {}
            raise PowerCut("nvs commit cut after apply")
        self._commits += 1
        self._backing.update(self._staged)
        self._staged = {}


class RenameCutter:
    """os.rename wrapper: raises PowerCut before or after the first rename
    once armed."""

    def __init__(self, real):
        self._real = real
        self.armed_with = None

    def __call__(self, src, dst):
        if self.armed_with == CUT_BEFORE:
            self.armed_with = None
            raise PowerCut("rename cut before apply")
        self._real(src, dst)
        if self.armed_with == CUT_AFTER:
            self.armed_with = None
            raise PowerCut("rename cut after apply")


class Rig:
    """One scenario bench: a real-storage NVSStorage over a fake NVS in a
    fresh directory. `reboot()` is a new storage object over what survived."""

    def __init__(self, storage, rename_cutter):
        self.storage = storage
        self._cutter = rename_cutter
        self.st = storage.NVSStorage("outbox.txt")

    def reboot(self):
        self.st = self.storage.NVSStorage("outbox.txt")
        return self.st

    def fill(self, n):
        for i in range(n):
            self.st.append_line(line(i))

    def arm(self, cut_point):
        kind = cut_point[0]
        if kind == "commit":
            self.st._nvs.arm_commit_cut(cut_point[1], cut_point[2])
        else:
            self._cutter.armed_with = cut_point[1]


def line(i):
    return json.dumps([i, 1000 + i, None, None, None])


def pending_seqs(st):
    return [json.loads(text)[0] for text in st.iter_lines()]


def assert_no_loss(st, must_survive, universe):
    """Every reading the backend has not accounted for is still pending;
    anything else pending was already accounted for (a duplicate at most)."""
    got = pending_seqs(st)
    missing = set(must_survive) - set(got)
    assert not missing, f"unsent readings lost or hidden: {sorted(missing)}; pending: {sorted(got)[:20]}..."
    assert set(got) <= set(universe), f"invented readings: {sorted(set(got) - set(universe))}"


@pytest.fixture
def rig(tmp_path, monkeypatch):
    """The REAL device/esp32/storage.py (on sys.path via conftest), freshly
    imported over a fake esp32 module, in a fresh working directory."""
    FakeNVS.wipe()
    fake_esp32 = types.ModuleType("esp32")
    fake_esp32.NVS = FakeNVS
    monkeypatch.setitem(sys.modules, "esp32", fake_esp32)
    sys.modules.pop("storage", None)
    monkeypatch.chdir(tmp_path)
    storage = importlib.import_module("storage")
    cutter = RenameCutter(os.rename)
    monkeypatch.setattr(os, "rename", cutter)
    return Rig(storage, cutter)


# ---------------------------------------------------------------------------
# drop_first (settle a sent batch)
# ---------------------------------------------------------------------------


def run_drop(rig, n, cut_point):
    rig.arm(cut_point)
    with contextlib.suppress(PowerCut):
        rig.st.drop_first(n)
    rig.reboot()


@pytest.mark.parametrize("cut_point", CUT_POINTS, ids=str)
def test_drop_first_without_compaction(rig, cut_point):
    """50 of 100 settled, skip stays small: the cursor commit is the only
    durable point. The 50 unsent readings must survive every cut."""
    rig.fill(100)
    run_drop(rig, 50, cut_point)
    assert_no_loss(rig.st, must_survive=range(50, 100), universe=range(100))


@pytest.mark.parametrize("cut_point", CUT_POINTS, ids=str)
def test_drop_first_that_compacts(rig, cut_point):
    """1100-file with skip 500, settling 50 more compacts (rewrite + rename +
    skip reset). The 550 readings never accounted for must survive every cut."""
    rig.fill(1100)
    rig.st.drop_first(500)  # setup: plain cursor move, its commits are not cut
    run_drop(rig, 50, cut_point)
    assert_no_loss(rig.st, must_survive=range(550, 1100), universe=range(1100))


@pytest.mark.parametrize("cut_point", CUT_POINTS, ids=str)
def test_full_drain_with_skip_then_new_appends(rig, cut_point):
    """skip 8 of 20, settling the remaining 12 drains the file. All 20 are
    accounted for, so loss is impossible -- but a cut must not leave the skip
    cursor stale over the empty file, which would hide readings appended
    after the reboot."""
    rig.fill(20)
    rig.st.drop_first(8)
    run_drop(rig, 12, cut_point)
    rig.st.append_line(line(100))  # a new reading after the reboot
    assert 100 in pending_seqs(rig.st), "a post-reboot reading is hidden by a stale skip cursor"
    assert set(pending_seqs(rig.st)) <= set(range(20)) | {100}


@pytest.mark.parametrize("cut_point", CUT_POINTS, ids=str)
def test_prepend_lines_revives_to_the_head(rig, cut_point):
    """Reviving 2 dead-lettered readings in front of 12 pending ones (skip 8
    of 20): the 12 pending readings must survive every cut. The revived ones
    were already dead-lettered by the backend (accounted for as rejected) and
    live in Core RAM until the rewrite lands, so a cut inside the operation
    may lose them -- but it must never hide the live pending ones behind a
    stale skip cursor over the rewritten file."""
    rig.fill(20)
    rig.st.drop_first(8)
    rig.arm(cut_point)
    with contextlib.suppress(PowerCut):
        rig.st.prepend_lines([line(3), line(4)])  # revived: smallest outstanding seqs
    rig.reboot()
    assert_no_loss(rig.st, must_survive=range(8, 20), universe=range(20))


def test_prepend_lines_orders_revived_at_the_head(rig):
    """Without a cut: the revived readings come back at the head, ahead of
    everything still pending."""
    rig.fill(20)
    rig.st.drop_first(8)
    rig.st.prepend_lines([line(3), line(4)])
    rig.reboot()
    assert pending_seqs(rig.st) == [3, 4, *list(range(8, 20))]


# ---------------------------------------------------------------------------
# Core.enqueue: the append lands before the seq commit
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("when", [CUT_BEFORE, CUT_AFTER])
def test_enqueue_cut_never_reuses_a_seq(rig, when):
    """A cut between the outbox append and the seq commit leaves the file one
    seq ahead of the counter. The next Core over that state must never hand
    out a seq the file is already holding: two different readings with one
    seq is a silent backend drop of one of them."""
    core = rig_core(rig)
    core.enqueue(1_000_000, {"temp_c": 20})
    core.enqueue(1_000_100, {"temp_c": 21})
    rig.st._nvs.arm_commit_cut(0, when)  # the seq commit of the next enqueue
    with pytest.raises(PowerCut):
        core.enqueue(1_000_200, {"temp_c": 22})
    rig.reboot()
    core2 = rig_core(rig)
    core2.enqueue(1_000_300, {"temp_c": 23})
    rows = [json.loads(text) for text in rig.st.iter_lines()]
    seqs = [row[0] for row in rows]
    assert len(set(seqs)) == len(seqs), f"two different readings share a seq: {rows}"
    assert [row[1] for row in rows] == [1_000_000, 1_000_100, 1_000_200, 1_000_300]
    assert seqs == [0, 1, 2, 3]


def rig_core(rig):
    import flcore

    core = flcore.Core(rig.st, rand=lambda: 0.5)
    core.init_epoch(1_765_150_000)
    return core
