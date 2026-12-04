#!/usr/bin/env python3
# Copyright 2025 Canonical Ltd.
# See LICENSE file for licensing details.
import logging
import subprocess
from pathlib import Path
from typing import NamedTuple

import jubilant

logger = logging.getLogger(__name__)

DEFAULT_PORT = 6379
DEPLOY_TIMEOUT = 900
TLS_PORT = 6380
TLS_CERT_FILE = "client.pem"
TLS_KEY_FILE = "client.key"
TLS_CA_FILE = "client_ca.pem"
PEER_RELATION = "valkey-peers"
INTERNAL_USERS_SECRET_LABEL_SUFFIX = "internal_users_secret"
TEST_KEY = "test_key"
TEST_VALUE = "test_value"
VALKEY_ADMIN_USER = "charmed-operator"


def existing_app(juju: jubilant.Juju, charm_name: str) -> str | None:
    """Return the name of an existing valkey cluster.

    Returns:
        str | None: name of an application deployment if it exists, None otherwise.
    """
    for app_name, app_status in juju.status().apps.items():
        if charm_name == app_status.charm_name:
            return app_name

    return None


def get_cluster_addresses(juju: jubilant.Juju, app_name: str) -> list[str]:
    """Get the addresses of all units of an application."""
    status = juju.status()
    model_info = juju.show_model()

    if model_info.type == "kubernetes":
        return [unit.address for unit in status.get_units(app_name).values()]

    return [unit.public_address for unit in status.get_units(app_name).values()]


def tls_enabled(juju: jubilant.Juju) -> bool:
    """Check if TLS is active on the deployment."""
    status = juju.status()
    tls = True

    for app in status.apps:
        if status.apps[app].charm_name != "valkey":
            continue

        unit = next(iter(status.apps[app].units))
        # if client TLS is on, the default port gets closed
        if f"{DEFAULT_PORT}/tcp" in status.apps[app].units[unit].open_ports:
            tls = False
            break

    logger.debug(f"TLS enabled: {tls}")
    return tls


def download_client_certificate_from_unit(juju: jubilant.Juju, app_name: str) -> None:
    """Copy the client certificate files from a unit to the host's filesystem."""
    unit = next(iter(juju.status().get_units(app_name)))
    model_info = juju.show_model()

    if model_info.type == "kubernetes":
        tls_path = "/var/lib/valkey/tls"
        juju.scp(f"{unit}:{tls_path}/{TLS_CERT_FILE}", TLS_CERT_FILE, container="valkey")
        juju.scp(f"{unit}:{tls_path}/{TLS_KEY_FILE}", TLS_KEY_FILE, container="valkey")
        juju.scp(f"{unit}:{tls_path}/ca_certs/{TLS_CA_FILE}", TLS_CA_FILE, container="valkey")
    else:
        tls_path = "/var/snap/valkey-charmed/current/tls"
        juju.scp(f"{unit}:{tls_path}/{TLS_CERT_FILE}", TLS_CERT_FILE)
        juju.scp(f"{unit}:{tls_path}/{TLS_KEY_FILE}", TLS_KEY_FILE)
        juju.scp(f"{unit}:{tls_path}/ca_certs/{TLS_CA_FILE}", TLS_CA_FILE)


valkey_cli_result = NamedTuple(
    "ValkeyCliResult", [("stdout", str), ("stderr", str), ("returncode", int)]
)


def remove_downloaded_client_certificate() -> None:
    """Remove the client certificates files from the host's filesystem."""
    for file in [TLS_KEY_FILE, TLS_CERT_FILE, TLS_CA_FILE]:
        Path(f"./{file}").unlink(missing_ok=True)


def exec_valkey_cli(
    hostname: str,
    username: str,
    password: str,
    command: str,
    tls_enabled: bool = False,
) -> valkey_cli_result:
    """Execute a Valkey CLI command and return the output."""
    port = TLS_PORT if tls_enabled else DEFAULT_PORT
    pre_command = (
        f"valkey-cli --no-auth-warning -h {hostname} -p {port} --user {username} --pass {password}"
    )
    if tls_enabled:
        pre_command += f" --tls --cert {TLS_CERT_FILE} --key {TLS_KEY_FILE} --cacert {TLS_CA_FILE}"
    exec_command = f"{pre_command} {command}"

    result = subprocess.run(
        exec_command.split(),
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=10,
    )

    return valkey_cli_result(
        stdout=result.stdout.strip(), stderr=result.stderr.strip(), returncode=result.returncode
    )


def get_password(juju: jubilant.Juju, app_name: str, user: str) -> str:
    """Retrieve the password for a given internal user from Juju secrets."""
    secret_label = f"{PEER_RELATION}.{app_name}.app.{INTERNAL_USERS_SECRET_LABEL_SUFFIX}"
    secret_content = {}

    for secret in juju.secrets():
        if secret_label == secret.label:
            revealed_secret = juju.show_secret(secret.uri, reveal=True)
            secret_content = revealed_secret.content

    return secret_content.get(f"{user}-password", "")


def get_primary(juju: jubilant.Juju, app_name: str, tls: bool = False) -> str:
    """Get the primary node of the Valkey cluster."""
    addresses = get_cluster_addresses(juju, app_name)
    password = get_password(juju, app_name, VALKEY_ADMIN_USER)

    for address in addresses:
        try:
            replication_info = exec_valkey_cli(
                address,
                username=VALKEY_ADMIN_USER,
                password=password,
                command="info replication",
                tls_enabled=tls,
            ).stdout
            # if master then we return the hostname
            if "role:master" in replication_info:
                return address
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
            logger.warning(f"Error executing Valkey CLI on {address}: {e}")

    raise ValueError("No primary node found in the cluster")
