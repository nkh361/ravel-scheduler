from typing import List, Optional, Set

import os
import shutil
import subprocess

from rich.console import Console

console = Console()

DEFAULT_GPU_MAX_UTIL = 20.0
DEFAULT_GPU_MAX_MEMORY = 20.0
NVIDIA_SMI_TIMEOUT = 10

_warned: Set[str] = set()


def _warn_once(message: str) -> None:
    """Print a warning once per process (the daemon calls get_free_gpus every poll)."""
    if message in _warned:
        return
    _warned.add(message)
    console.print(f"[yellow]{message}[/]")


def _env_percent(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = float(raw)
    except ValueError:
        _warn_once(f"Ignoring invalid {name}={raw!r}; using {default:g}")
        return default
    if not 0 <= value <= 100:
        _warn_once(f"Ignoring out-of-range {name}={raw!r} (expected 0-100); using {default:g}")
        return default
    return value


def _parse_number(field: str) -> Optional[float]:
    """Parse an nvidia-smi field; returns None for values like '[N/A]'."""
    try:
        return float(field.strip())
    except ValueError:
        return None


def _mock_gpus(requested: int, reserved: Set[int]) -> List[int]:
    free: List[int] = []
    candidate = 0
    while len(free) < requested:
        if candidate not in reserved:
            free.append(candidate)
        candidate += 1
    return free


def _is_gpu_free(
    util: Optional[float],
    mem_used: Optional[float],
    mem_total: Optional[float],
    max_util: float,
    max_memory: float,
) -> bool:
    mem_pct = None
    if mem_used is not None and mem_total:
        mem_pct = 100.0 * mem_used / mem_total

    if util is None and mem_pct is None:
        # Nothing we can verify: don't hand it out.
        return False
    if util is not None and util >= max_util:
        return False
    if mem_pct is not None and mem_pct >= max_memory:
        return False
    return True


def get_free_gpus(requested: int = 1, reserved: Optional[Set[int]] = None) -> List[int]:
    """Return ``requested`` free GPU indices, or [] if that many aren't available.

    A GPU is free when it isn't in ``reserved`` (held by a running ravel job),
    its utilization is below RAVEL_GPU_MAX_UTIL percent (default 20) and its
    memory use is below RAVEL_GPU_MAX_MEMORY percent of total (default 20).

    With RAVEL_NO_GPU=1, or when nvidia-smi isn't installed, mock indices are
    returned so ravel works on CPU-only machines. If nvidia-smi is installed
    but fails, nothing is returned: GPUs that can't be checked aren't handed out.
    """
    reserved = reserved or set()
    if requested <= 0:
        return []

    if os.getenv("RAVEL_NO_GPU") == "1":
        return _mock_gpus(requested, reserved)

    if not shutil.which("nvidia-smi"):
        _warn_once(
            "nvidia-smi not found: treating this as a CPU-only machine and "
            "scheduling with mock GPU indices (set RAVEL_NO_GPU=1 to silence this)"
        )
        return _mock_gpus(requested, reserved)

    max_util = _env_percent("RAVEL_GPU_MAX_UTIL", DEFAULT_GPU_MAX_UTIL)
    max_memory = _env_percent("RAVEL_GPU_MAX_MEMORY", DEFAULT_GPU_MAX_MEMORY)

    try:
        output = subprocess.check_output(
            [
                "nvidia-smi",
                "--query-gpu=index,utilization.gpu,memory.used,memory.total",
                "--format=csv,noheader,nounits",
            ],
            stderr=subprocess.DEVNULL,
            timeout=NVIDIA_SMI_TIMEOUT,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        _warn_once(f"nvidia-smi failed ({exc}); not scheduling GPU jobs until it works")
        return []

    free: List[int] = []
    for line in output.decode().splitlines():
        if not line.strip():
            continue
        fields = line.split(",")
        if len(fields) != 4:
            _warn_once(f"Unexpected nvidia-smi output line: {line.strip()!r}")
            continue
        try:
            idx = int(fields[0].strip())
        except ValueError:
            _warn_once(f"Unexpected nvidia-smi output line: {line.strip()!r}")
            continue
        if idx in reserved:
            continue
        util, mem_used, mem_total = (_parse_number(f) for f in fields[1:])
        if _is_gpu_free(util, mem_used, mem_total, max_util, max_memory):
            free.append(idx)
            if len(free) == requested:
                return free

    return []
