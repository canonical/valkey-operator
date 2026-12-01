#!/usr/bin/env python3
# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.
import logging
from pathlib import Path

import jubilant
import pytest

from tests.smoke.helpers import (
    DEPLOY_TIMEOUT,
    TEST_KEY,
    TEST_VALUE,
    TLS_CA_FILE,
    TLS_CERT_FILE,
    TLS_KEY_FILE,
    VALKEY_ADMIN_USER,
    download_client_certificate_from_unit,
    exec_valkey_cli,
    existing_app,
    get_cluster_addresses,
    get_password,
    get_primary,
    tls_enabled,
)

logger = logging.getLogger(__name__)


@pytest.fixture
def juju():
    # use the existing, current model
    juju = jubilant.Juju()
    juju.wait_timeout = 1000
    yield juju


def test_deployment_active(juju: jubilant.Juju) -> None:
    """Check the deployment status and health."""
    assert juju.status(), "No active Juju model found"

    app = existing_app(juju, charm_name="valkey")
    assert app, "No deployment for Valkey found"

    juju.wait(
        lambda status: jubilant.all_active(status, app) and jubilant.all_agents_idle(status, app),
        timeout=DEPLOY_TIMEOUT,
        delay=5,
        successes=3,
    )


def test_admin_user_access(juju: jubilant.Juju) -> None:
    """Ensure connectivity for the admin user."""
    app = existing_app(juju, charm_name="valkey")
    addresses = get_cluster_addresses(juju, app)
    tls = tls_enabled(juju)

    if tls:
        download_client_certificate_from_unit(juju, app)

    password = get_password(juju, app, VALKEY_ADMIN_USER)
    for address in addresses:
        logger.info("Ensure connectivity to %s", address)
        assert (
            "PONG" in exec_valkey_cli(address, VALKEY_ADMIN_USER, password, "ping", tls).stdout
        ), "Failed to connect to Valkey"


def test_client_user_access(juju: jubilant.Juju) -> None:
    """Ensure that a client user can access the cluster."""
    app = existing_app(juju, charm_name="valkey")

    if not (
        data_integrator := existing_app(juju, charm_name="data-integrator")
    ) or not juju.status().apps[app].relations.get("valkey-client"):
        pytest.skip("No relation with Data Integrator found, skipping client user tests")

    client_unit = next(iter(juju.status().get_units(data_integrator)))
    logger.info("Get client credentials")
    get_credentials_action = juju.run(client_unit, "get-credentials")
    username = get_credentials_action.results["valkey"]["username"]
    password = get_credentials_action.results["valkey"]["password"]

    addresses = get_cluster_addresses(juju, app)
    tls = tls_enabled(juju)
    for address in addresses:
        logger.info("Ensure connectivity to %s", address)
        assert "PONG" in exec_valkey_cli(address, username, password, "ping", tls).stdout, (
            "Failed to connect to Valkey"
        )


def test_replication(juju: jubilant.Juju) -> None:
    """Ensure data can be written and replication works as expected."""
    app = existing_app(juju, charm_name="valkey")
    tls = tls_enabled(juju)
    primary = get_primary(juju, app, tls)
    password = get_password(juju, app, VALKEY_ADMIN_USER)

    logger.info("Write data to primary %s", primary)
    write_command = f"set {TEST_KEY} {TEST_VALUE}"
    assert (
        "OK" in exec_valkey_cli(primary, VALKEY_ADMIN_USER, password, write_command, tls).stdout
    ), "Failed to write data to Valkey"

    logger.info("Ensure the data is replicated to all hosts")
    addresses = get_cluster_addresses(juju, app)
    read_command = f"get {TEST_KEY}"
    for address in addresses:
        assert (
            TEST_VALUE
            in exec_valkey_cli(address, VALKEY_ADMIN_USER, password, read_command, tls).stdout
        ), f"Failed to read data on host {address}"


def test_cleanup(juju: jubilant.Juju) -> None:
    """Clean up test data and downloaded certificates on the host."""
    app = existing_app(juju, charm_name="valkey")
    tls = tls_enabled(juju)
    primary = get_primary(juju, app, tls)
    password = get_password(juju, app, VALKEY_ADMIN_USER)

    logger.info("Clean up test data on primary %s", primary)
    remove_command = f"del {TEST_KEY}"
    assert (
        "1" in exec_valkey_cli(primary, VALKEY_ADMIN_USER, password, remove_command, tls).stdout
    ), "Failed to delete test data"

    logger.info("Ensure test data is cleaned on all hosts")
    addresses = get_cluster_addresses(juju, app)
    check_command = f"get {TEST_KEY}"
    for address in addresses:
        assert (
            exec_valkey_cli(address, VALKEY_ADMIN_USER, password, check_command, tls).stdout == ""
        ), f"Test data was not removed on host {address}"

    if tls:
        logger.info("Remove downloaded TLS certificate files")
        for file in [TLS_KEY_FILE, TLS_CERT_FILE, TLS_CA_FILE]:
            Path(f"./{file}").unlink(missing_ok=True)
