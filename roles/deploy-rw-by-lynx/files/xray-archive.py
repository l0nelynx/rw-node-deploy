"""Move completed s6 log blocks into a bounded, verified gzip history."""

import fcntl
import gzip
import hashlib
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import zlib


BLOCK = re.compile(r"@[0-9a-f]{24}\.[su]")
CHUNK = 1024 * 1024


def digest(stream):
    checksum = hashlib.sha256()
    for data in iter(lambda: stream.read(CHUNK), b""):
        checksum.update(data)
    return checksum.digest()


def archive_block(source, destination, temporary, level, budget, directory_fd):
    target = destination / (source.name + ".gz")
    with os.fdopen(os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as src:
        identity = os.fstat(src.fileno())
        if not stat.S_ISREG(identity.st_mode):
            raise ValueError(f"Expected a regular log block: {source}")
        compressed = src.read(2) == b"\x1f\x8b"
        src.seek(0)
        if compressed:
            with gzip.GzipFile(fileobj=src) as decoded:
                expected = digest(decoded)
        else:
            expected = digest(src)

        # A previous invocation may have published the archive before stopping.
        if target.is_symlink() or (target.exists() and not target.is_file()):
            raise ValueError(f"Invalid archive destination: {target}")
        existing = target.exists()
        if not existing:
            src.seek(0)
            with temporary.open("xb") as out:
                if compressed:  # Older installations may already have gzip .s files.
                    shutil.copyfileobj(src, out, CHUNK)
                else:
                    with gzip.GzipFile(filename="", mode="wb", fileobj=out, compresslevel=level, mtime=0) as writer:
                        shutil.copyfileobj(src, writer, CHUNK)
                out.flush()
                os.fsync(out.fileno())
        candidate = target if existing else temporary
        if candidate.stat().st_size > budget:
            raise ValueError(f"One gzip archive exceeds the entire history budget: {source.name}")
        with gzip.open(candidate, "rb") as check:
            if digest(check) != expected:
                raise ValueError(f"Archive differs from source: {source.name}")
        if not existing:
            os.link(temporary, target)
            temporary.unlink()
        os.fsync(directory_fd)
        try:
            current = source.lstat()
        except FileNotFoundError:  # s6 trimmed the name while its inode was open.
            return
        if not os.path.samestat(identity, current):
            raise ValueError(f"Source changed during archiving: {source.name}")
        source.unlink(missing_ok=True)


def prune(destination, count, budget):
    files = sorted(p for p in destination.glob("*.gz") if BLOCK.fullmatch(p.stem))
    sizes = [p.stat().st_size for p in files]
    total = sum(sizes)
    for index, (path, size) in enumerate(zip(files, sizes)):
        if len(files) - index <= count and total <= budget:
            break
        path.unlink()
        total -= size


def run(queue, destination, level, count, budget):
    os.umask(0o077)
    directory_fd = os.open(destination, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(directory_fd, fcntl.LOCK_EX)
        temporary = destination / ".xray-archive.tmp"
        try:
            temporary.unlink(missing_ok=True)
            prune(destination, count, budget)
            failed = 0
            for source in sorted(queue.iterdir()):
                if BLOCK.fullmatch(source.name):
                    try:
                        archive_block(source, destination, temporary, level, budget, directory_fd)
                    except (ValueError, EOFError, gzip.BadGzipFile, zlib.error, FileNotFoundError) as error:
                        print(f"{source.name}: {error}", file=sys.stderr)
                        temporary.unlink(missing_ok=True)
                        failed += 1
                        continue
                    prune(destination, count, budget)
            if failed:
                raise SystemExit(f"Could not archive {failed} completed block(s); see messages above")
        finally:
            temporary.unlink(missing_ok=True)
            os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


if __name__ == "__main__":
    queue, destination, level, count, budget = sys.argv[1:]
    run(Path(queue), Path(destination), int(level), int(count), int(budget))
