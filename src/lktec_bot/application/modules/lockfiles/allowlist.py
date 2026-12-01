# SPDX-FileCopyrightText: 2026 Lukas Koerber
# SPDX-License-Identifier: Apache-2.0

"""The one place that decides whether the module may commit a path. Pure: no I/O.

Three kinds of file pass, and nothing else:

- a **lock file**: its file name is one the module knows (``ecosystems.py``);
- a **derived file**: its path is listed, exactly, under ``derived[].paths`` of the policy, and
  that policy is the one of the default branch;
- a **compiled requirements file**: its path is the ``output`` of a ``uv-pip-compile`` entry of
  that same policy. ``requirements.txt`` is not a lock file name, so this is opt-in per path.

Both the job that generates the files and the job that commits them ask :func:`admit`. The
generating job runs code the bot does not control, so its answer is a convenience; the
committing job's answer is the one that counts, and it refuses the whole handover when a
single path is not admitted.

Only the committing job asks :func:`head_problem` as well, with the tree of the pull request
head it read through the API: an admitted path must also be a regular file of the repository
itself there (see the function).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum

from lktec_bot.application.modules.lockfiles.ecosystems import ecosystem_of, within
from lktec_bot.application.modules.lockfiles.options import LockfilesOptions
from lktec_bot.domain.paths import generated_path_problem, repo_path_problem

# A notices file is text of a few hundred kilobytes at most; a lock file may be far larger and
# keeps the handover's own cap.
MAX_DERIVED_FILE_BYTES = 2 * 1024 * 1024
# Files in one handover, lock files and derived files together. Far above what a repository
# hands over (one lock file per project, a few derived files); a manifest beyond it is not a
# refresh any more.
MAX_FILES = 1000

# git's modes of tree entries: a regular file (plain or executable), a symbolic link, a
# submodule ("gitlink") and a directory.
REGULAR_FILE_MODES = frozenset({"100644", "100755"})
SYMLINK_MODE = "120000"
GITLINK_MODE = "160000"
TREE_MODE = "040000"


class Kind(StrEnum):
    """What an admitted path is."""

    LOCKFILE = "lock file"
    DERIVED = "derived file"
    UV_PIP = "compiled requirements file"


@dataclass(frozen=True, slots=True)
class Admission:
    """The verdict on one path.

    ``kind`` is ``None`` when the path is refused and ``problem`` says why. ``left_out`` marks
    a lock file that is allowed in principle but excluded by the ``ecosystems`` or ``paths``
    option: it is ignored, not refused.
    """

    path: str
    kind: Kind | None
    problem: str = ""
    left_out: bool = False

    @property
    def refused(self) -> bool:
        return self.kind is None


def admit(path: str, size: int, options: LockfilesOptions) -> Admission:
    """Decide whether ``path``, a file of ``size`` bytes, may be committed under ``options``."""
    problem = repo_path_problem(path)
    if problem is not None:
        return Admission(path, None, problem)
    ecosystem = ecosystem_of(path)
    if ecosystem is not None:
        wrong_ecosystem = bool(options.ecosystems) and ecosystem not in options.ecosystems
        outside = bool(options.paths) and not any(within(path, scope) for scope in options.paths)
        return Admission(path, Kind.LOCKFILE, left_out=wrong_ecosystem or outside)
    kind = Kind.DERIVED if path in options.derived_paths() else None
    if kind is None and path in options.uv_pip_outputs():
        kind = Kind.UV_PIP
    if kind is None:
        return Admission(
            path,
            None,
            "neither a known lock file nor a path listed under derived[].paths or "
            "uv-pip-compile[].output in the policy of the default branch",
        )
    # The options model already refused such a declaration; checked again where it matters.
    problem = generated_path_problem(path)
    if problem is not None:
        return Admission(path, None, problem)
    if size > MAX_DERIVED_FILE_BYTES:
        return Admission(
            path,
            None,
            f"the {kind.value} is larger than {MAX_DERIVED_FILE_BYTES // (1024 * 1024)} MiB",
        )
    return Admission(path, kind)


def head_problem(path: str, kind: Kind, modes: Mapping[str, str]) -> str | None:
    """Why the admitted ``path`` of ``kind`` may not be committed onto the pull request head, or
    ``None`` when it may.

    ``modes`` maps every path of the head commit's tree (recursively, as git lists it: nothing
    inside a submodule) to its git mode. The name or the policy entry that admitted the path
    says nothing about where it lies in that tree; this does:

    - nothing inside a submodule (a file of another repository), below a symbolic link or
      below a file;
    - a path that exists must be a regular file there, never a symbolic link or a submodule;
    - a lock file and a compiled requirements file must exist: the module refreshes the files
      the repository already commits and never adds one. A new one is committed by hand.
    - a derived file may be new, because the default branch's policy names its exact path.
    """
    segments = path.split("/")
    for depth in range(1, len(segments)):
        ancestor = "/".join(segments[:depth])
        mode = modes.get(ancestor)
        if mode is None:
            # Nothing below a directory the head does not have exists there either.
            break
        if mode == GITLINK_MODE:
            return (
                f"lies inside the submodule {ancestor} at the pull request head; a file of "
                "another repository is never committed"
            )
        if mode == SYMLINK_MODE:
            return f"lies below {ancestor}, a symbolic link at the pull request head"
        if mode != TREE_MODE:
            return f"lies below {ancestor}, which is not a directory at the pull request head"
    mode = modes.get(path)
    if mode is None:
        if kind is Kind.DERIVED:
            return None
        return (
            f"no such file at the pull request head; the bot refreshes the {kind.value}s a "
            f"repository already has and never adds a new one (commit a new {kind.value} by "
            "hand)"
        )
    if mode == GITLINK_MODE:
        return "is a submodule at the pull request head, not a file"
    if mode == SYMLINK_MODE:
        return "is a symbolic link at the pull request head, not a regular file"
    if mode not in REGULAR_FILE_MODES:
        return "is not a regular file at the pull request head"
    return None
