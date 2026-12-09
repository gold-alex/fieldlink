"""Board-side durable state for the FieldLink ESP32 firmware.

Two stores, behind the storage interface flcore.Core is written against:

- esp32.NVS (namespace "fieldlink") for seq, epoch, interval, dropped, and the
  read cursor ("skip"); plus small JSON blobs for the acks/handled lists.
  NVS holds 32-bit signed ints: seq at one reading per second fits ~68 years,
  and the epoch is stored two's-complement (see flcore) so the wire's full
  uint32 range fits.
- One text file ("outbox.txt") of unsent readings, one compact JSON list per
  line, appended in sampling order.

Power-cut rule, kept by every operation below: inside one operation the skip
cursor is moved forwards by itself (a commit is the only durable point), and
every file rewrite is tmp-file, skip-to-0 commit, rename -- in that order.
A cut then replays at worst already-accounted readings (duplicates at the
backend); it can never lose or hide an unsent one. The reverse order (file
first, cursor after) leaves a rewritten shorter file under a stale cursor,
hiding live readings: device/tests/test_storage_faults.py cuts every durable
point of every operation below and checks exactly this.

Line counting: counting non-empty lines on flash costs a full scan (~190 kB
at the 4320-line bound). NVSStorage does that scan ONCE, at boot, and then
keeps the physical line count and the skip cursor in RAM, maintained on
every change; count_lines() is O(1) from then on (it is called on every
enqueue and every reply).

Flash-wear accounting, stated rather than guessed:

- The root filesystem on this board (MicroPython v1.29.0, ESP32_GENERIC) is
  littlefs2: vfs.mount() prints [(<VfsLfs2>, '/')] and statvfs reports a
  4096-byte block over 512 blocks. littlefs2 is copy-on-write, power-fail
  safe and wear-levelled by design, and its rename is atomic -- which is
  what the rewrite ordering above relies on.
- Per sampled reading: one file append of ~45 bytes plus one NVS entry
  (32 bytes, one set_i32 + commit). ESP-IDF's NVS appends entries to a flash
  page and only erases a 4 kB page when it fills (~126 entries): at 10 s
  cadence that is ~23 erases/day spread over the 6 pages of the stock 24 kB
  MicroPython "nvs" partition, so each page wears out after ~12 years at the
  datasheet's 100k-cycle figure. NVS is power-fail safe and wear-levelled
  (documented ESP-IDF behaviour; ESP-IDF v5.5.2 on this build).
- Settling a sent batch does NOT rewrite the file: it advances "skip", one
  NVS entry like above. The file tail is rewritten (temp file + rename) only
  to compact when skipped lines pass half the file and 512 lines, or to drop
  the oldest at the outbox bound. Worst case ~4320 lines ≈ 190 kB ≈ 47 blocks
  per compaction, once every ~6 hours of outage at most. In the steady
  connected state the outbox drains fully and a drain truncates the file, so
  the only routine flash traffic is the small appends plus the NVS entries
  per reading above.
"""

import os

import esp32

_COMPACT_AFTER = 512  # compact when this many lines are skipped (and past half)


class NVSStorage:
    def __init__(self, path="outbox.txt", namespace="fieldlink", blob_limit=4096):
        self.path = path
        self._tmp = path + ".tmp"
        self._nvs = esp32.NVS(namespace)
        self._blob_limit = blob_limit
        # The one whole-file scan of a boot: physical lines on flash, and the
        # settled cursor from NVS. Both live in RAM from here on.
        self._phys = self._scan_lines()
        self._skip_n = self.get_i("skip", 0) or 0
        if self._skip_n > self._phys:
            # Cannot happen through the operations below; a stale cursor over
            # a shorter file would hide live readings, so fall back to
            # showing everything (already-accounted lines become duplicates,
            # never losses).
            self._skip_n = 0

    # -- small ints -------------------------------------------------------------

    def get_i(self, key, default=None):
        try:
            return self._nvs.get_i32(key)
        except OSError:
            return default

    def set_i(self, key, value):
        self._nvs.set_i32(key, value)
        self._nvs.commit()

    # -- short JSON strings (acks, handled) ---------------------------------------

    def get_s(self, key):
        buf = bytearray(self._blob_limit)
        try:
            n = self._nvs.get_blob(key, buf)
        except OSError:
            return None
        return bytes(buf[:n]).decode()

    def set_s(self, key, text):
        raw = text.encode()
        if len(raw) > self._blob_limit:
            raise ValueError(f"setting {key!r} is {len(raw)} bytes, over the {self._blob_limit} limit")
        self._nvs.set_blob(key, raw)
        self._nvs.commit()

    # -- the outbox file ------------------------------------------------------------

    def _scan_lines(self):
        n = 0
        try:
            with open(self.path) as f:
                for line in f:
                    if line.strip():
                        n += 1
        except OSError:
            pass  # no outbox file yet
        return n

    def count_lines(self):
        """Pending (not yet accounted for) lines. O(1): the counts are kept
        in RAM, computed once at boot and maintained on every change."""
        return self._phys - self._skip_n

    def iter_lines(self):
        skip = self._skip_n
        try:
            with open(self.path) as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    if skip > 0:
                        skip -= 1
                        continue
                    yield line
        except OSError:
            return

    def append_line(self, line):
        with open(self.path, "a") as f:
            f.write(line + "\n")
        # close() flushes through the vfs layer. There is no fsync API on
        # MicroPython; littlefs/FAT dirty data survives only after close, so
        # the short open/write/close cycle here is the durability unit.
        self._phys += 1

    def drop_first(self, n):
        """The backend has accounted for the oldest n readings (or the bound
        evicted them): move the cursor; compact only when the dead head is
        large. A full drain truncates the file instead of rewriting it. Every
        order here follows the power-cut rule in the module docstring."""
        if n <= 0:
            return
        new_skip = self._skip_n + n
        if new_skip >= self._phys:
            self._rewrite(())  # drain: truncate, not rewrite
            self._phys = 0
            self._skip_n = 0
            return
        if new_skip >= _COMPACT_AFTER and new_skip * 2 >= self._phys:
            self._rewrite(self._iter_after(new_skip))
            self._phys -= new_skip
            self._skip_n = 0
            return
        # A plain cursor move: the only durable point is this commit, and a
        # cut there leaves the cursor unmoved -- accounted readings replay as
        # duplicates, nothing is hidden.
        self._set_skip(new_skip)
        self._skip_n = new_skip

    def prepend_lines(self, lines):
        """Revive dead-lettered readings back to the head (their seqs are the
        smallest outstanding, so head is where they belong)."""
        kept = list(self.iter_lines())
        all_lines = list(lines) + kept
        self._rewrite(all_lines)
        self._phys = len(all_lines)
        self._skip_n = 0

    # -- internals ------------------------------------------------------------------

    def _set_skip(self, value):
        self.set_i("skip", value)

    def _iter_after(self, skip):
        try:
            with open(self.path) as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    if skip > 0:
                        skip -= 1
                        continue
                    yield line
        except OSError:
            return

    def _rewrite(self, lines):
        """tmp file, skip-to-0 commit, rename: the only crash-safe order.

        While the cursor is 0 the old file is still in place, so a cut there
        over-counts (already-accounted lines replay as duplicates). A cut at
        the rename leaves either the old file whole or the new file complete
        under a zeroed cursor. The reverse order -- rewrite first, cursor
        after -- hides live lines behind a stale cursor.
        """
        with open(self._tmp, "w") as f:
            for line in lines:
                f.write(line + "\n")
        self._set_skip(0)
        os.rename(self._tmp, self.path)
