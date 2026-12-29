"""Sparse text cookies avoid rereading the prefix on successive range reads."""
from bisect import bisect_right
from collections import OrderedDict
from pathlib import Path
import threading

from file_read_signature import signature, stat_signature


_cache = OrderedDict()
_lock = threading.Lock()
_BLOCK_CHARS = 16 * 1024
_MAX_FILES = 128


def _select_block(stream, block, number, start, end, width, selected, *, count_to_eof):
    """Count complete short lines together. Only materialize requested chunks."""
    # TextIOWrapper normalizes CR, LF and CRLF, but U+2028 etc. are data.
    lines = block.split('\n')
    tail = lines.pop()
    if max(map(len, lines), default=0) <= width:
        if number < end and number + len(lines) >= start:
            selected.extend(line + '\n' for line in lines[max(0, start - number - 1):end - number])
        number += len(lines)
    else:
        for line in lines:
            count = max(1, (len(line) + width - 1) // width)
            if number < end and number + count >= start:
                for i in range(max(0, start - number - 1), min(count, end - number)):
                    selected.append(line[i * width:(i + 1) * width] + '\n')
            number += count

    # Finish a partial physical line before taking a new text cookie. Even a
    # single multi-MiB line needs at most one pending virtual line plus a block.
    while tail and (count_to_eof or number < end):
        suffix = stream.readline(_BLOCK_CHARS)
        tail += suffix
        complete = not suffix or suffix.endswith('\n')
        if suffix.endswith('\n'):
            tail = tail[:-1]
        # Keep the last chunk pending until its newline/EOF is known.
        count = (len(tail) - 1) // width + int(complete)
        if number < end and number + count >= start:
            for i in range(max(0, start - number - 1), min(count, end - number)):
                chunk = tail[i * width:(i + 1) * width]
                selected.append(chunk + '\n' if suffix or i + 1 < count else chunk)
        number += count
        if complete:
            break
        tail = tail[count * width:]
    return number


def read_range(path: Path, start: int, end: int, *, width: int = 1000):
    with path.open('r', encoding='utf-8', errors='replace') as stream:
        return read_open_range(stream, signature(stream), path, start, end, width=width)


def read_open_range(stream, stamp, path: Path, start: int, end: int, *, width: int):
    """Use the same source and pre-read signature as the header check."""
    key = (str(path), width)
    selected = []
    with _lock:
        cached = _cache.get(key) if stamp is not None else None
        if cached and cached[0] == stamp:
            _cache.move_to_end(key)
        else:
            cached = None
    if cached:
        _stamp, total, checkpoints = cached
        pos = bisect_right(checkpoints, (start, float('inf'))) - 1
        first, cookie = checkpoints[max(0, pos)]
        stream.seek(cookie)
        number = first - 1
    else:
        total = None
        checkpoints = [(1, 0)]
        number = 0
    while not cached or number < min(end, total):
        # A short warm range near a checkpoint needs only a small prefix.
        size = 1024 if cached and end - number <= 128 else _BLOCK_CHARS
        block = stream.read(size)
        if not block:
            break
        number = _select_block(stream, block, number, start, end, width, selected,
                               count_to_eof=not cached)
        if not cached and len(block) == _BLOCK_CHARS:
            checkpoints.append((number + 1, stream.tell()))
    if total is None:
        total = number
    final = signature(stream)
    same_source = (stamp is not None and stamp == final
                   and stat_signature(path.stat()) == stamp[:5])
    if not cached and same_source:
        with _lock:
            _cache[key] = (stamp, total, checkpoints)
            _cache.move_to_end(key)
            while len(_cache) > _MAX_FILES:
                _cache.popitem(last=False)
    return total, selected, same_source
