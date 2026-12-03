import base64
import json
from pathlib import Path
import runpy
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest


RUNNER = Path(__file__).resolve().parents[2] / "otelcollector" / "test" / "scenarios" / "run-scenario.py"


def test_private_api_uses_direct_private_endpoint(tmp_path, capsys):
    verify = runpy.run_path(str(RUNNER))["verify_private_api"]
    kubeconfig = tmp_path / "kubeconfig"
    kubeconfig.write_text("clusters:\n- cluster:\n    server: https://cluster.private.azmk8s.io\n")
    host = SimpleNamespace(
        args=SimpleNamespace(evidence=tmp_path),
        receipt={"resourceGroup": "group"},
        kubeconfig=kubeconfig,
        az=Mock(return_value={
            "apiServerAccessProfile": {
                "enablePrivateCluster": True, "enablePrivateClusterPublicFqdn": False,
            },
            "privateFqdn": "cluster.private.azmk8s.io",
        }),
        kube=Mock(return_value="ok"),
    )
    socket = SimpleNamespace(SOCK_STREAM=1, getaddrinfo=Mock(
        return_value=[(2, 1, 6, "", ("10.224.0.5", 443))]))
    with patch.dict(verify.__globals__, {"socket": socket}):
        socket.getaddrinfo.side_effect = OSError("DNS lookup failed")
        with pytest.raises(OSError, match="DNS lookup failed"):
            verify(host, {"clusterName": "cluster"})
        assert "Resolving private AKS API: cluster.private.azmk8s.io" in capsys.readouterr().out
        socket.getaddrinfo.side_effect = None
        verify(host, {"clusterName": "cluster"})
        host.kube.assert_called_once_with("get", "--raw=/readyz", "--request-timeout=10s")
        assert json.loads((tmp_path / "private-api.json").read_text())["addresses"] == ["10.224.0.5"]
        socket.getaddrinfo.return_value = [(2, 1, 6, "", ("8.8.8.8", 443))]
        with pytest.raises(RuntimeError, match="resolve to private"):
            verify(host, {"clusterName": "cluster"})
        socket.getaddrinfo.return_value = [(2, 1, 6, "", ("10.224.0.5", 443))]
        host.kube.return_value = "not ready"
        with pytest.raises(RuntimeError, match="not ready"):
            verify(host, {"clusterName": "cluster"})
        kubeconfig.write_text("clusters:\n- cluster:\n    server: https://other.azmk8s.io\n")
        with pytest.raises(RuntimeError, match="exact kubeconfig"):
            verify(host, {"clusterName": "cluster"})


@pytest.mark.parametrize("features", [["private-api"], ["ampls"]])
def test_provision_requires_existing_fixture_and_lock(tmp_path, features):
    module = runpy.run_path(str(RUNNER))
    args = SimpleNamespace(evidence=tmp_path, run_id="7e43f10d-d0fd-4f69-8e33-77350675c8d7",
                           subscription="subscription")
    host = module["Host"](args, {"id": "proxy", "clusterFeatures": features}, Mock())
    host.persistent_state = Mock(return_value=None)
    host.az = Mock(side_effect=AssertionError("private provisioning must not call Azure"))
    with pytest.raises(RuntimeError, match="requires an existing protected fixture"):
        host.provision({}, "principal", "ServicePrincipal", [])
    host.az.assert_not_called()
    host.receipt = {"resourceGroup": "group"}
    host.assert_owned = Mock()
    host.az = Mock(return_value=[])
    with pytest.raises(RuntimeError, match="deletion protection is missing"):
        host.protect_private_host()
    host.receipt = None
    host.persistent_state.return_value = {"clusterName": "existing"}
    host.az.reset_mock()
    host.protect_private_host = Mock(side_effect=RuntimeError("missing lock"))
    with pytest.raises(RuntimeError, match="missing lock"):
        host.provision({}, "principal", "ServicePrincipal", [])
    host.az.assert_not_called()


def test_private_fixture_accepts_resource_locks_and_rejects_missing_lock(tmp_path):
    module = runpy.run_path(str(RUNNER))
    args = SimpleNamespace(evidence=tmp_path, run_id="run", subscription="subscription")
    host = module["Host"](args, {"id": "proxy", "clusterFeatures": ["private-api", "http-proxy"]}, Mock())
    host.receipt = {"resourceGroup": "group"}
    host.assert_owned = Mock()
    group = "/subscriptions/subscription/resourceGroups/group"
    required = [
        ("clusterId", "Microsoft.ContainerService/managedClusters", "cluster"),
        ("workspaceId", "Microsoft.Monitor/accounts", "workspace"),
        ("dcrId", "Microsoft.Insights/dataCollectionRules", "dcr"),
        ("dceId", "Microsoft.Insights/dataCollectionEndpoints", "dce"),
        ("proxyVmId", "Microsoft.Compute/virtualMachines", "cluster-proxy"),
        ("proxyNatGatewayId", "Microsoft.Network/natGateways", "nat"),
        ("egress", "Microsoft.Network/publicIPAddresses", "cluster-proxy-egress"),
    ]
    outputs = {key: f"{group}/providers/{kind}/{name}" for key, kind, name in required}
    outputs["clusterName"] = "cluster"
    resources = [{"id": outputs[key], "type": kind, "name": name} for key, kind, name in required]
    locks = [
        {"id": resource["id"] + "/providers/Microsoft.Authorization/locks/scenario-retain",
         "name": "scenario-retain", "level": "CanNotDelete"}
        for resource in resources
    ]
    resources += [
        {"id": group + "/providers/Microsoft.Compute/virtualMachines/cluster-runner",
         "type": "Microsoft.Compute/virtualMachines", "name": "cluster-runner"},
        {"id": group + "/providers/Microsoft.Network/virtualNetworks/vnet",
         "type": "Microsoft.Network/virtualNetworks", "name": "vnet"},
    ]
    host.az = Mock(side_effect=RuntimeError("transient lock read"))
    with pytest.raises(RuntimeError, match="transient lock read"):
        host.protect_private_host(outputs)
    host.az = Mock(side_effect=lambda *args, **kwargs: locks if args[:2] == ("lock", "list") else resources)
    protection = host.protect_private_host()
    assert len(protection["locks"]) == 7
    removed = resources.pop(3)
    with pytest.raises(RuntimeError, match="deletion protection"):
        host.protect_private_host(outputs)
    resources.insert(3, removed)
    removed_egress = resources.pop(6)
    with pytest.raises(RuntimeError, match="deletion protection"):
        host.protect_private_host(outputs)
    resources.insert(6, removed_egress)
    locks.pop()
    with pytest.raises(RuntimeError, match="deletion protection"):
        host.protect_private_host(outputs)


def test_standalone_ampls_accepts_resource_locks_without_proxy(tmp_path):
    module = runpy.run_path(str(RUNNER))
    args = SimpleNamespace(evidence=tmp_path, run_id="run", subscription="subscription")
    host = module["Host"](args, {"id": "ampls", "clusterFeatures": ["ampls"]}, Mock())
    host.receipt = {"resourceGroup": "group"}
    host.assert_owned = Mock()
    group = "/subscriptions/subscription/resourceGroups/group/providers/"
    required = [
        ("clusterId", "Microsoft.ContainerService/managedClusters", "cluster"),
        ("workspaceId", "Microsoft.Monitor/accounts", "workspace"),
        ("dcrId", "Microsoft.Insights/dataCollectionRules", "dcr"),
        ("dceId", "Microsoft.Insights/dataCollectionEndpoints", "dce"),
        ("amplsId", "Microsoft.Insights/privateLinkScopes", "ampls"),
        ("monitorPrivateEndpointId", "Microsoft.Network/privateEndpoints", "monitor"),
        ("queryPrivateEndpointId", "Microsoft.Network/privateEndpoints", "query"),
    ]
    outputs = {key: f"{group}{kind}/{name}" for key, kind, name in required}
    outputs["clusterName"] = "cluster"
    outputs["privateDnsZoneNames"] = [f"zone{i}" for i in range(6)]
    resources = [{"id": outputs[key], "type": kind, "name": name} for key, kind, name in required]
    resources += [{"id": f"{group}Microsoft.Network/privateDnsZones/{zone}",
                   "type": "Microsoft.Network/privateDnsZones", "name": zone}
                  for zone in outputs["privateDnsZoneNames"]]
    locks = [{"id": resource["id"] + "/providers/Microsoft.Authorization/locks/scenario-retain",
              "level": "CanNotDelete"} for resource in resources]
    host.az = Mock(side_effect=lambda *args, **kwargs: locks if args[:2] == ("lock", "list") else resources)
    assert len(host.protect_private_host(outputs)["locks"]) == 13


def test_ampls_uses_private_fixture_protection(tmp_path):
    verify = runpy.run_path(str(RUNNER))["verify_ampls"]
    protection = {"level": "CanNotDelete", "locks": ["resource-lock"]}
    host = SimpleNamespace(args=SimpleNamespace(evidence=tmp_path),
                           protect_private_host=Mock(return_value=protection))
    with patch.dict(verify.__globals__, {
        "verify_ampls_control_plane": Mock(return_value={}),
        "verify_ampls_private_dns": Mock(return_value={}),
        "verify_ampls_public_denial": Mock(return_value={}),
    }):
        assert verify(host, {})["deletionProtection"] == protection
    host.protect_private_host.assert_called_once_with({})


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


def test_ampls_public_denial_traces_public_dns_from_private_vnet():
    verify = runpy.run_path(str(RUNNER))["verify_ampls_public_denial"]
    answers = {
        "query.example": "query.example. 300 IN CNAME query-alias.example.\n",
        "query-alias.example": "query-alias.example. 30 IN A 8.8.8.8\n",
        "ingest.example": "ingest.example. 30 IN A 1.1.1.1\n",
    }

    def run(args, **kwargs):
        if args[0] == "dig":
            return answers[args[-2]]
        if args[0] == "az":
            return "query-token"
        assert args[0] == "bash"
        assert kwargs["data"].strip() in {"query-token", "ingestion-token"}
        return "public network access denied\n403"

    host = SimpleNamespace(
        scenario={"clusterFeatures": ["private-api", "ampls"]},
        commands=SimpleNamespace(run=Mock(side_effect=run)),
        kube=Mock(return_value={"data": {"token": base64.b64encode(
            b'{"access_token":"ingestion-token"}').decode()}}),
    )
    proof = {"hosts": {"ingestion": "ingest.example"}, "immutableDcrId": "dcr"}
    result = verify(host, {"queryEndpoint": "https://query.example"}, proof)
    assert result["query"]["attempts"][0]["address"] == "8.8.8.8"
    assert result["ingestion"]["attempts"][0]["address"] == "1.1.1.1"
    answers["query-alias.example"] = "query-alias.example. 30 IN A 10.1.2.3\n"
    with pytest.raises(RuntimeError, match="requires public DNS addresses"):
        verify(host, {"queryEndpoint": "https://query.example"}, proof)
    answers["query-alias.example"] = "query-alias.example. 30 IN CNAME query.example.\n"
    with pytest.raises(RuntimeError, match="cyclic or too long"):
        verify(host, {"queryEndpoint": "https://query.example"}, proof)
