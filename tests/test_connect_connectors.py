"""Tests for orbis.connect.connectors.base -- the contract every connector implements."""
import pytest

from orbis.connect.connectors.aws.connector import AwsConnector
from orbis.connect.connectors.base import Connector
from orbis.connect.connectors.github import GitHubConnector
from orbis.connect.connectors.repository import RepositoryConnector
from orbis.connect.connectors.terraform import TerraformConnector


def test_collect_is_required():
    class Incomplete(Connector):
        pass

    with pytest.raises(TypeError):
        Incomplete()


def test_warnings_default_to_empty_and_are_a_copy():
    class Minimal(Connector):
        def collect(self):
            self._warnings = ["something was skipped"]
            return []

    c = Minimal()
    assert c.warnings == []
    c.collect()
    assert c.warnings == ["something was skipped"]
    c.warnings.append("mutating the copy")
    assert c.warnings == ["something was skipped"]


@pytest.mark.parametrize("cls", [AwsConnector, TerraformConnector, GitHubConnector, RepositoryConnector])
def test_every_connector_implements_the_interface(cls):
    assert issubclass(cls, Connector)
