from pathlib import Path
import runpy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest


RUNNER = Path(__file__).resolve().parents[2] / "otelcollector" / "test" / "scenarios" / "run-scenario.py"


@pytest.mark.parametrize("features", [["private-api"], ["ampls"], ["secrets-watch-enforcement"]])
def test_provision_refuses_to_recreate_retained_fixture(tmp_path, features):
    module = runpy.run_path(str(RUNNER))
    args = SimpleNamespace(evidence=tmp_path, run_id="7e43f10d-d0fd-4f69-8e33-77350675c8d7",
                           subscription="subscription")
    host = module["Host"](args, {"id": "proxy", "clusterFeatures": features}, Mock())
    host.persistent_state = Mock(return_value=None)
    host.az = Mock(side_effect=AssertionError("private provisioning must not call Azure"))
    with pytest.raises(RuntimeError, match="refusing to recreate"):
        host.provision({})
    host.az.assert_not_called()


def test_unsettled_workflow_retains_recovery_kubeconfig(tmp_path):
    module = runpy.run_path(str(RUNNER))
    args = SimpleNamespace(evidence=tmp_path, run_id="7e43f10d-d0fd-4f69-8e33-77350675c8d7",
                           subscription="subscription")
    host = module["Host"](args, {"id": "proxy", "clusterFeatures": ["private-api"]}, Mock())
    host.receipt = {"subscription": "subscription", "resourceGroup": "group"}
    host.az = Mock(return_value="false")
    host.kubeconfig.write_text("recovery kubeconfig")
    host.workflow_unsettled = True
    host.retain()
    assert host.kubeconfig.exists()
    host.workflow_unsettled = False
    host.retain()
    assert not host.kubeconfig.exists()