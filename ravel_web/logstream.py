"""Follow a job's log as server-sent events (``GET /api/jobs/<id>/log``).

The stream reads the log file in chunks from a byte offset and never loads
the whole file (see #18). Each ``log`` event's ``id`` is the byte offset just
after its text, so a browser that reconnects (EventSource does by itself,
sending ``Last-Event-ID``) carries on exactly where it stopped.

Events:
- ``skipped`` ``{"bytes": n}``: a new stream started at the log's last 64 KiB
  and left out the first n bytes;
- ``log`` ``{"text": ...}``: new output, whole lines while the job runs
  (a carriage return counts as a line end, for progress bars);
- ``end`` ``{"status": ..., "explain": {...}}``: the job has finished and
  all its output has been sent. The page should close the stream then.

While nothing new arrives, a comment line goes out every HEARTBEAT_SECONDS,
so proxies and browsers don't give up on a quiet job. A stream closes itself
after STREAM_SECONDS and the browser reconnects, so long jobs don't each hold
one of the server's threads forever.
"""
import json
import os
import time
from typing import Callable, Dict, Iterator, Optional, Tuple

from ravel import explain, store

HEARTBEAT_SECONDS = 15.0
POLL_SECONDS = 0.25
STREAM_SECONDS = 300.0
CHUNK_BYTES = 64 * 1024
RECONNECT_MILLISECONDS = 2000
STILL_GOING = ("queued", "blocked", "running")


def log_size(job_id: str) -> int:
    try:
        return os.path.getsize(store.job_log_path(job_id))
    except OSError:
        return 0


def is_finished(job: Optional[Dict]) -> bool:
    return job is None or job["status"] not in STILL_GOING


def parse_offset(value: Optional[str]) -> Optional[int]:
    """A resume offset from ``Last-Event-ID`` or ``?from=``; None if absent or not a number."""
    if value is None or not str(value).strip().isdigit():
        return None
    return int(str(value).strip())


def start_offset(job_id: str, resume: Optional[int]) -> Tuple[int, int]:
    """Where to start reading, and how many bytes a new stream skips.

    Resuming starts at ``resume`` (clamped to the file). A new stream starts
    at the beginning of the first whole line in the log's last
    store.OUTPUT_TAIL_BYTES, like the output kept in the database.
    """
    size = log_size(job_id)
    if resume is not None:
        return min(resume, size), 0
    if size <= store.OUTPUT_TAIL_BYTES:
        return 0, 0
    offset = size - store.OUTPUT_TAIL_BYTES
    with open(store.job_log_path(job_id), "rb") as f:
        f.seek(offset)
        head = f.read(CHUNK_BYTES)
    newline = head.find(b"\n")
    if 0 <= newline < len(head) - 1:
        offset += newline + 1
    return offset, offset


def read_new(job_id: str, offset: int, whole_lines: bool) -> Tuple[str, int]:
    """Up to CHUNK_BYTES of output after ``offset``, and the offset after it.

    With ``whole_lines``, stops after the last line end, so a line still being
    written (and a multi-byte character split by the read) waits for the next
    read. A line longer than a whole chunk is sent anyway.
    """
    try:
        with open(store.job_log_path(job_id), "rb") as f:
            f.seek(offset)
            data = f.read(CHUNK_BYTES)
    except OSError:
        return "", offset
    full = len(data) == CHUNK_BYTES
    if full and data.endswith(b"\r"):
        data = data[:-1]  # its \n may be next: keep the pair together
    if whole_lines and data:
        end = max(data.rfind(b"\n"), data.rfind(b"\r"))
        if end >= 0:
            data = data[: end + 1]
        elif not full:
            return "", offset
    return store.decode_output(data), offset + len(data)


def events(
    job_id: str,
    offset: int,
    skipped: int = 0,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> Iterator[str]:
    yield f"retry: {RECONNECT_MILLISECONDS}\n\n"
    if skipped:
        yield _event("skipped", {"bytes": skipped})
    opened = last_sent = clock()
    while True:
        # Check the status before reading: once a job is finished its log is
        # complete, so this read gets everything.
        job = store.get_job(job_id)
        finished = is_finished(job)
        while True:
            text, offset = read_new(job_id, offset, whole_lines=not finished)
            if not text:
                break
            yield _event("log", {"text": text}, event_id=offset)
            last_sent = clock()
        if finished:
            yield _event(
                "end",
                {"status": job["status"] if job else "cleared", "explain": explain.explain(job) if job else None},
                event_id=offset,
            )
            return
        if clock() - opened >= STREAM_SECONDS:
            return  # the browser reconnects from the last id
        if clock() - last_sent >= HEARTBEAT_SECONDS:
            yield ": still here\n\n"
            last_sent = clock()
        sleep(POLL_SECONDS)


def _event(name: str, data: Dict, event_id: Optional[int] = None) -> str:
    lines = [f"event: {name}"]
    if event_id is not None:
        lines.append(f"id: {event_id}")
    lines.append(f"data: {json.dumps(data)}")
    return "\n".join(lines) + "\n\n"
