"""Parsing of VASP OUTCAR / OSZICAR files for parameter benchmarking.

What this tool compares is *convergence vs cost*, so it pulls out:

  * the final total energy ``energy(sigma->0)`` (the convergence target);
  * the peak force on any ion in the last ionic step (an optional accuracy check);
  * per-electronic-step wall times from ``LOOP:`` lines (the cost metric);
  * the parallel layout from the header line, which gives the cores a run used
    for its electronic steps per core-hour (see :func:`parse_outcar_header`).

OSZICAR's final ``E0=`` is used as a fallback energy if the OUTCAR one is absent.
"""

from __future__ import annotations

import math
import re
from pathlib import Path

# "  energy  without entropy=     -23.456  energy(sigma->0) =     -23.460"
_SIGMA0_RE = re.compile(r"energy\(sigma->0\)\s*=\s*(-?\d+\.?\d*(?:[eE][+-]?\d+)?)")

# "      LOOP:  cpu time     10.7003: real time     10.7910"  (not "LOOP+:")
_LOOP_RE = re.compile(
    r"^\s*LOOP:\s+cpu time\s+([\d.]+)\s*:\s*real time\s+([\d.]+)", re.MULTILINE
)

# OSZICAR step line: "   1 F= -.234E+02 E0= -.234E+02 d E =..."
_E0_RE = re.compile(r"E0=\s*(-?\.?\d+\.?\d*(?:[eE][+-]?\d+)?)")

# VASP 6: "running    8 mpi-ranks, with    4 threads/rank, on    1 nodes".
# A VASP 6 build without OpenMP leaves out the threads part:
#         "running    8 mpi-ranks, on    1 nodes".
_HEADER_V6_RE = re.compile(
    r"running\s+(\d+)\s+mpi-ranks,(?:\s+with\s+(\d+)\s+threads/rank,)?\s+on\s+(\d+)\s+nodes"
)

# VASP 5 (5.4.4): "running on  120 total cores". Despite the wording, the number
# is the count of MPI ranks: a 10-rank x 12-CPU job prints "running on 10 total
# cores". VASP 5 reports neither the threads per rank nor the node count.
_HEADER_V5_RE = re.compile(r"running on\s+(\d+)\s+total cores")

# The header line sits in the first few lines of the OUTCAR, and OUTCARs can be
# hundreds of MB, so only the start of the file is read for it.
_HEAD_BYTES = 256_000


def parse_outcar_header(path: str | Path) -> tuple[int, int | None, int | None] | None:
    """Return ``(ntasks, cpus_per_task, nodes)`` from the OUTCAR header.

    ``ntasks`` is the number of MPI ranks VASP ran with. ``cpus_per_task`` (the
    OpenMP threads per rank) and ``nodes`` are None when the OUTCAR does not
    report them: VASP 5 reports neither, and a VASP 6 build without OpenMP
    leaves out the threads. The caller fills in a missing ``cpus_per_task``
    from the job's submit script.

    Returns ``None`` if the header line is absent (e.g. a truncated/empty file).
    """
    with open(path, "rb") as fh:
        text = fh.read(_HEAD_BYTES).decode(errors="replace")
    match = _HEADER_V6_RE.search(text)
    if match:
        ntasks, threads, nodes = match.groups()
        return int(ntasks), int(threads) if threads else None, int(nodes)
    match = _HEADER_V5_RE.search(text)
    if match:
        return int(match.group(1)), None, None
    return None


def final_energy(path: str | Path) -> float | None:
    """Return the last ``energy(sigma->0)`` from an OUTCAR, or None."""
    text = Path(path).read_text(errors="replace")
    matches = _SIGMA0_RE.findall(text)
    return float(matches[-1]) if matches else None


def parse_loop_times(path: str | Path) -> list[float]:
    """Return the per-electronic-step ``real time`` values (seconds)."""
    text = Path(path).read_text(errors="replace")
    return [float(m.group(2)) for m in _LOOP_RE.finditer(text)]


def max_force(path: str | Path) -> float | None:
    """Return the largest force magnitude (eV/A) in the last TOTAL-FORCE block.

    Each block lists, per ion, ``x y z fx fy fz``; the per-ion force magnitude is
    ``sqrt(fx^2+fy^2+fz^2)`` and this returns the maximum over ions. Returns None
    if no force block is present.
    """
    text = Path(path).read_text(errors="replace")
    starts = [m.end() for m in re.finditer(r"TOTAL-FORCE", text)]
    if not starts:
        return None

    block = text[starts[-1]:]
    lines = block.splitlines()
    # Skip the "-----" separator that follows the TOTAL-FORCE header.
    forces: list[float] = []
    started = False
    for line in lines:
        if set(line.strip()) <= {"-"} and line.strip():
            if started:
                break  # closing separator
            started = True
            continue
        if not started:
            continue
        parts = line.split()
        if len(parts) != 6:
            break
        try:
            fx, fy, fz = (float(parts[3]), float(parts[4]), float(parts[5]))
        except ValueError:
            break
        forces.append(math.sqrt(fx * fx + fy * fy + fz * fz))
    return max(forces) if forces else None


def oszicar_final_e0(path: str | Path) -> float | None:
    """Return the last ``E0=`` value from an OSZICAR, or None."""
    p = Path(path)
    if not p.is_file():
        return None
    matches = _E0_RE.findall(p.read_text(errors="replace"))
    return float(matches[-1]) if matches else None


# VASP writes this timing footer only when it terminates normally, so its
# presence at the end of the OUTCAR is the "completed successfully" signal
# (an energy alone is not enough - it appears after the first SCF loop, long
# before a job finishes).
_COMPLETED_MARKER = "General timing and accounting informations"

# Error signatures VASP prints into the OUTCAR / stdout when it aborts.
_VASP_ERROR_SIGNATURES = (
    "VERY BAD NEWS",
    "I REFUSE TO CONTINUE",
    "ZBRENT: fatal",
    "Error EDDDAV",
    "EDWAV: internal error",
    "LAPACK: Routine ZPOTRF failed",
    "forrtl: severe",
)

# How much of the end of the file to inspect: the footer / abort messages sit
# at the end, and OUTCARs can be hundreds of MB.
_TAIL_BYTES = 200_000


def _tail(path: str | Path) -> str | None:
    """The last ``_TAIL_BYTES`` of a file as text, or None if it is missing."""
    p = Path(path)
    if not p.is_file():
        return None
    with open(p, "rb") as fh:
        fh.seek(max(0, p.stat().st_size - _TAIL_BYTES))
        return fh.read().decode(errors="replace")


def run_completed(path: str | Path) -> bool:
    """Whether the OUTCAR ends with VASP's normal-termination timing footer."""
    tail = _tail(path)
    return tail is not None and _COMPLETED_MARKER in tail


def error_signature(path: str | Path) -> str | None:
    """A VASP abort message found near the end of the OUTCAR, or None."""
    tail = _tail(path)
    if tail is None:
        return None
    for sig in _VASP_ERROR_SIGNATURES:
        if sig in tail:
            return sig
    return None
