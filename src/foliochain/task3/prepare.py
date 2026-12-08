"""Demo preparation before the graph starts: the fictional month of #3 published as the month's inputs.

The month is generated into a fresh staging directory ``<workdir>/.foliochain/staging/<YYYY-MM>/`` (same
filesystem as the inputs) through #3's public API and published with one atomic rename to ``<workdir>/<YYYY-MM>/``.
A published input location is therefore always a complete month. An abandoned staging directory (a failed or
interrupted preparation) is removed first; that removal is the only deletion outside ``folio-tools``. The
manifest that #3 returns is discarded here: nothing from it reaches the graph.
"""

from __future__ import annotations

import os
import shutil
import stat
from collections.abc import Callable
from pathlib import Path

from foliochain.demo import generate_month, parse_month
from foliochain.task3.workspace import DB_SIDE_FILES, INDEX_DIR

STATE_DIR = INDEX_DIR
STAGING_DIR = "staging"
CHECKPOINT_DB = "checkpoints.sqlite"

Generate = Callable[[str, Path], object]


class PreparationError(RuntimeError):
    """The demo month cannot be prepared; the input location was not created."""


def inputs_dir(workdir: Path, month: str) -> Path:
    return workdir / month


def state_dir(workdir: Path, *, create: bool = True) -> Path:
    """``<workdir>/.foliochain/`` (checkpoints, staging and the #8 index), created if missing and kept inside."""
    path = workdir / STATE_DIR
    if create:
        path.mkdir(exist_ok=True)
    if path.is_symlink() or (os.path.lexists(path) and not path.is_dir()):
        raise PreparationError(f"{STATE_DIR}/ must be a folder inside the working directory, not a link")
    if path.exists() and path.resolve() != workdir.resolve() / STATE_DIR:
        raise PreparationError(f"{STATE_DIR}/ must be a folder inside the working directory, not a link")
    return path


def checkpoint_db(workdir: Path, *, create: bool = True) -> Path:
    """``.foliochain/checkpoints.sqlite``, checked with its SQLite side files before SQLite opens it.

    The state folder is checked by :func:`state_dir`; the database and each side file that exists must be a regular
    file with one link, directly in the state folder. A planted link (symbolic or hard) is refused, so SQLite never
    writes to a database or a file outside the working directory.
    """
    state = state_dir(workdir, create=create)
    db = state / CHECKPOINT_DB
    for path in (db, *(db.with_name(CHECKPOINT_DB + suffix) for suffix in DB_SIDE_FILES)):
        if not os.path.lexists(path):
            continue
        info = os.lstat(path)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or path.resolve() != state.resolve() / path.name:
            raise PreparationError(
                f"{STATE_DIR}/{path.name} must be a regular file inside the state folder, not a link; nothing was "
                "opened"
            )
    return db


def staging_dir(workdir: Path, month: str) -> Path:
    """``.foliochain/staging/<month>``; refuses a staging folder (or state folder) that is a link or leaves it."""
    parse_month(month)  # a month is YYYY-MM, so the path cannot leave the staging folder
    state = state_dir(workdir)
    parent = state / STAGING_DIR
    if parent.is_symlink() or (os.path.lexists(parent) and not parent.is_dir()):
        raise PreparationError(f"{STATE_DIR}/{STAGING_DIR}/ must be a folder, not a link")
    if parent.resolve() != state.resolve() / STAGING_DIR:
        raise PreparationError(f"{STATE_DIR}/{STAGING_DIR}/ resolves outside the state folder")
    return parent / month


def prepare_demo_month(workdir: Path, month: str, generate: Generate = generate_month) -> bool:
    """Prepare and publish the demo month unless its input location exists; return whether it was prepared."""
    inputs = inputs_dir(workdir, month)
    if os.path.lexists(inputs):
        return False
    remove_abandoned_staging(workdir, month)
    staging = staging_dir(workdir, month)  # checked again: nothing outside the staging folder is created
    staging.parent.mkdir(exist_ok=True)
    staging.mkdir()
    generate(month, staging)  # #3's API; the returned manifest is deliberately dropped
    os.rename(staging, inputs)
    return True


def remove_abandoned_staging(workdir: Path, month: str) -> None:
    """Remove ``.foliochain/staging/<month>`` left by an earlier preparation (only that path, never anything else).

    The staging folder and its parents are checked first (:func:`staging_dir`), so a planted link never makes this
    delete anything outside ``.foliochain/staging/``; a link at the month path itself is removed, not followed.
    """
    staging = staging_dir(workdir, month)
    if staging.is_symlink():
        staging.unlink()
    elif staging.exists():
        shutil.rmtree(staging)
