"""
Which service a file belongs to: the nearest directory, at or above it, that
holds a service marker (a Dockerfile, a package manifest, a Helm chart, or
Terraform). Its path relative to the root names the service; the root itself
is named after the repository.

A workspace that holds several repositories, one per top-level directory,
passes them as `roots`: each is a service boundary of its own, named after
its directory, so a file is never attributed to another repository.
"""
from __future__ import annotations

from collections.abc import Iterable

from orbis.detect.files import RepoFiles

MARKERS = {"Dockerfile", "package.json", "pyproject.toml", "setup.py", "requirements.txt", "go.mod", "pom.xml",
           "build.gradle", "build.gradle.kts", "Chart.yaml"}


class Services:
    def __init__(self, files: RepoFiles, repo_name: str, roots: Iterable[str] = ()):
        self.repo_name = repo_name
        self.dirs = {p.rsplit("/", 1)[0] if "/" in p else "" for p in files.paths
                     if p.rsplit("/", 1)[-1] in MARKERS or p.endswith(".tf")} | set(roots)

    def of(self, rel: str) -> str:
        directory = rel.rsplit("/", 1)[0] if "/" in rel else ""
        while True:
            if directory in self.dirs:
                return directory or self.repo_name
            if not directory:
                return self.repo_name
            directory = directory.rsplit("/", 1)[0] if "/" in directory else ""
