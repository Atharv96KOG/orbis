"""
Isolated scan workspaces. Each scan gets a fresh private directory (mode 0700),
removed when it ends. Source arrives by a shallow git fetch, and nothing in it
is executed.

git (read-only: git ls-remote and git fetch are the only commands that reach a remote)
  - one commit, fetched shallow
  - no hooks, no filters (LFS is skipped), no submodules
  - symlinks checked out as plain files
  - https only (file:// only when a test allows it)
  - no user or system git config
  - the token passed through the environment as an Authorization header,
    never in the URL, argv or .git/config
  - .git removed after checkout

zip (a stored snapshot, unpacked again to replay a correction)
  - no entry may escape the directory (absolute paths, .., drive letters)
  - symlinks, special files and encrypted entries are refused
  - at most MAX_FILES entries and MAX_UNPACKED_BYTES, counted while
    extracting rather than trusted from the headers

snapshot() zips what was scanned, deterministically (sorted, fixed
timestamps). Its SHA-256 is the content hash a run records, and the archive
is what a correction's test case replays. In dotenv files it blanks the value
of every key, token, secret and password variable, so stored snapshots never
hold live credentials. Detection only needs the variable names.
"""
from __future__ import annotations

import base64
import hashlib
import io
import os
import re
import shutil
import stat
import subprocess
import tempfile
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path, PurePosixPath

from orbis.connect import secrets as secret_registry
from orbis.detect.config import SECRET_NAME
from orbis.detect.files import list_files

MAX_ARCHIVE_BYTES = 200 * 1024 * 1024
MAX_UNPACKED_BYTES = 1024 * 1024 * 1024
MAX_FILES = 100_000
GIT_TIMEOUT = 600


class SourceError(ValueError):
    pass


def _redact(text: str) -> str:
    for value in secret_registry.known():
        text = text.replace(value, "[redacted]")
    return text


@contextmanager
def workspace(root: str | None = None) -> Iterator[Path]:
    path = Path(tempfile.mkdtemp(prefix="orbis-scan-", dir=root))
    os.chmod(path, 0o700)
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


# --- git ----------------------------------------------------------------------------

def _git_env(home: Path, token: str | None, username: str, allow_file: bool) -> dict[str, str]:
    """The environment every git command runs in: no user or system config, no prompts, no hooks, https only,
    and the token (if any) as an Authorization header."""
    config = [
        ("core.hooksPath", os.devnull), ("core.symlinks", "false"), ("core.fsmonitor", "false"),
        ("protocol.allow", "never"), ("protocol.https.allow", "always"), ("submodule.recurse", "false"),
        ("filter.lfs.smudge", ""), ("filter.lfs.process", ""), ("filter.lfs.required", "false"),
        ("credential.helper", ""), ("advice.detachedHead", "false"), ("init.defaultBranch", "main"),
    ]
    if allow_file:
        config.append(("protocol.file.allow", "always"))
    if token:
        basic = base64.b64encode(f"{username}:{token}".encode()).decode()
        config.append(("http.extraHeader", f"Authorization: Basic {basic}"))
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(home), "LANG": "C",
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0",
           "GIT_LFS_SKIP_SMUDGE": "1", "GIT_CONFIG_COUNT": str(len(config))}
    for i, (key, value) in enumerate(config):
        env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"] = key, value
    return env


def _check_url(url: str, allow_file: bool) -> None:
    if not url.startswith("https://") and not (allow_file and url.startswith("file://")):
        raise SourceError(f"only https:// repositories can be fetched, not {url.split(':', 1)[0]}://")


def _git(cwd: Path, env: dict[str, str], *args: str) -> str:
    done = subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True, timeout=GIT_TIMEOUT,
                          check=False)
    if done.returncode != 0:
        raise SourceError(f"git {args[0]} failed: {_redact(done.stderr.strip())[-400:]}")
    return done.stdout.strip()


def git_fetch(dest: Path, url: str, ref: str, *, token: str | None = None, username: str = "x-access-token",
              allow_file: bool = False) -> str:
    """Check out `ref` (a commit SHA or a branch) of `url` into `dest`; return the commit SHA."""
    _check_url(url, allow_file)
    dest.mkdir(parents=True)
    home = dest.parent / ".git-home"
    home.mkdir(exist_ok=True)
    env = _git_env(home, token, username, allow_file)
    _git(dest, env, "init", "-q")
    _git(dest, env, "fetch", "--depth=1", "--no-tags", "--no-recurse-submodules", "--quiet", url, ref)
    _git(dest, env, "checkout", "-q", "--no-recurse-submodules", "FETCH_HEAD")
    commit = _git(dest, env, "rev-parse", "HEAD")
    shutil.rmtree(dest / ".git")
    return commit


def git_head(url: str, branch: str | None = None, *, token: str | None = None, username: str = "x-access-token",
             allow_file: bool = False) -> tuple[str, str]:
    """(branch, its head commit) on the remote, without fetching anything: `branch`, or the default branch."""
    _check_url(url, allow_file)
    with workspace() as home:
        env = _git_env(home, token, username, allow_file)
        if branch:
            out = _git(home, env, "ls-remote", "--heads", url, f"refs/heads/{branch}")
        else:
            out = _git(home, env, "ls-remote", "--symref", url, "HEAD")
    lines = out.splitlines()
    if not branch:
        symref = next((line for line in lines if line.startswith("ref: ")), "")
        branch = symref.removeprefix("ref: ").split("\t", 1)[0].removeprefix("refs/heads/") or None
    sha = next((line.split("\t", 1)[0] for line in lines if not line.startswith("ref: ") and "\t" in line), "")
    if not branch or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", sha):
        raise SourceError(f"{_redact(url)} has no branch {branch!r}" if branch else
                          f"{_redact(url)} has no default branch (is the repository empty?)")
    return branch, sha


# --- zip ----------------------------------------------------------------------------

def _entries(data: bytes) -> tuple[zipfile.ZipFile, list[zipfile.ZipInfo]]:
    if len(data) > MAX_ARCHIVE_BYTES:
        raise SourceError(f"the archive is over {MAX_ARCHIVE_BYTES // (1024 * 1024)} MB")
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise SourceError("not a zip archive") from None
    infos = archive.infolist()
    if len(infos) > MAX_FILES:
        raise SourceError(f"the archive has more than {MAX_FILES} entries")
    total = 0
    for info in infos:
        name = info.filename
        kind = stat.S_IFMT(info.external_attr >> 16)
        if kind == stat.S_IFLNK:
            raise SourceError(f"{name}: symlinks aren't allowed in an upload")
        if kind not in (0, stat.S_IFREG, stat.S_IFDIR):
            raise SourceError(f"{name}: only regular files and directories are allowed")
        if info.flag_bits & 0x1:
            raise SourceError(f"{name}: encrypted entries aren't supported")
        parts = PurePosixPath(name.replace("\\", "/")).parts
        if name.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", name) or ".." in parts:
            raise SourceError(f"{name}: the path leaves the archive")
        total += info.file_size
    if total > MAX_UNPACKED_BYTES:
        raise SourceError(f"the archive unpacks to more than {MAX_UNPACKED_BYTES // (1024 * 1024)} MB")
    return archive, infos


def extract_zip(data: bytes, dest: Path) -> None:
    """Unpack into `dest`."""
    archive, infos = _entries(data)
    dest.mkdir(parents=True, exist_ok=True)
    root = dest.resolve()
    written = 0
    for info in infos:
        if info.is_dir():
            continue
        rel = info.filename.replace("\\", "/")
        target = (root / rel).resolve()
        if root not in target.parents:
            raise SourceError(f"{info.filename}: the path leaves the archive")
        target.parent.mkdir(parents=True, exist_ok=True)
        with archive.open(info) as source, open(target, "xb") as out:
            while chunk := source.read(1 << 20):
                written += len(chunk)
                if written > MAX_UNPACKED_BYTES:
                    raise SourceError(f"the archive unpacks to more than {MAX_UNPACKED_BYTES // (1024 * 1024)} MB")
                out.write(chunk)


# --- snapshot -----------------------------------------------------------------------

_DOTENV_LINE = re.compile(r"^(\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*)(.*)$")


def _blank_secrets(text: str) -> str:
    """A dotenv file with the values of secret-named variables removed."""
    lines = []
    for line in text.splitlines(keepends=True):
        m = _DOTENV_LINE.match(line.rstrip("\r\n"))
        if m and SECRET_NAME.search(m.group(2)) and m.group(3).strip():
            line = f"{m.group(1)}\n"
        lines.append(line)
    return "".join(lines)


def snapshot(root: Path) -> tuple[bytes, str]:
    """A deterministic zip of the files the detectors read, and its SHA-256."""
    files = list_files(root)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for rel in files.paths:
            info = zipfile.ZipInfo(rel, date_time=(1980, 1, 1, 0, 0, 0))
            info.external_attr = 0o644 << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            data = (files.root / rel).read_bytes()
            name = rel.rsplit("/", 1)[-1]
            if name.startswith(".env") or name.endswith(".env"):
                data = _blank_secrets(data.decode("utf-8", errors="replace")).encode()
            archive.writestr(info, data)
    data = buffer.getvalue()
    return data, hashlib.sha256(data).hexdigest()


def snapshot_files(data: bytes) -> list[str]:
    return [i.filename for i in zipfile.ZipFile(io.BytesIO(data)).infolist() if not i.is_dir()]


def snapshot_text(data: bytes, rel: str) -> str | None:
    try:
        return zipfile.ZipFile(io.BytesIO(data)).read(rel).decode("utf-8", errors="replace")
    except KeyError:
        return None
