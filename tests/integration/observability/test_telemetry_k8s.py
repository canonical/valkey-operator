#!/usr/bin/env python3
# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""K8s observability integration tests for Valkey charm."""

import json
import logging

import jubilant
import pytest
from tenacity import Retrying, stop_after_delay, wait_fixed

from literals import (
    CLIENT_TLS_RELATION_NAME,
    GRAFANA_DASHBOARD_RELATION,
    LOGGING_RELATION,
    METRICS_ENDPOINT_RELATION,
    METRICS_PORT,
    TOPOLOGY_OBSERVER_LOGS_SERVICE,
    Substrate,
)
from tests.integration.helpers import (
    APP_NAME,
    DEPLOY_TIMEOUT_S,
    DEPLOY_TIMEOUT_TLS_S,
    TLS_CHANNEL,
    TLS_NAME,
    are_agents_idle,
    are_apps_active_and_agents_idle,
    leader_unit_name,
)
from tests.integration.observability.helpers import (
    COS_LITE_CHANNELS,
    GRAFANA_APP,
    LOKI_APP,
    NUM_UNITS,
    OTELCOL_CHANNEL,
    OTELCOL_K8S_APP,
    PROMETHEUS_APP,
    assert_redis_up_and_single_primary,
    get_relation_data,
    is_integrated,
    read_metrics,
)

logger = logging.getLogger(__name__)


@pytest.fixture(autouse=True)
def skip_if_not_k8s(substrate: Substrate):
    """Guard all tests in this module to K8s substrate."""
    if substrate != Substrate.K8S:
        pytest.skip("K8s telemetry integration tests are K8s-only")


def test_deploy(ensure_valkey, juju: jubilant.Juju) -> None:
    """Verify Valkey cluster is active with the expected number of units."""
    status = juju.status()
    assert APP_NAME in status.apps
    assert len(status.apps[APP_NAME].units) == NUM_UNITS


def test_topology_observer_log_forwarded_from_leader(ensure_valkey, juju: jubilant.Juju) -> None:
    """Only the leader, which runs the observer, forwards the observer log."""
    leader = leader_unit_name(juju)
    for unit in juju.status().apps[APP_NAME].units:
        # the charm container reaches the workload Pebble through its socket
        services = juju.ssh(
            unit,
            "PEBBLE_SOCKET=/charm/containers/valkey/pebble.socket "
            f"/charm/bin/pebble services {TOPOLOGY_OBSERVER_LOGS_SERVICE}",
        )
        expected = "active" if unit == leader else "inactive"
        assert f" {expected} " in services, f"{unit}: {services}"


def test_metrics_exporter_without_tls(ensure_valkey, juju: jubilant.Juju) -> None:
    """Verify metrics exporter functions and reports redis_up 1 before TLS is enabled."""
    if is_integrated(juju, APP_NAME, CLIENT_TLS_RELATION_NAME, TLS_NAME):
        logger.info("Removing TLS relation to test without TLS")
        juju.remove_relation(f"{APP_NAME}:{CLIENT_TLS_RELATION_NAME}", TLS_NAME)
        juju.wait(
            lambda s: are_apps_active_and_agents_idle(s, APP_NAME, idle_period=30),
            timeout=DEPLOY_TIMEOUT_TLS_S,
            delay=10,
            successes=3,
        )

    logger.info("Testing metrics exporter without TLS")
    status = juju.status()
    units = list(status.apps[APP_NAME].units.keys())
    assert len(units) == NUM_UNITS

    metrics_by_unit = {u: read_metrics(juju, u) for u in units}
    assert_redis_up_and_single_primary(metrics_by_unit)
    logger.info("Confirmed redis_up 1 and exactly 1 primary across cluster without TLS")


def test_metrics_exporter_with_tls(ensure_valkey, juju: jubilant.Juju) -> None:
    """Verify metrics exporter continues to report redis_up 1 after TLS is enabled."""
    status = juju.status()
    if TLS_NAME not in status.apps:
        logger.info("Deploying TLS provider: %s", TLS_NAME)
        juju.deploy(TLS_NAME, channel=TLS_CHANNEL)

    if not is_integrated(juju, APP_NAME, CLIENT_TLS_RELATION_NAME, TLS_NAME):
        logger.info("Integrating %s:%s with %s", APP_NAME, CLIENT_TLS_RELATION_NAME, TLS_NAME)
        juju.integrate(f"{APP_NAME}:{CLIENT_TLS_RELATION_NAME}", TLS_NAME)
        juju.wait(
            lambda s: are_apps_active_and_agents_idle(s, APP_NAME, TLS_NAME, idle_period=30),
            timeout=DEPLOY_TIMEOUT_TLS_S,
            delay=10,
            successes=3,
        )

    logger.info("Testing metrics exporter with TLS enabled")
    status = juju.status()
    units = list(status.apps[APP_NAME].units.keys())
    assert len(units) == NUM_UNITS

    metrics_by_unit = {u: read_metrics(juju, u) for u in units}
    assert_redis_up_and_single_primary(metrics_by_unit)
    logger.info("Confirmed exporter TLS integration operational across all %s units", NUM_UNITS)


def test_k8s_otelcol_integration(ensure_valkey, juju: jubilant.Juju) -> None:  # noqa: C901
    """Deploy OpenTelemetry Collector and verify K8s telemetry relations and databags."""
    logger.info("Deploying OpenTelemetry Collector for K8s COS testing")
    status = juju.status()

    if OTELCOL_K8S_APP not in status.apps:
        juju.deploy(
            "opentelemetry-collector-k8s",
            app=OTELCOL_K8S_APP,
            channel=OTELCOL_CHANNEL,
            trust=True,
        )
        juju.wait(
            lambda s: are_apps_active_and_agents_idle(s, OTELCOL_K8S_APP, idle_period=30),
            timeout=DEPLOY_TIMEOUT_TLS_S,
            delay=10,
            successes=3,
        )

    needs_wait = False
    if not is_integrated(juju, APP_NAME, METRICS_ENDPOINT_RELATION, OTELCOL_K8S_APP):
        logger.info(
            "Integrating %s:%s with %s", APP_NAME, METRICS_ENDPOINT_RELATION, OTELCOL_K8S_APP
        )
        juju.integrate(
            f"{APP_NAME}:{METRICS_ENDPOINT_RELATION}", f"{OTELCOL_K8S_APP}:metrics-endpoint"
        )
        needs_wait = True

    if not is_integrated(juju, APP_NAME, GRAFANA_DASHBOARD_RELATION, OTELCOL_K8S_APP):
        logger.info(
            "Integrating %s:%s with %s", APP_NAME, GRAFANA_DASHBOARD_RELATION, OTELCOL_K8S_APP
        )
        juju.integrate(
            f"{APP_NAME}:{GRAFANA_DASHBOARD_RELATION}",
            f"{OTELCOL_K8S_APP}:grafana-dashboards-consumer",
        )
        needs_wait = True

    if not is_integrated(juju, APP_NAME, LOGGING_RELATION, OTELCOL_K8S_APP):
        logger.info("Integrating %s:%s with %s", APP_NAME, LOGGING_RELATION, OTELCOL_K8S_APP)
        juju.integrate(f"{APP_NAME}:{LOGGING_RELATION}", f"{OTELCOL_K8S_APP}:receive-loki-logs")
        needs_wait = True

    if needs_wait:
        logger.info("Waiting for applications to settle after K8s COS integration")
        # otelcol-k8s is in BlockedStatus until related to a backend, so wait for active Valkey and idle agents.
        juju.wait(
            lambda s: (
                s.apps[APP_NAME].app_status.current == "active"
                and are_agents_idle(s, APP_NAME, OTELCOL_K8S_APP, idle_period=30)
            ),
            timeout=DEPLOY_TIMEOUT_S,
            delay=10,
            successes=3,
        )

    if juju.version().major == 4:
        # Juju 4: `show-unit` relation application-data now uses the local side (was remote in 3.6)
        unit = next(iter(juju.status().get_units(APP_NAME)))
        metrics_endpoint = "metrics-endpoint"
        grafana_endpoint = "grafana-dashboard"
        logs_endpoint = "logging"
    else:
        unit = f"{OTELCOL_K8S_APP}/0"
        metrics_endpoint = "metrics-endpoint"
        grafana_endpoint = "grafana-dashboards-consumer"
        logs_endpoint = "receive-loki-logs"

    # 1. Verify metrics-endpoint relation data
    logger.info("Verifying metrics-endpoint relation data on %s", unit)
    for attempt in Retrying(stop=stop_after_delay(180), wait=wait_fixed(5)):
        with attempt:
            metrics_rel = get_relation_data(juju, unit, metrics_endpoint)
            assert metrics_rel, f"No relation info found for {metrics_endpoint} on {unit}"
            app_data = metrics_rel.get("application-data") or {}
            assert "scrape_jobs" in app_data, f"Missing 'scrape_jobs' in {app_data}"
            assert f":{METRICS_PORT}" in app_data["scrape_jobs"], (
                f"Scrape target port {METRICS_PORT} not found in scrape_jobs"
            )
            assert "alert_rules" in app_data, f"Missing 'alert_rules' in {app_data}"
            assert "ValkeyDown" in app_data["alert_rules"], "ValkeyDown not found in alert_rules"
            assert "ValkeyMissingPrimary" in app_data["alert_rules"], (
                "ValkeyMissingPrimary not found in alert_rules"
            )
    logger.info("Confirmed scrape_jobs and alert rules delivered via metrics-endpoint")

    # 2. Verify grafana-dashboard relation data
    logger.info("Verifying grafana-dashboard relation data on %s", unit)
    for attempt in Retrying(stop=stop_after_delay(120), wait=wait_fixed(5)):
        with attempt:
            dashboard_rel = get_relation_data(juju, unit, grafana_endpoint)
            assert dashboard_rel, f"No relation info found for {grafana_endpoint} on {unit}"
            dash_app_data = dashboard_rel.get("application-data") or {}
            assert "dashboards" in dash_app_data, f"Missing 'dashboards' in {dash_app_data}"
            assert len(dash_app_data["dashboards"]) > 0, "No dashboards sent in relation data"
    logger.info("Confirmed Grafana dashboards delivered via grafana-dashboard")

    # 3. Verify logging relation
    logger.info("Verifying logging relation on %s", unit)
    for attempt in Retrying(stop=stop_after_delay(120), wait=wait_fixed(5)):
        with attempt:
            logging_rel = get_relation_data(juju, unit, logs_endpoint)
            assert logging_rel, f"No relation info found for {logs_endpoint} on {unit}"
            log_app_data = logging_rel.get("application-data") or {}
            assert "alert_rules" in log_app_data, f"Missing 'alert_rules' in {log_app_data}"
            assert "ValkeySentinelFailoverAborted" in log_app_data["alert_rules"], (
                "ValkeySentinelFailoverAborted not found in alert_rules"
            )
    logger.info("Confirmed log alert rules delivered via receive-loki-logs")

    for unit_name in juju.status().apps[APP_NAME].units:
        metrics_out = read_metrics(juju, unit_name)
        assert "redis_up" in metrics_out


def test_k8s_cos_lite_full_stack(ensure_valkey, juju: jubilant.Juju, arch: str) -> None:
    """Deploy COS Lite core charms (Prometheus, Grafana, Loki) and test live telemetry ingestion."""
    if arch == "arm64":
        pytest.skip(
            "COS Lite charms (prometheus-k8s, grafana-k8s, loki-k8s) are not available for arm64"
        )

    logger.info("Deploying core COS Lite applications (Prometheus, Grafana, Loki)")
    status = juju.status()

    # 1. Deploy Prometheus, Grafana, and Loki if not already present
    for app, charm in [
        (PROMETHEUS_APP, "prometheus-k8s"),
        (GRAFANA_APP, "grafana-k8s"),
        (LOKI_APP, "loki-k8s"),
    ]:
        if app not in status.apps:
            logger.info("Deploying %s (%s)", app, charm)
            juju.deploy(charm, app=app, channel=COS_LITE_CHANNELS[app], trust=True)

    # 2. Integrate with Valkey
    needs_wait = False
    if not is_integrated(juju, APP_NAME, METRICS_ENDPOINT_RELATION, PROMETHEUS_APP):
        logger.info(
            "Integrating %s:%s with %s", APP_NAME, METRICS_ENDPOINT_RELATION, PROMETHEUS_APP
        )
        juju.integrate(
            f"{APP_NAME}:{METRICS_ENDPOINT_RELATION}", f"{PROMETHEUS_APP}:metrics-endpoint"
        )
        needs_wait = True

    if not is_integrated(juju, APP_NAME, GRAFANA_DASHBOARD_RELATION, GRAFANA_APP):
        logger.info("Integrating %s:%s with %s", APP_NAME, GRAFANA_DASHBOARD_RELATION, GRAFANA_APP)
        juju.integrate(
            f"{APP_NAME}:{GRAFANA_DASHBOARD_RELATION}", f"{GRAFANA_APP}:grafana-dashboard"
        )
        needs_wait = True

    if not is_integrated(juju, APP_NAME, LOGGING_RELATION, LOKI_APP):
        logger.info("Integrating %s:%s with %s", APP_NAME, LOGGING_RELATION, LOKI_APP)
        juju.integrate(f"{APP_NAME}:{LOGGING_RELATION}", f"{LOKI_APP}:logging")
        needs_wait = True

    # 3. Connect Prometheus and Loki as datasources for Grafana
    if not is_integrated(juju, PROMETHEUS_APP, "grafana-source", GRAFANA_APP):
        logger.info("Integrating %s:grafana-source with %s", PROMETHEUS_APP, GRAFANA_APP)
        juju.integrate(f"{PROMETHEUS_APP}:grafana-source", f"{GRAFANA_APP}:grafana-source")
        needs_wait = True

    if not is_integrated(juju, LOKI_APP, "grafana-source", GRAFANA_APP):
        logger.info("Integrating %s:grafana-source with %s", LOKI_APP, GRAFANA_APP)
        juju.integrate(f"{LOKI_APP}:grafana-source", f"{GRAFANA_APP}:grafana-source")
        needs_wait = True

    if needs_wait:
        logger.info("Waiting for COS Lite and Valkey to become active and idle")
        juju.wait(
            lambda s: are_apps_active_and_agents_idle(
                s, APP_NAME, PROMETHEUS_APP, GRAFANA_APP, LOKI_APP, idle_period=30
            ),
            timeout=DEPLOY_TIMEOUT_S,
            delay=10,
            successes=3,
        )

    status = juju.status()
    prom_ip = status.apps[PROMETHEUS_APP].units[f"{PROMETHEUS_APP}/0"].address
    grafana_ip = status.apps[GRAFANA_APP].units[f"{GRAFANA_APP}/0"].address
    loki_ip = status.apps[LOKI_APP].units[f"{LOKI_APP}/0"].address
    probe_unit = list(status.apps[APP_NAME].units.keys())[0]

    # 4. Verify Prometheus live scrape via PromQL API
    logger.info("Querying Prometheus PromQL API for redis_up metric")
    prom_query_cmd = f"curl -sf 'http://{prom_ip}:9090/api/v1/query?query=redis_up'"
    prom_res = json.loads(juju.ssh(target=probe_unit, command=prom_query_cmd))
    assert prom_res.get("status") == "success", f"PromQL query failed: {prom_res}"
    results = prom_res["data"]["result"]
    assert len(results) == NUM_UNITS, (
        f"Expected {NUM_UNITS} scrape targets in Prometheus, got {len(results)}"
    )
    assert all(r["value"][1] == "1" for r in results), (
        f"Expected all targets redis_up=1, got {results}"
    )

    # 5. Verify Prometheus alert rules loaded
    logger.info("Querying Prometheus Rules API for Valkey alert rules")
    prom_rules_cmd = f"curl -sf 'http://{prom_ip}:9090/api/v1/rules'"
    rules_res = json.loads(juju.ssh(target=probe_unit, command=prom_rules_cmd))
    assert rules_res.get("status") == "success", f"Rules query failed: {rules_res}"
    groups = rules_res["data"]["groups"]
    rule_names = [
        r.get("name")
        for g in groups
        if "valkey" in g.get("name", "").lower()
        for r in g.get("rules", [])
    ]
    assert "ValkeyDown" in rule_names, f"ValkeyDown alert not in Prometheus rules: {rule_names}"
    assert "ValkeyMissingPrimary" in rule_names, (
        f"ValkeyMissingPrimary alert not in Prometheus rules: {rule_names}"
    )
    logger.info("Confirmed Prometheus is actively evaluating Valkey alert rules")

    # 6. Verify Grafana registered the Valkey dashboard
    logger.info("Querying Grafana Search API for Valkey dashboard")
    action = juju.run(f"{GRAFANA_APP}/0", "get-admin-password")
    admin_password = action.results["admin-password"]
    grafana_cmd = (
        f"curl -sf -u admin:{admin_password} 'http://{grafana_ip}:3000/api/search?query=valkey'"
    )
    grafana_res = json.loads(juju.ssh(target=probe_unit, command=grafana_cmd))
    assert any("valkey" in d.get("title", "").lower() for d in grafana_res), (
        f"Valkey dashboard not found in Grafana search results: {grafana_res}"
    )
    logger.info("Confirmed Grafana dashboard registered and accessible")

    # 7. Verify Loki received logs
    logger.info("Querying Loki LogQL API for Valkey logs")
    loki_cmd = (
        f"curl -sf 'http://{loki_ip}:3100/loki/api/v1/query_range?query=%7Bjob%3D~%22.%2B%22%7D'"
    )
    loki_res = json.loads(juju.ssh(target=probe_unit, command=loki_cmd))
    assert loki_res.get("status") == "success", f"Loki query failed: {loki_res}"
    assert len(loki_res["data"]["result"]) > 0, "No log streams found in Loki"
    logger.info("COS Lite full integration verified successfully")
