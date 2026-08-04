"""Testing utilities for ChaosFS — context managers for FUSE-mounted test fixtures."""

from __future__ import annotations

import contextlib
import logging
import multiprocessing
import time
from pathlib import Path
from typing import Iterator

from fuse import FUSE

from .cli import UnmountError, _pick_unmount_command, _run_unmount
from .filesystem import ChaosFS

logger = logging.getLogger(__name__)


@contextlib.contextmanager
def mount(
    backing_dir,
    mount_point,
    client_id="client",
    meta_ttl=1.5,
    write_delay=0.8,
    rename_delay=1.2,
    drop_prob=0.0,
    seed=None,
) -> Iterator[Path]:
    """Provide a live ChaosFS mount for testing, automatically unmounted on exit."""
    backing_path = Path(backing_dir).resolve()
    mount_path = Path(mount_point).resolve()

    # Serve from a separate interpreter rather than a thread. fusepy's serve
    # loop is Python, so a server thread needs the caller's GIL to answer every
    # request. Any caller that forks a subprocess touching the mount then
    # deadlocks: the forking thread holds the GIL the server needs to answer
    # that subprocess, and both sides end up in uninterruptible sleep. "spawn"
    # keeps the server off the caller's GIL and, unlike "fork", never inherits
    # the caller's threads or file descriptors. The context is pinned because
    # the Linux default changed to "forkserver" in Python 3.14.
    server = multiprocessing.get_context("spawn").Process(
        target=_serve,
        args=(
            str(backing_path),
            str(mount_path),
            client_id,
            meta_ttl,
            write_delay,
            rename_delay,
            drop_prob,
            seed,
        ),
        daemon=True,
    )
    server.start()

    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if mount_path.is_mount():
            break
        if not server.is_alive():
            raise RuntimeError(
                f"ChaosFS server for {mount_path} exited with code "
                f"{server.exitcode} before the mount became ready"
            )
        time.sleep(0.05)
    else:
        raise RuntimeError(f"Mount point {mount_path} did not become ready within 5 seconds")

    try:
        yield mount_path
    finally:
        try:
            primary, fallback = _pick_unmount_command()
            _run_unmount(mount_path, primary, fallback)
        except UnmountError:
            logger.warning("No unmount utility found; mount %s may be left behind", mount_path)

        # Unmounting ends the serve loop; terminate if it somehow outlives it so
        # the caller is never left with a stray server process.
        server.join(timeout=5.0)
        if server.is_alive():
            server.terminate()
            server.join(timeout=5.0)


@contextlib.contextmanager
def dual_mount(
    base_path,
    writer_id="writer",
    reader_id="reader",
    writer_meta_ttl=0.5,
    writer_rename_delay=0.1,
    reader_meta_ttl=2.0,
    reader_rename_delay=0.5,
) -> Iterator[tuple[Path, Path]]:
    """Mount writer (low delays) and reader (high TTL) ChaosFS views over one backing dir."""
    base = Path(base_path).resolve()

    for name in ("backing", "writer", "reader"):
        (base / name).mkdir(parents=True, exist_ok=True)

    with mount(
        backing_dir=base / "backing",
        mount_point=base / "writer",
        client_id=writer_id,
        meta_ttl=writer_meta_ttl,
        write_delay=0.1,
        rename_delay=writer_rename_delay,
    ) as writer_mount:
        with mount(
            backing_dir=base / "backing",
            mount_point=base / "reader",
            client_id=reader_id,
            meta_ttl=reader_meta_ttl,
            write_delay=0.8,
            rename_delay=reader_rename_delay,
        ) as reader_mount:
            yield (writer_mount, reader_mount)


def _serve(
    root: str,
    mount_point: str,
    client_id: str,
    meta_ttl: float,
    write_delay: float,
    rename_delay: float,
    drop_prob: float,
    seed: int | None,
) -> None:
    """Serve one ChaosFS mount until it is unmounted.

    Entry point of the server process started by :func:`mount`. Takes the
    chaos knobs rather than a :class:`ChaosFS` instance so the arguments
    stay picklable for the "spawn" start method.
    """
    # direct_io=True disables the kernel page cache for this mount so every read
    # syscall reaches ChaosFS. Without it, the kernel caches stale snapshots
    # served during write_delay (e.g. the empty pre-write snapshot of a freshly
    # created file) and keeps returning them forever, defeating the staleness
    # model.
    FUSE(
        ChaosFS(
            root=root,
            meta_ttl=meta_ttl,
            write_delay=write_delay,
            rename_delay=rename_delay,
            drop_prob=drop_prob,
            seed=seed,
            client_id=client_id,
        ),
        mount_point,
        foreground=True,
        nothreads=True,
        allow_other=False,
        direct_io=True,
    )
