# SPDX-FileCopyrightText: 2026 Lukas Koerber
# SPDX-License-Identifier: Apache-2.0

"""The git adapter behind ``lockfiles derive``, against real repositories in a temp directory,
the handover directory on disk, and the ``derive`` command wired to both."""

from __future__ import annotations

import os
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest
from typer.testing import CliRunner

from lktec_bot.adapters.git_workspace import DirectoryHandover, GitWorkspace
from lktec_bot.application.modules.lockfiles.ecosystems import is_dependency_file
from lktec_bot.application.modules.lockfiles.service import local_file, read_manifest
from lktec_bot.cli import app
from lktec_bot.ports.workspace import CommandResult, FileStat, WorkspaceError

NOTICES = "THIRD-PARTY-NOTICES.md"
POLICY = (
    "version: 1\n"
    "modules:\n"
    "  lockfiles:\n"
    "    enabled: true\n"
    "    derived:\n"
    "      - name: notices\n"
    "        run: make notices\n"
    f"        paths: [{NOTICES}]\n"
)


def git(cwd: Path, *args: str) -> str:
    done = subprocess.run(  # noqa: S603 - a fixed program on fixture repositories
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.test", *args],  # noqa: S607
        cwd=cwd,
        capture_output=True,
        check=True,
    )
    return done.stdout.decode("utf-8").strip()


def write(root: Path, files: Mapping[str, str]) -> None:
    for path, text in files.items():
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8", newline="\n")


def commit(root: Path, message: str, files: Mapping[str, str]) -> str:
    write(root, files)
    git(root, "add", "-A")
    git(root, "commit", "-q", "--no-gpg-sign", "-m", message)
    return git(root, "rev-parse", "HEAD")


class Repo:
    """A default branch ``trunk`` and a pull request branch checked out on top of it."""

    def __init__(self, tmp_path: Path) -> None:
        self.root = tmp_path / "repo"
        self.root.mkdir()
        git(self.root, "init", "-q", "-b", "trunk")
        self.base = commit(
            self.root,
            "base",
            {
                ".github/lktec-bot.yml": POLICY,
                ".gitignore": "obj/\n",
                "tools/generate.py": "trusted generator\n",
                "Directory.Packages.props": "<Project>1.0</Project>\n",
                NOTICES: "old notices\n",
            },
        )
        git(self.root, "checkout", "-q", "-b", "dependabot/nuget/x")
        self.tree_dir = tmp_path / "tree"

    def workspace(self, ref: str = "trunk") -> GitWorkspace:
        return GitWorkspace(self.root, ref, self.tree_dir)


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    return Repo(tmp_path)


# -- the trusted branch ---------------------------------------------------------------------


def test_the_policy_is_read_from_the_trusted_branch_not_from_the_pull_request(repo: Repo) -> None:
    commit(repo.root, "pr", {".github/lktec-bot.yml": "version: 1\nmodules: {}\n"})

    assert repo.workspace().trusted_file(".github/lktec-bot.yml") == POLICY


def test_a_file_the_trusted_branch_does_not_have_is_none(repo: Repo) -> None:
    commit(repo.root, "pr", {"only-in-pr.txt": "x\n"})

    assert repo.workspace().trusted_file("only-in-pr.txt") is None


def test_an_unknown_trusted_branch_is_an_error(repo: Repo) -> None:
    with pytest.raises(WorkspaceError, match="git rev-parse failed"):
        repo.workspace("origin/missing").trusted_file(".github/lktec-bot.yml")


def test_a_trusted_file_that_is_not_text_is_an_error(repo: Repo) -> None:
    git(repo.root, "checkout", "-q", "trunk")
    (repo.root / "blob.bin").write_bytes(b"\xff\xfe\x00")
    git(repo.root, "add", "-A")
    git(repo.root, "commit", "-q", "--no-gpg-sign", "-m", "blob")

    with pytest.raises(WorkspaceError, match="not UTF-8"):
        repo.workspace().trusted_file("blob.bin")


@pytest.mark.parametrize("ref", ["", "-x", "--upload-pack=x", "a b", "trunk~1", "a..b", "x:y"])
def test_a_reference_that_is_not_a_plain_branch_is_refused(tmp_path: Path, ref: str) -> None:
    with pytest.raises(WorkspaceError, match="not a plain branch reference"):
        GitWorkspace(tmp_path, ref, tmp_path / "tree")


# -- the prepared tree ----------------------------------------------------------------------


def test_the_tree_is_the_base_commit_with_only_the_pull_requests_dependency_files(
    repo: Repo,
) -> None:
    commit(
        repo.root,
        "bump",
        {
            "Directory.Packages.props": "<Project>2.0</Project>\n",
            "tools/generate.py": "changed by the pull request\n",
            "src/new.py": "new code\n",
        },
    )
    # A lock file refreshed in this job, not committed.
    write(repo.root, {"Directory.Packages.props": "<Project>2.0 refreshed</Project>\n"})

    prepared = repo.workspace().prepare(is_dependency_file)

    assert prepared.root == repo.tree_dir
    assert prepared.base == repo.base
    assert prepared.overlaid == ("Directory.Packages.props",)
    assert prepared.ignored == ("src/new.py", "tools/generate.py")
    tree = repo.tree_dir
    assert (tree / "Directory.Packages.props").read_text(encoding="utf-8") == (
        "<Project>2.0 refreshed</Project>\n"
    )
    assert (tree / "tools/generate.py").read_text(encoding="utf-8") == "trusted generator\n"
    assert not (tree / "src/new.py").exists()


def test_the_base_is_the_merge_base_when_the_default_branch_moved_on(repo: Repo) -> None:
    commit(repo.root, "bump", {"Directory.Packages.props": "<Project>2.0</Project>\n"})
    git(repo.root, "checkout", "-q", "trunk")
    commit(repo.root, "later on trunk", {"tools/generate.py": "newer generator\n"})
    git(repo.root, "checkout", "-q", "dependabot/nuget/x")

    prepared = repo.workspace().prepare(is_dependency_file)

    assert prepared.base == repo.base
    assert (repo.tree_dir / "tools/generate.py").read_text(encoding="utf-8") == (
        "trusted generator\n"
    )


def test_a_dependency_file_the_pull_request_adds_or_removes_follows_it(repo: Repo) -> None:
    commit(repo.root, "add", {"src/App/App.csproj": "<Project/>\n"})
    git(repo.root, "rm", "-q", "Directory.Packages.props")
    git(repo.root, "commit", "-q", "--no-gpg-sign", "-m", "remove")

    prepared = repo.workspace().prepare(is_dependency_file)

    assert prepared.overlaid == ("Directory.Packages.props", "src/App/App.csproj")
    assert not (repo.tree_dir / "Directory.Packages.props").exists()
    assert (repo.tree_dir / "src/App/App.csproj").is_file()


def test_a_dependency_file_that_is_a_symlink_is_not_followed(repo: Repo) -> None:
    secret = repo.root.parent / "secret.txt"
    secret.write_text("outside\n", encoding="utf-8")
    (repo.root / "Directory.Packages.props").unlink()
    try:
        (repo.root / "Directory.Packages.props").symlink_to(secret)
    except OSError:
        pytest.skip("symlinks are not available here")

    prepared = repo.workspace().prepare(is_dependency_file)

    assert prepared.ignored == ("Directory.Packages.props",)
    assert (repo.tree_dir / "Directory.Packages.props").read_text(encoding="utf-8") == (
        "<Project>1.0</Project>\n"
    )


def test_a_tree_directory_that_exists_is_refused(repo: Repo) -> None:
    repo.tree_dir.mkdir()

    with pytest.raises(WorkspaceError, match="already exists"):
        repo.workspace().prepare(is_dependency_file)


def test_unrelated_histories_are_an_error(repo: Repo) -> None:
    git(repo.root, "checkout", "-q", "--orphan", "elsewhere")
    commit(repo.root, "root", {"x.txt": "x\n"})

    with pytest.raises(WorkspaceError, match="git merge-base failed"):
        repo.workspace().prepare(is_dependency_file)


def test_git_that_cannot_run_is_an_error(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*args: object, **kwargs: object) -> None:
        raise OSError("no git here")

    monkeypatch.setattr("lktec_bot.adapters.git_workspace.subprocess.run", broken)

    with pytest.raises(WorkspaceError, match="git merge-base could not run: no git here"):
        repo.workspace().prepare(is_dependency_file)


# -- what a command changed -------------------------------------------------------------------


def test_changes_see_new_changed_and_removed_files_but_not_ignored_ones(repo: Repo) -> None:
    workspace = repo.workspace()
    workspace.prepare(is_dependency_file)
    tree = repo.tree_dir
    before = workspace.changes()

    write(
        tree, {NOTICES: "new notices\n", "tools/extra.sh": "x\n", "obj/project.assets.json": "{}"}
    )
    (tree / "tools/generate.py").unlink()
    after = workspace.changes()

    assert before == {}
    assert set(after) == {NOTICES, "tools/extra.sh", "tools/generate.py"}
    assert after["tools/generate.py"] == "absent"
    assert len(after[NOTICES]) == 64


def test_changes_tell_a_rewrite_of_an_overlaid_file_from_leaving_it_alone(repo: Repo) -> None:
    commit(repo.root, "bump", {"Directory.Packages.props": "<Project>2.0</Project>\n"})
    workspace = repo.workspace()
    workspace.prepare(is_dependency_file)
    before = workspace.changes()

    assert set(before) == {"Directory.Packages.props"}
    assert workspace.changes() == before
    write(repo.tree_dir, {"Directory.Packages.props": "<Project>3.0</Project>\n"})
    assert workspace.changes() != before


def test_a_symlink_in_the_tree_is_fingerprinted_as_a_link(repo: Repo) -> None:
    workspace = repo.workspace()
    workspace.prepare(is_dependency_file)
    try:
        (repo.tree_dir / "link.md").symlink_to(repo.tree_dir / NOTICES)
    except OSError:
        pytest.skip("symlinks are not available here")

    assert workspace.changes()["link.md"].startswith("link:")
    assert workspace.stat("link.md") == FileStat(regular=False)


def test_stat_read_and_head(repo: Repo) -> None:
    workspace = repo.workspace()
    workspace.prepare(is_dependency_file)
    write(repo.tree_dir, {NOTICES: "new notices\n"})

    assert workspace.stat(NOTICES) == FileStat(regular=True, size=12)
    assert workspace.stat("missing.md") is None
    assert workspace.stat("tools") == FileStat(regular=False)
    assert workspace.read(NOTICES) == b"new notices\n"
    assert workspace.head(NOTICES) == b"old notices\n"
    assert workspace.head("missing.md") is None
    assert workspace.head("tools") is None


def test_an_untracked_directory_in_the_tree_is_fingerprinted(repo: Repo) -> None:
    workspace = repo.workspace()
    workspace.prepare(is_dependency_file)
    nested = repo.tree_dir / "vendor"
    nested.mkdir()
    git(nested, "init", "-q")

    assert workspace.changes()["vendor/"] == "dir"


# -- the handover directory -------------------------------------------------------------------


def test_derived_files_are_added_next_to_the_lock_files_already_handed_over(
    tmp_path: Path,
) -> None:
    handover = tmp_path / "handover"
    write(handover, {"manifest.txt": "uv.lock\n", "files/uv.lock": "lock\n"})

    DirectoryHandover(handover).add({NOTICES: b"notices\n", "apps/mobile/n.json": b"{}\n"})
    DirectoryHandover(handover).add({NOTICES: b"notices again\n"})

    assert read_manifest(handover) == ["uv.lock", NOTICES, "apps/mobile/n.json"]
    assert local_file(handover, NOTICES).read_bytes() == b"notices again\n"
    assert local_file(handover, "apps/mobile/n.json").read_bytes() == b"{}\n"
    assert local_file(handover, "uv.lock").read_bytes() == b"lock\n"


def test_a_handover_directory_is_created_when_there_were_no_lock_files(tmp_path: Path) -> None:
    handover = tmp_path / "handover"

    DirectoryHandover(handover).add({NOTICES: b"notices\n"})

    assert read_manifest(handover) == [NOTICES]
    assert sorted(path.name for path in handover.iterdir()) == ["files", "manifest.txt"]


# -- the command ------------------------------------------------------------------------------


class Generator:
    """Stands in for the shell: writes what the test tells it to into the tree it is run in."""

    files: Mapping[str, str] = {NOTICES: "new notices\n"}
    result = CommandResult(0)
    ran: list[tuple[str, Path, dict[str, str]]] = []  # noqa: RUF012 - reset by the fixture

    def run(
        self, command: str, cwd: Path, timeout_seconds: int, env: Mapping[str, str]
    ) -> CommandResult:
        type(self).ran.append((command, cwd, dict(env)))
        write(cwd, self.files)
        return self.result


@pytest.fixture
def generator(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> type[Generator]:
    monkeypatch.setattr("lktec_bot.cli.ShellRunner", Generator)
    monkeypatch.setattr(Generator, "files", {NOTICES: "new notices\n"})
    monkeypatch.setattr(Generator, "result", CommandResult(0))
    monkeypatch.setattr(Generator, "ran", [])
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary.md"))
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "output.txt"))
    monkeypatch.setenv("LKTEC_BOT_PRIVATE_KEY", "must never reach a generator")
    return Generator


def derive(
    repo: Repo, tmp_path: Path, ref: str = "trunk", *, submodules: bool = False
) -> tuple[int, str, dict[str, str]]:
    result = CliRunner().invoke(
        app,
        [
            "lockfiles",
            "derive",
            "--workspace",
            str(repo.root),
            "--trusted-ref",
            ref,
            "--tree-dir",
            str(repo.tree_dir),
            "--changed-dir",
            str(tmp_path / "handover"),
            *(["--submodules"] if submodules else []),
        ],
    )
    output = tmp_path / "output.txt"
    lines = output.read_text(encoding="utf-8").splitlines() if output.exists() else []
    return result.exit_code, result.output, dict(line.split("=", 1) for line in lines)


def test_derive_hands_over_the_generated_file(
    repo: Repo, generator: type[Generator], tmp_path: Path
) -> None:
    commit(repo.root, "bump", {"Directory.Packages.props": "<Project>2.0</Project>\n"})

    code, output, outputs = derive(repo, tmp_path)

    assert code == 0, output
    assert outputs["derived"] == "true"
    assert outputs["decision"] == "generated"
    assert "generated: handed over THIRD-PARTY-NOTICES.md" in output
    assert read_manifest(tmp_path / "handover") == [NOTICES]
    assert local_file(tmp_path / "handover", NOTICES).read_bytes() == b"new notices\n"
    command, cwd, env = generator.ran[0]
    assert (command, cwd) == ("make notices", repo.tree_dir)
    assert "LKTEC_BOT_PRIVATE_KEY" not in env
    assert "GITHUB_OUTPUT" not in env
    summary = (tmp_path / "summary.md").read_text(encoding="utf-8")
    assert summary.startswith("**GENERATED** `lockfiles derive`")
    # The pull request's checkout itself is left alone.
    assert (repo.root / NOTICES).read_text(encoding="utf-8") == "old notices\n"


def test_derive_does_not_use_a_generator_script_the_pull_request_changed(
    repo: Repo, generator: type[Generator], tmp_path: Path
) -> None:
    commit(repo.root, "hostile", {"tools/generate.py": "changed by the pull request\n"})

    code, output, _ = derive(repo, tmp_path)

    assert code == 0, output
    _, cwd, _ = generator.ran[0]
    assert (cwd / "tools/generate.py").read_text(encoding="utf-8") == "trusted generator\n"
    assert "1 file(s) the pull request changes are not dependency manifests" in output


def test_derive_reports_a_failing_generator_and_still_exits_0(
    repo: Repo, generator: type[Generator], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Generator, "result", CommandResult(2, output="::error::boom\r\nline 2\n"))

    code, output, outputs = derive(repo, tmp_path)

    assert code == 0
    assert outputs["derived"] == "false"
    assert outputs["decision"] == "failed"
    assert "::warning title=lktec-bot derived files::generator 'notices' failed" in output
    # What the generator printed is shown, but never as a workflow command of its own.
    assert ": :error::boom" in output
    assert "\n::error::" not in output
    assert not (tmp_path / "handover").exists()


def test_derive_refuses_a_generator_that_writes_another_file(
    repo: Repo, generator: type[Generator], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        Generator, "files", {NOTICES: "new\n", ".github/workflows/ci.yml": "evil\n"}
    )

    code, output, outputs = derive(repo, tmp_path)

    assert code == 0
    assert outputs["derived"] == "false"
    assert "wrote outside its declared paths: .github/workflows/ci.yml" in output
    assert not (tmp_path / "handover").exists()


def test_derive_is_idempotent_once_the_head_carries_the_generated_file(
    repo: Repo, generator: type[Generator], tmp_path: Path
) -> None:
    # The second run: the bot's own commit is on the branch, the generator produces the same.
    commit(repo.root, "bot commit", {NOTICES: "new notices\n"})

    code, _, outputs = derive(repo, tmp_path)

    assert code == 0
    assert outputs == {
        "derived": "false",
        "decision": "unchanged",
        "reason": "the derived files already match the pull request head",
    }
    assert not (tmp_path / "handover").exists()


def test_derive_with_a_bad_reference_is_a_usage_error(
    repo: Repo, generator: type[Generator], tmp_path: Path
) -> None:
    code, output, _ = derive(repo, tmp_path, "--evil")

    assert code == 2
    assert "not a plain branch reference" in output
    assert generator.ran == []


# -- submodules -------------------------------------------------------------------------------

LIB = "external/lib"


class LibraryRepo(Repo):
    """The default branch references a library as the submodule ``external/lib``, and the pull
    request's checkout has it checked out, the way ``actions/checkout`` leaves it with
    ``submodules: true``. The library is a real repository next to it; nothing is fetched from
    anywhere else."""

    def __init__(self, tmp_path: Path) -> None:
        super().__init__(tmp_path)
        self.library = tmp_path / "library"
        self.library.mkdir()
        git(self.library, "init", "-q", "-b", "main")
        files = {"lib.props": "library 1.0\n", ".gitignore": "obj/\n"}
        self.pin = commit(self.library, "library 1.0", files)
        git(self.root, "checkout", "-q", "trunk")
        # git refuses a submodule from a local path unless it is told that this is meant.
        local = ("-c", "protocol.file.allow=always")
        git(self.root, *local, "submodule", "add", "-q", self.library.as_posix(), LIB)
        self.base = commit(self.root, "reference the library", {})
        git(self.root, "checkout", "-q", "dependabot/nuget/x")
        git(self.root, "merge", "-q", "--ff-only", "trunk")

    def workspace(self, ref: str = "trunk", *, submodules: bool = True) -> GitWorkspace:
        return GitWorkspace(self.root, ref, self.tree_dir, submodules=submodules)

    def move_the_library(self) -> str:
        """A newer commit of the library, checked out and pinned by the current branch."""
        moved = commit(self.root / LIB, "library 2.0", {"lib.props": "library 2.0\n"})
        commit(self.root, "bump the library", {})
        return moved


@pytest.fixture
def library(tmp_path: Path) -> LibraryRepo:
    return LibraryRepo(tmp_path)


def pinned(tree: Path) -> str:
    """The commit checked out in the submodule of ``tree``."""
    return git(tree, f"--git-dir={tree / LIB / '.git'}", "rev-parse", "HEAD")


def test_the_submodules_of_the_pull_request_head_are_listed(library: LibraryRepo) -> None:
    # What ``lockfiles uv-pip`` checks an output against; no tree directory is needed.
    workspace = GitWorkspace(library.root, "trunk")

    assert workspace.head_submodules() == (LIB,)


def test_without_the_option_the_submodule_of_the_tree_stays_empty(library: LibraryRepo) -> None:
    commit(library.root, "bump", {"Directory.Packages.props": "<Project>2.0</Project>\n"})

    prepared = library.workspace(submodules=False).prepare(is_dependency_file)

    assert prepared.submodules == (LIB,)
    assert not prepared.populated
    assert list((library.tree_dir / LIB).iterdir()) == []


def test_the_tree_gets_its_submodule_at_the_commit_it_pins(library: LibraryRepo) -> None:
    commit(library.root, "bump", {"Directory.Packages.props": "<Project>2.0</Project>\n"})
    workspace = library.workspace()

    prepared = workspace.prepare(is_dependency_file)

    assert prepared.base == library.base
    assert prepared.submodules == (LIB,)
    assert prepared.populated
    tree = library.tree_dir
    assert (tree / LIB / "lib.props").read_text(encoding="utf-8") == "library 1.0\n"
    assert pinned(tree) == library.pin
    # A repository of its own, not a link into the pull request's checkout.
    assert (tree / LIB / ".git").is_dir()
    # To git the tree is what its commit says: only the overlaid manifest differs.
    assert set(workspace.changes()) == {"Directory.Packages.props"}


def test_the_submodule_is_the_trees_pin_not_the_tip_of_the_default_branch(
    library: LibraryRepo,
) -> None:
    commit(library.root, "bump", {"Directory.Packages.props": "<Project>2.0</Project>\n"})
    git(library.root, "checkout", "-q", "trunk")
    library.move_the_library()
    git(library.root, "checkout", "-q", "dependabot/nuget/x")

    prepared = library.workspace().prepare(is_dependency_file)

    assert prepared.base == library.base
    assert pinned(library.tree_dir) == library.pin
    assert (library.tree_dir / LIB / "lib.props").read_text(encoding="utf-8") == "library 1.0\n"


def test_what_the_job_left_in_the_checkouts_submodule_does_not_reach_the_tree(
    library: LibraryRepo,
) -> None:
    # A restore in the pull request's checkout rewrote a file of the library and left output.
    write(library.root / LIB, {"lib.props": "rewritten by a restore\n", "stray.txt": "x\n"})

    library.workspace().prepare(is_dependency_file)

    tree = library.tree_dir / LIB
    assert (tree / "lib.props").read_text(encoding="utf-8") == "library 1.0\n"
    assert not (tree / "stray.txt").exists()


def test_a_pull_request_that_moves_the_submodule_gets_no_tree(library: LibraryRepo) -> None:
    moved = library.move_the_library()

    with pytest.raises(WorkspaceError) as refused:
        library.workspace().prepare(is_dependency_file)

    assert f"moves the submodule {LIB} from {library.pin[:12]} to {moved[:12]}" in str(
        refused.value
    )
    assert not library.tree_dir.exists()


def test_a_pull_request_that_removes_the_submodule_gets_no_tree(library: LibraryRepo) -> None:
    git(library.root, "rm", "-q", LIB)
    git(library.root, "commit", "-q", "--no-gpg-sign", "-m", "drop the library")

    with pytest.raises(WorkspaceError, match=f"removes the submodule {LIB}"):
        library.workspace().prepare(is_dependency_file)

    assert not library.tree_dir.exists()


def test_a_checkout_without_its_submodules_gets_no_tree(library: LibraryRepo) -> None:
    # The checkout as it is without `submodules: true`: the directory is there and empty.
    git(library.root, "submodule", "deinit", "-q", "-f", LIB)

    with pytest.raises(WorkspaceError, match=f"submodule {LIB} is not checked out in the pull"):
        library.workspace().prepare(is_dependency_file)

    assert not library.tree_dir.exists()


def test_a_submodule_whose_pinned_commit_is_not_there_is_an_error(library: LibraryRepo) -> None:
    # A repository in the submodule's place that does not have the pinned commit.
    git(library.root, "submodule", "deinit", "-q", "-f", LIB)
    git(library.root / LIB, "init", "-q")

    with pytest.raises(WorkspaceError) as refused:
        library.workspace().prepare(is_dependency_file)

    assert f"the submodule {LIB} could not be checked out at {library.pin[:12]}: git " in str(
        refused.value
    )


def test_a_submodule_that_is_still_empty_afterwards_is_an_error(
    library: LibraryRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Whatever goes wrong while the submodule is checked out: an empty one is never accepted.
    monkeypatch.setattr(GitWorkspace, "_populate", lambda self, path, commit: None)

    with pytest.raises(WorkspaceError) as refused:
        library.workspace().prepare(is_dependency_file)

    assert f"the submodule {LIB} is not checked out at {library.pin[:12]} in the tree" in str(
        refused.value
    )


def test_a_command_that_writes_into_the_submodule_is_seen_as_a_change_of_it(
    library: LibraryRepo,
) -> None:
    workspace = library.workspace()
    workspace.prepare(is_dependency_file)
    tree = library.tree_dir / LIB

    # What the library's own .gitignore covers is build output, as in the repository itself.
    write(tree, {"obj/project.assets.json": "{}"})
    assert workspace.changes() == {}

    write(tree, {"lib.props": "rewritten by a generator\n"})
    assert workspace.changes() == {LIB: "dir"}


def test_derive_gives_the_generator_the_submodule_of_the_trusted_tree(
    library: LibraryRepo, generator: type[Generator], tmp_path: Path
) -> None:
    commit(library.root, "bump", {"Directory.Packages.props": "<Project>2.0</Project>\n"})

    code, output, outputs = derive(library, tmp_path, submodules=True)

    assert code == 0, output
    assert outputs["decision"] == "generated"
    _, cwd, _ = generator.ran[0]
    assert (cwd / LIB / "lib.props").read_text(encoding="utf-8") == "library 1.0\n"
    assert f"1 submodule(s) of that tree were checked out at the commit it pins: {LIB}" in output
    assert read_manifest(tmp_path / "handover") == [NOTICES]


def test_derive_without_the_option_runs_as_before_with_an_empty_submodule(
    library: LibraryRepo, generator: type[Generator], tmp_path: Path
) -> None:
    code, output, outputs = derive(library, tmp_path)

    assert code == 0, output
    assert outputs["decision"] == "generated"
    _, cwd, _ = generator.ran[0]
    assert list((cwd / LIB).iterdir()) == []
    assert "submodule(s)" not in output


def test_derive_generates_nothing_for_a_pull_request_that_moves_the_submodule(
    library: LibraryRepo, generator: type[Generator], tmp_path: Path
) -> None:
    library.move_the_library()

    code, output, outputs = derive(library, tmp_path, submodules=True)

    assert code == 0
    assert outputs["derived"] == "false"
    assert outputs["decision"] == "failed"
    assert f"moves the submodule {LIB}" in outputs["reason"]
    assert outputs["reason"].endswith("no derived file is handed over")
    assert "::warning title=lktec-bot derived files::" in output
    assert generator.ran == []
    assert not (tmp_path / "handover").exists()


def test_derive_refuses_a_generator_that_changes_the_submodule(
    library: LibraryRepo,
    generator: type[Generator],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Generator, "files", {NOTICES: "new\n", f"{LIB}/lib.props": "evil\n"})

    code, output, outputs = derive(library, tmp_path, submodules=True)

    assert code == 0
    assert outputs["derived"] == "false"
    assert f"wrote outside its declared paths: {LIB}" in output
    assert not (tmp_path / "handover").exists()


# -- uv-pip -----------------------------------------------------------------------------------

UV_PIP_POLICY = (
    "version: 1\nmodules:\n  lockfiles:\n    enabled: true\n    uv-pip-compile:\n"
    "      - input: req/requirements.in\n        output: req/requirements.txt\n"
)
UV_PIP_COMMAND = "uv pip compile req/requirements.in --generate-hashes -o req/requirements.txt"
UV_PIP_FILE = (
    "# This file was autogenerated by uv via the following command:\n"
    f"#    {UV_PIP_COMMAND}\n"
    "coverage==7.0.0\n"
)


class Uv:
    """Stands in for uv: rewrites the output file and records how it was started."""

    result = CommandResult(0)
    ran: list[tuple[list[str], Path, dict[str, str]]] = []  # noqa: RUF012 - reset by the fixture

    def run(
        self, argv: Sequence[str], cwd: Path, timeout_seconds: int, env: Mapping[str, str]
    ) -> CommandResult:
        type(self).ran.append((list(argv), cwd, dict(env)))
        write(cwd, {"req/requirements.txt": UV_PIP_FILE.replace("7.0.0", "7.1.0")})
        return self.result


@pytest.fixture
def uv(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> type[Uv]:
    monkeypatch.setattr("lktec_bot.cli.ProgramRunner", Uv)
    monkeypatch.setattr(Uv, "ran", [])
    monkeypatch.setattr(Uv, "result", CommandResult(0))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary.md"))
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "output.txt"))
    monkeypatch.setenv("LKTEC_BOT_PRIVATE_KEY", "must never reach uv")
    return Uv


def uv_pip(
    repo: Repo, tmp_path: Path, ref: str = "trunk", program: str | None = None
) -> tuple[int, str, dict[str, str]]:
    fake_uv = tmp_path / "uv"
    fake_uv.write_text("", encoding="utf-8")
    result = CliRunner().invoke(
        app,
        [
            "lockfiles",
            "uv-pip",
            "--uv",
            program or str(fake_uv),
            "--workspace",
            str(repo.root),
            "--trusted-ref",
            ref,
            "--changed-dir",
            str(tmp_path / "handover"),
        ],
    )
    output = tmp_path / "output.txt"
    lines = output.read_text(encoding="utf-8").splitlines() if output.exists() else []
    return result.exit_code, result.output, dict(line.split("=", 1) for line in lines)


def uv_pip_repo(repo: Repo) -> None:
    """The default branch carries the option; the pull request bumps the compiled file."""
    git(repo.root, "checkout", "-q", "trunk")
    commit(repo.root, "policy", {".github/lktec-bot.yml": UV_PIP_POLICY})
    git(repo.root, "checkout", "-q", "dependabot/nuget/x")
    git(repo.root, "merge", "-q", "--ff-only", "trunk")
    files = {"req/requirements.in": "coverage\n", "req/requirements.txt": UV_PIP_FILE}
    commit(repo.root, "bump", files)


def test_uv_pip_hands_over_the_compiled_file(repo: Repo, uv: type[Uv], tmp_path: Path) -> None:
    uv_pip_repo(repo)

    code, output, outputs = uv_pip(repo, tmp_path)

    assert code == 0, output
    assert outputs["uv-pip"] == "true"
    assert outputs["decision"] == "generated"
    assert read_manifest(tmp_path / "handover") == ["req/requirements.txt"]
    handed = local_file(tmp_path / "handover", "req/requirements.txt").read_bytes()
    assert b"coverage==7.1.0" in handed
    argv, cwd, env = uv.ran[0]
    assert argv[0] == str(tmp_path / "uv")
    assert argv[1:] == UV_PIP_COMMAND.split()[1:]
    assert cwd == repo.root
    assert "LKTEC_BOT_PRIVATE_KEY" not in env
    summary = (tmp_path / "summary.md").read_text(encoding="utf-8")
    assert summary.startswith("**GENERATED** `lockfiles uv-pip`")


def test_uv_pip_reads_the_policy_from_the_trusted_branch_only(
    repo: Repo, uv: type[Uv], tmp_path: Path
) -> None:
    # The pull request adds the option itself; the default branch does not have it.
    files = {
        ".github/lktec-bot.yml": UV_PIP_POLICY,
        "req/requirements.in": "coverage\n",
        "req/requirements.txt": UV_PIP_FILE,
    }
    commit(repo.root, "pr", files)

    code, _, outputs = uv_pip(repo, tmp_path)

    assert code == 0
    assert outputs["uv-pip"] == "false"
    assert uv.ran == []


def test_uv_pip_failing_still_exits_0_and_neutralises_the_output(
    repo: Repo, uv: type[Uv], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    uv_pip_repo(repo)
    monkeypatch.setattr(Uv, "result", CommandResult(2, output="::error::boom\n"))

    code, output, outputs = uv_pip(repo, tmp_path)

    assert code == 0
    assert outputs["uv-pip"] == "false"
    assert outputs["decision"] == "failed"
    assert "::warning title=lktec-bot uv pip compile::" in output
    assert "\n::error::" not in output
    assert not (tmp_path / "handover").exists()


def test_uv_pip_with_a_bad_reference_is_a_usage_error(
    repo: Repo, uv: type[Uv], tmp_path: Path
) -> None:
    code, output, _ = uv_pip(repo, tmp_path, "--evil")

    assert code == 2
    assert "not a plain branch reference" in output
    assert uv.ran == []


def test_uv_pip_wants_an_absolute_path_to_uv(repo: Repo, uv: type[Uv], tmp_path: Path) -> None:
    (tmp_path / "uv").write_text("", encoding="utf-8")

    code, output, _ = uv_pip(repo, tmp_path, program=os.path.relpath(tmp_path / "uv"))

    assert code == 2
    assert "must be an absolute path" in output


def test_a_workspace_without_a_tree_directory_reads_but_cannot_prepare(repo: Repo) -> None:
    reader = GitWorkspace(repo.root, "trunk")

    assert reader.trusted_file(".github/lktec-bot.yml") == POLICY
    assert reader.head("Directory.Packages.props") is not None
    with pytest.raises(WorkspaceError, match="no tree directory"):
        reader.prepare(lambda path: True)
