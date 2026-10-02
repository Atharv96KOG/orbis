"""Connector interface: the contract every Orbis connect source implements."""
from __future__ import annotations

from abc import ABC, abstractmethod

from orbis.connect.models import Observation


class Connector(ABC):
    @abstractmethod
    def collect(self) -> list[Observation]:
        """Return everything this source currently reports, as Observations."""

    @property
    def warnings(self) -> list[str]:
        """Problems from the last collect() that didn't stop it -- e.g. access
        denied for one service, or a file that couldn't be parsed. A connector
        reports them by appending to `self._warnings` during collect()."""
        return list(getattr(self, "_warnings", []))
