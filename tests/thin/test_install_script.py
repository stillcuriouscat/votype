"""No Install script: the Package is the only thing the user runs to install, upgrade or configure Votype.

GLOSSARY.md "Install script" (the user's requirement, 2026-10-03/05): `sudo dpkg -i votype.deb` is the one
install and upgrade step; any other file the user would run for it (`.sh`, `.py`, ...) must not exist.
The Deploy script it replaced (scripts/deploy, removed in dd1983d) ran `sudo apt install` on the host.

Checked on the files in git's index, read from git, not from the working tree (untracked and ignored files,
such as docs/plans/ or bd's dolt-server files in the main checkout, are not part of the project, and the
working tree's permissions do not matter):
  - every runnable file outside the Package's sources (votype/, packaging/) and the tests is a known
    developer or test tool (TOOLS), and none of them runs sudo: they never touch the host system;
  - the docs (README.md, GLOSSARY.md, docs/) show `sudo dpkg -i <...>.deb` as the only privileged command
    and no `apt install` or `pip install`; every script they mention is one of TOOLS; the README's
    install section gives exactly that one command.
"""

import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

REPO_ROOT = Path(__file__).resolve().parents[2]
PACKAGE_AND_TESTS = ("votype", "packaging", "tests")  # packaging/ holds the Package's own maintainer scripts
RUNNABLE_SUFFIXES = (".sh", ".bash", ".py", ".pl", ".rb")
RUNNABLE_NAMES = ("Makefile", "justfile")
TOOLS = {
    "scripts/build-deb.sh": "builds the Package",
    "scripts/pre-release-check": "test tool: installs only inside its gate and lifecycle containers",
    "scripts/verify-deb-lifecycle.sh": "test tool: installs only inside a throwaway container",
    "scripts/run-candidate.sh": "runs an extracted Candidate on its own config root, installs nothing",
    "scripts/install-git-hooks.sh": "developer tool: the sandbox tests before every git push",
    "docker-sandbox/run-tests.sh": "test tool: the sandbox tests",
    "docker-sandbox/run-python.sh": "test tool: Python inside the sandbox",
    "docker-sandbox/lib.sh": "sourced by the two sandbox tools",
}
INSTALL_STEP = re.compile(r"^sudo dpkg -i \S+\.deb$")
PACKAGE_MANAGER_INSTALL = re.compile(r"\b(apt|apt-get|pip3?|pipx|snap)\s+install\b")
SCRIPT_MENTION = re.compile(r"\b((?:scripts|docker-sandbox)/[\w.-]+)")
BATCH_FORMAT = "%(objectname) %(objecttype) %(objectsize) %(rest)"  # rest = "<mode> <path>", as requested


@dataclass(frozen=True)
class TrackedFile:
    executable: bool  # index mode 100755
    content: bytes

    @property
    def text(self) -> str:
        return self.content.decode("utf-8")


def git_export() -> bytes:
    """`git cat-file --batch` of every index entry, each header naming the entry's mode and path.

    docker-sandbox/run-tests.sh writes it on the host and passes it in $VOTYPE_GIT_FILES (the sandbox has
    no git, and a worktree's .git points outside the mount); elsewhere git is asked directly."""
    exported = os.environ.get("VOTYPE_GIT_FILES")
    if exported:
        return Path(exported).read_bytes()
    git = ["git", "-C", str(REPO_ROOT)]
    entries = subprocess.run([*git, "ls-files", "-s", "-z"], capture_output=True, check=True).stdout
    requests = b"".join(re.sub(rb"^(\d+) (\w+) \d\t", rb"\2 \1 ", entry) + b"\n"
                        for entry in entries.split(b"\0") if entry)
    return subprocess.run([*git, "cat-file", f"--batch={BATCH_FORMAT}"], input=requests,
                          capture_output=True, check=True).stdout


def tracked_files() -> dict[str, TrackedFile]:
    """The files in git's index, outside dot-directories such as .beads/, as git stores them: the working
    tree's untracked files and its file permissions (bd makes .beads 0750) do not matter."""
    export, files, at = git_export(), {}, 0
    while at < len(export):
        end = export.index(b"\n", at)
        header = export[at:end].decode()
        assert not header.endswith(" missing"), header
        _object, kind, size, rest = header.split(" ", 3)
        mode, path = rest.split(" ", 1)
        at = end + 1 + int(size) + 1  # the content, then a newline
        if kind == "blob" and not any(part.startswith(".") for part in path.split("/")[:-1]):
            files[path] = TrackedFile(mode == "100755", export[end + 1:end + 1 + int(size)])
    assert files, "no tracked files listed"
    return files


def is_runnable(path: str, file: TrackedFile) -> bool:
    name = PurePosixPath(path)
    return (name.suffix in RUNNABLE_SUFFIXES or name.name in RUNNABLE_NAMES or file.executable
            or file.content.startswith(b"#!"))


def runnable_outside_the_package() -> dict[str, TrackedFile]:
    return {path: file for path, file in tracked_files().items()
            if path.split("/")[0] not in PACKAGE_AND_TESTS and is_runnable(path, file)}


def code_lines(markdown: str) -> list[str]:
    """The lines inside ``` fences, stripped, without comments."""
    lines, inside = [], False
    for line in markdown.splitlines():
        if line.lstrip().startswith("```"):
            inside = not inside
        elif inside:
            command = line.split("#", 1)[0].strip()
            if command:
                lines.append(command)
    return lines


def docs() -> dict[str, str]:
    tracked = tracked_files()
    paths = ["README.md", "GLOSSARY.md", *(path for path in tracked if path.startswith("docs/") and path.endswith(".md"))]
    return {path: tracked[path].text for path in paths}


def section(markdown: str, heading: str) -> str:
    start = markdown.index(f"\n{heading}\n")
    level = heading.split(" ", 1)[0]
    following = re.search(rf"\n#{{1,{len(level)}}} ", markdown[start + 1:])
    return markdown[start:start + 1 + following.start()] if following else markdown[start:]


def test_every_runnable_file_outside_the_package_is_a_known_tool():
    assert sorted(runnable_outside_the_package()) == sorted(TOOLS)


def test_no_tool_runs_sudo():
    """Printing the install command for the user is fine; running a privileged command is not."""
    for name, file in runnable_outside_the_package().items():
        for number, line in enumerate(file.text.splitlines(), 1):
            command = line.strip()
            if re.search(r"\bsudo\b", command) and not command.startswith(("#", "echo ", "printf ", "say ", "die ")):
                raise AssertionError(f"{name}:{number} runs sudo: {command}")


def test_docs_give_sudo_dpkg_i_as_the_only_install_step():
    for name, markdown in docs().items():
        for command in code_lines(markdown):
            assert not command.startswith("sudo ") or INSTALL_STEP.match(command), f"{name}: {command}"
            assert not PACKAGE_MANAGER_INSTALL.search(command), f"{name}: {command}"


def test_docs_mention_no_script_but_the_known_tools():
    for name, markdown in docs().items():
        mentioned = set(SCRIPT_MENTION.findall(markdown))
        assert mentioned <= set(TOOLS), f"{name} mentions {sorted(mentioned - set(TOOLS))}"


def package_architecture() -> str:
    """The Architecture of the Package the build makes, from its control template (packaging/control.in)."""
    control = tracked_files()["packaging/control.in"].text
    return re.search(r"^Architecture: (\S+)$", control, re.MULTILINE).group(1)


def test_readme_install_section_is_the_one_dpkg_command():
    install = section(docs()["README.md"], "### Install and upgrade")

    assert code_lines(install) == [f"sudo dpkg -i votype_<version>_{package_architecture()}.deb"]
