#!/usr/bin/env python3
"""
decode_scope.py - analyse the Hitag2 self-scope dump (emuscope.txt).

The FAP writes /ext/apps_data/hitag/emuscope.txt: the realized per-cell timing (us)
of our LAST emulate reply, captured in the carrier-in ISR. This tool reconstructs the
Manchester waveform from those durations so we can SEE the preamble/data0 boundary that
causes the framing shift the reader observes ((real >> 1) | 0x80000000).

It is deliberately self-calibrating: it finds the base half-bit unit from the data
(no hard-coded timing), expresses each cell as a multiple of that unit, then walks the
HIGH/LOW levels to recover the Manchester bitstream. Compare the decoded data bits to
the page we emulated (e.g. UID page0 = 12 34 56 78) and to what the reader reported.

It also prints a TIMING-QUALITY report: how far each emitted cell lands from the ideal
multiple of the half-bit unit. That jitter is what a strict reader rejects, so the
report is a direct, off-device readout of how clean the reply is — the cells flagged
"off" are where to look when a reader stops accepting the emulation.

Usage:
    python3 decode_scope.py emuscope.txt            # full analysis + timing report
    python3 decode_scope.py emuscope.txt --expect 12345678
    python3 decode_scope.py --selftest              # verify the decoder on synthetic data
"""
import sys
import re
from collections import Counter

# A cell this far (fraction of a half-bit unit) from the nearest ideal multiple is
# flagged as marginal in the timing report. ~20% of a 128us half-bit is ~26us.
JITTER_WARN = 0.20


def load_cells(path):
    """Read the whitespace-separated us durations from an emuscope.txt dump."""
    txt = open(path).read()
    # keep only the numbers after the header (the last non-empty line of numbers)
    nums = [int(x) for x in re.findall(r"\d+", txt.split("\n\n", 1)[-1])]
    return nums


def base_unit(cells):
    """Estimate the half-bit unit from the data.

    Cells are small integer multiples (1x, 2x, rarely 3x) of one half-bit, plus a tiny
    trailing reset cell. The unit is the LARGEST duration such that most cells land on an
    integer multiple of it: largest-first rules out picking the reset tail (too small, so
    a real cell is a non-integer ~8x of it) or 2x the true unit (then a 1x cell is 0.5x,
    not integer). Robust to a few us of capture jitter via a 25% tolerance.
    """
    if not cells:
        return 0
    body = [c for c in cells if c > 0]
    if not body:
        return 0
    # candidate units: distinct durations snapped to the 8us carrier grid, largest first
    cands = sorted({max(8, round(c / 8) * 8) for c in body}, reverse=True)
    for u in cands:
        covered = 0
        for c in body:
            k = round(c / u)
            if k >= 1 and abs(c - k * u) <= 0.25 * u:
                covered += 1
        if covered >= 0.8 * len(body):
            # recenter on the actual 1x cluster so the unit is unbiased (the grid above is
            # largest-valid, which can sit a little high under jitter and skew the report)
            ones = [c for c in body if abs(c - u) <= 0.3 * u]
            return round(sum(ones) / len(ones)) if ones else u
    return min(body)


def quantize(cells, unit):
    """Express each cell as a rounded multiple of the half-bit unit."""
    return [round(c / unit) if unit else 0 for c in cells]


def timing_report(cells, unit):
    """Per-cell deviation from the ideal multiple of the half-bit unit.

    Returns (rows, worst_pct, marginal_count) where rows is a list of
    (index, us, k, err_us, err_pct) for every signal cell (the trailing reset cell is
    skipped). err_pct is |deviation| as a fraction of one half-bit unit.
    """
    if not unit:
        return [], 0.0, 0
    reset_thresh = max(cells) * 0.1
    rows = []
    worst = 0.0
    marginal = 0
    for i, c in enumerate(cells):
        if c <= reset_thresh:  # trailing reset / tiny tail cell, not a data cell
            continue
        k = max(1, round(c / unit))
        ideal = k * unit
        err = c - ideal
        pct = abs(err) / unit
        worst = max(worst, pct)
        if pct >= JITTER_WARN:
            marginal += 1
        rows.append((i, c, k, err, pct))
    return rows, worst, marginal


def manchester_decode(levels):
    """
    Given a list of (level, half_units) segments, decode Manchester bits.
    Hitag2 tag side (PM3 hitag_send_frame): bit 1 = HIGH-LOW, bit 0 = LOW-HIGH,
    one bit = 2 half-units. A merged 3-half segment marks a value change boundary.
    Returns the recovered bit string (best-effort) for inspection.
    """
    # flatten to a half-unit level sequence, then read pairs
    seq = []
    for lvl, n in levels:
        seq.extend([lvl] * max(1, n))
    bits = []
    i = 0
    while i + 1 < len(seq):
        a, b = seq[i], seq[i + 1]
        if a and not b:
            bits.append("1")  # HIGH-LOW
        elif (not a) and b:
            bits.append("0")  # LOW-HIGH
        else:
            bits.append("?")  # no mid transition in this window
        i += 2
    return "".join(bits)


def decode_cells(cells, unit, start_high):
    """Quantize + Manchester-decode a cell list for one assumed starting level."""
    q = quantize(cells, unit)
    levels = []
    lvl = start_high
    for n in q:
        levels.append((lvl, n))
        lvl = not lvl
    return manchester_decode(levels)


def synth_cells(value32, preamble=5, unit=128, jitter=0, seed=0):
    """Build a scope-style cell list for a known reply: `preamble` one-bits then the
    32 bits of value32, Manchester-coded (1=HIGH-LOW, 0=LOW-HIGH), as merged level-run
    durations in us. `jitter` adds +/- up to that many us per cell (deterministic)."""
    import random

    rng = random.Random(seed)
    halves = []
    for _ in range(preamble):
        halves += [1, 0]  # preamble one-bits
    for b in (int(x) for x in format(value32, "032b")):
        halves += [1, 0] if b else [0, 1]
    # merge consecutive equal half-levels into runs (what the carrier-in ISR captures)
    runs = []
    for lvl in halves:
        if runs and runs[-1][0] == lvl:
            runs[-1][1] += 1
        else:
            runs.append([lvl, 1])
    cells = []
    for _, n in runs:
        d = n * unit + (rng.randint(-jitter, jitter) if jitter else 0)
        cells.append(d)
    cells.append(max(1, unit // 8))  # trailing reset tail cell, like the real dump
    return cells


def decode_known(cells, unit, preamble=5):
    """Recover the 32 data bits assuming a KNOWN preamble length (the common bench case,
    where the emulated value is known). Picks the starting level whose first `preamble`
    decoded bits are all ones, then returns the next 32 bits as an int, or None if the
    stream is too short or a transition was dropped. Unlike the greedy preamble heuristic
    in main(), this does not miscount when the data itself starts with one-bits."""
    for start_high in (True, False):
        bits = decode_cells(cells, unit, start_high)
        if len(bits) < preamble + 32:
            continue
        if bits[:preamble] != "1" * preamble:
            continue
        data = bits[preamble:preamble + 32]
        if "?" in data:
            continue
        return int(data, 2)
    return None


def selftest():
    """Round-trip the decoder on synthetic replies (clean and jittered). Splits at the
    known preamble length, so it exercises base_unit/quantize/manchester_decode without
    depending on the ambiguous greedy preamble split (which can't tell a preamble one
    from a leading data one — an inherent Manchester-without-SOF limit, see main())."""
    ok = True
    for val in (0x12345678, 0xAA55AA55, 0xFFFFFFFF, 0x00000001, 0x80000000):
        for jitter in (0, 10, 24):
            cells = synth_cells(val, preamble=5, unit=128, jitter=jitter, seed=val)
            unit = base_unit(cells)
            got = decode_known(cells, unit, preamble=5)
            status = "ok" if got == val else "FAIL"
            if got != val:
                ok = False
            print(f"  val={val:08X} jitter=+/-{jitter:2d}us  unit={unit}  "
                  f"decoded={got if got is None else format(got, '08X')}  [{status}]")
    print("\nselftest:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


def main():
    if "--selftest" in sys.argv:
        sys.exit(selftest())
    if len(sys.argv) < 2:
        print(__doc__)
        return
    path = sys.argv[1]
    expect = None
    if "--expect" in sys.argv:
        expect = sys.argv[sys.argv.index("--expect") + 1].upper()

    cells = load_cells(path)
    if not cells:
        print("no cells found in", path)
        return
    unit = base_unit(cells)
    q = quantize(cells, unit)

    print(f"cells: {len(cells)}   half-bit unit ~= {unit} us "
          f"(~{unit/8:.0f} carrier periods @8us)")
    print("\nraw us   :", " ".join(str(c) for c in cells))
    print("halfunits:", " ".join(str(x) for x in q))

    # Timing-quality report: how far each cell lands from an exact half-bit multiple.
    rows, worst, marginal = timing_report(cells, unit)
    print("\n-- timing quality (deviation from the ideal half-bit grid) --")
    if rows:
        mean_pct = sum(r[4] for r in rows) / len(rows)
        print(f"  cells: {len(rows)}   mean |err|: {mean_pct*100:.0f}%   "
              f"worst: {worst*100:.0f}%   marginal (>={int(JITTER_WARN*100)}%): {marginal}")
        if marginal:
            print(f"  marginal cells (idx: us ~ k*{unit} = ideal, err):")
            for i, c, k, err, pct in rows:
                if pct >= JITTER_WARN:
                    print(f"    [{i:3d}] {c:4d}us ~ {k}x = {k*unit:4d}  "
                          f"err {err:+4d}us ({pct*100:.0f}%)")
        else:
            print("  all cells within tolerance of the half-bit grid (clean reply).")

    # The capture alternates HIGH/LOW segments. We don't know the starting level for
    # certain, so try both and show the decode; the preamble (5 ones) should appear as
    # a run of '1's, and the first '0' (or the merged 3-unit cell) marks data start.
    for start_high in (True, False):
        bits = decode_cells(cells, unit, start_high)
        print(f"\n[assume first segment {'HIGH' if start_high else 'LOW'}]")
        print("  bits:", bits)
        # locate the preamble run of 1s and split off the data
        m = re.match(r"(1+)(.*)", bits)
        if m:
            pre, data = m.group(1), m.group(2)
            print(f"  preamble 1s: {len(pre)}   data bits: {data[:40]}")
            if "?" in data[:32]:
                print(f"  (note: {data[:32].count('?')} undecoded '?' in data[0:32] "
                      "-> a dropped/merged transition; see the timing report above)")
            hexbits = data.replace("?", "0")[:32]
            if len(hexbits) >= 8:
                val = int(hexbits.ljust(32, "0"), 2)
                print(f"  data[0:32] = {val:08X}")
                if expect:
                    exp = int(expect, 16)
                    print(f"  expected   = {exp:08X}   "
                          f"shifted(>>1|0x80000000) = {(exp >> 1) | 0x80000000:08X}")

    if expect:
        # Known-preamble decode: unambiguous even when the data starts with one-bits
        # (the greedy split above would fold a leading data '1' into the preamble).
        exp = int(expect, 16)
        got = decode_known(cells, unit, preamble=5)
        if got is None:
            print("\n[known preamble=5] could not recover 32 clean data bits "
                  "(dropped transition or wrong preamble length -- see timing report).")
        else:
            verdict = "MATCH" if got == exp else \
                      "shifted" if got == ((exp >> 1) | 0x80000000) else "MISMATCH"
            print(f"\n[known preamble=5] data[0:32] = {got:08X}   "
                  f"expected {exp:08X}  -> {verdict}")

    print("\nNote: compare 'data[0:32]' to the emulated page and to what the reader read.")
    print("A clean fix = data[0:32] equals the real page with preamble exactly 5,")
    print("and the timing report shows no marginal cells.")


if __name__ == "__main__":
    main()
