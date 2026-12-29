#!/usr/bin/env python3
# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""A started unit whose Valkey and Sentinel stopped, e.g. after a workload container restart.

The container restart drops the Pebble layer, so nothing starts the services again on its own.
`update-status` and `pebble-ready` queue a restart, and the restart callback re-applies the layer
and the config before it health-checks the services.
"""

from contextlib import ExitStack
from unittest.mock import MagicMock, patch

import pytest
from charmlibs.rollingops import OperationResult
from ops import testing

from common.exceptions import ValkeyWorkloadCommandError
from src.charm import ValkeyCharm
from src.literals import (
    PEER_RELATION,
    RESTART_OPERATION_ID,
    ROLLINGOPS_PEER_RELATION,
    STATUS_PEERS_RELATION,
    StartState,
)

CONTAINER = "valkey"


def _state(unit_data=None, app_data=None):
    relations = {
        testing.PeerRelation(
            id=1,
            endpoint=PEER_RELATION,
            local_unit_data={"start-state": StartState.STARTED.value} | (unit_data or {}),
            local_app_data=app_data or {},
        ),
        testing.PeerRelation(id=2, endpoint=ROLLINGOPS_PEER_RELATION),
        testing.PeerRelation(id=3, endpoint=STATUS_PEERS_RELATION),
    }
    return testing.State(
        leader=True,
        relations=relations,
        containers={testing.Container(name=CONTAINER, can_connect=True)},
    )


def _run(event_name, state, alive):
    ctx = testing.Context(ValkeyCharm, app_trusted=True)
    event = (
        ctx.on.pebble_ready(state.get_container(CONTAINER))
        if event_name == "pebble_ready"
        else ctx.on.update_status()
    )
    with ExitStack() as stack:
        stack.enter_context(patch("workload_k8s.ValkeyK8sWorkload.alive", return_value=alive))
        stack.enter_context(
            patch("managers.tls.TLSManager.will_certificate_expire", return_value=False)
        )
        stack.enter_context(
            patch("common.client.SentinelClient.primary", return_value={"quorum": "1"})
        )
        stack.enter_context(patch("src.charm.ValkeyCharm.reconcile_persistence"))
        stack.enter_context(patch("managers.metrics.MetricsManager.reconcile"))
        stack.enter_context(
            patch(
                "managers.cluster.ClusterManager.run_id",
                side_effect=ValkeyWorkloadCommandError("down"),
            )
        )
        return ctx.run(event, state)


def _restart_requests(mock_request_async_lock):
    return [
        call
        for call in mock_request_async_lock.call_args_list
        if call.args and call.args[0] == RESTART_OPERATION_ID
    ]


@pytest.mark.parametrize("event_name", ["update_status", "pebble_ready"])
def test_a_stopped_workload_queues_a_restart_and_reports_valkey_unhealthy(
    event_name, mock_request_async_lock
):
    state_out = _run(event_name, _state(), alive=False)

    assert len(_restart_requests(mock_request_async_lock)) == 1
    unit_data = state_out.get_relation(1).local_unit_data
    assert unit_data["is-valkey-healthy"].lower() == "false"
    assert state_out.unit_status.name == "maintenance"
    assert state_out.unit_status.message == "Valkey unhealthy"


@pytest.mark.parametrize("event_name", ["update_status", "pebble_ready"])
def test_a_running_workload_queues_no_restart(event_name, mock_request_async_lock):
    _run(event_name, _state(), alive=True)

    assert not _restart_requests(mock_request_async_lock)


def test_a_restart_already_queued_is_not_queued_again(mock_request_async_lock):
    _run("update_status", _state(unit_data={"restart-run-id": "down"}), alive=False)

    assert not _restart_requests(mock_request_async_lock)


@pytest.mark.parametrize(
    "unit_data,app_data",
    [
        pytest.param({"start-state": StartState.NOT_STARTED.value}, {}, id="not started"),
        pytest.param({"backup-id": "b1"}, {}, id="backup in progress"),
        pytest.param({}, {"restore-id": "r1"}, id="restore in progress"),
    ],
)
def test_no_restart_is_queued_while_the_unit_must_not_run_one(
    unit_data, app_data, mock_request_async_lock
):
    _run("update_status", _state(unit_data=unit_data, app_data=app_data), alive=False)

    assert not _restart_requests(mock_request_async_lock)


def test_the_restart_callback_starts_a_stopped_workload_from_its_config():
    ctx = testing.Context(ValkeyCharm, app_trusted=True)
    with (
        ctx(ctx.on.update_status(), _state()) as manager,
        patch("workload_k8s.ValkeyK8sWorkload.alive", return_value=False),
        patch("workload_k8s.ValkeyK8sWorkload.start") as start,
        patch("managers.auth.AuthManager.configure_auth") as configure_auth,
        patch("managers.config.ConfigManager.configure_services") as configure_services,
        patch("managers.metrics.MetricsManager.reconcile"),
        patch("managers.cluster.ClusterManager.reconcile_min_replicas_to_write"),
        patch("managers.sentinel.SentinelManager.set_pod_labels"),
        patch("managers.cluster.ClusterManager.is_back_in_sync", return_value=True),
        patch("managers.sentinel.SentinelManager.is_healthy", return_value=True),
        patch("core.models.ValkeyServer.update") as update,
    ):
        charm = manager.charm
        charm.workload.restart = MagicMock()

        assert charm.base_events.restart_workload() == OperationResult.RELEASE

        configure_auth.assert_called_once()
        # a single unit is its own primary
        configure_services.assert_called_once_with(charm.state.advertised_address)
        start.assert_called_once_with()
        # the services are started from the re-applied layer, not restarted one by one
        charm.workload.restart.assert_not_called()
        update.assert_any_call({"is_valkey_healthy": True})
        update.assert_any_call({"is_sentinel_healthy": True})
