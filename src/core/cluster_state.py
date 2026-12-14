#!/usr/bin/env python3
# Copyright 2025 Canonical Ltd.
# See LICENSE file for licensing details.

"""Objects representing the cluster state of Valkey."""

import json
import logging
import socket
import subprocess
from functools import cached_property
from typing import TYPE_CHECKING

import ops
from charmlibs.interfaces.tls_certificates import TLSCertificatesRequiresV4
from data_platform_helpers.advanced_statuses.components import StatusesState
from data_platform_helpers.advanced_statuses.protocol import StatusesStateProtocol
from dpcharmlibs.interfaces import (
    EntityPermissionModel,
    OpsOtherPeerUnitRepositoryInterface,
    OpsPeerRepositoryInterface,
    OpsPeerUnitRepositoryInterface,
    OpsRelationRepository,
)

from common.network_utils import resolve_k8s_fqdn
from core.models import (
    BackupCredentials,
    LDAPState,
    LocalDataOffset,
    PeerAppModel,
    PeerUnitModel,
    ValkeyCluster,
    ValkeyServer,
)
from literals import (
    BACKUP_CREDENTIAL_FIELDS,
    CLIENT_TLS_RELATION_NAME,
    EXTERNAL_CLIENTS_RELATION,
    LDAP_CA_CERT_RELATION,
    LDAP_GROUP_PLACEHOLDER_PROBE,
    LDAP_RELATION,
    PEER_RELATION,
    S3_RELATION_NAME,
    STATUS_PEERS_RELATION,
    K8sServiceType,
    RestoreFailure,
    Substrate,
)

if TYPE_CHECKING:
    from charm import ValkeyCharm

logger = logging.getLogger(__name__)


class ClusterState(ops.Object, StatusesStateProtocol):
    """Global state object for the Valkey cluster."""

    def __init__(self, charm: "ValkeyCharm", substrate: Substrate):
        super().__init__(parent=charm, key="charm_state")
        self.charm = charm
        self.peer_app_interface = OpsPeerRepositoryInterface(
            model=charm.model, relation_name=PEER_RELATION, data_model=PeerAppModel
        )
        self.peer_unit_interface = OpsPeerUnitRepositoryInterface(
            model=charm.model, relation_name=PEER_RELATION, data_model=PeerUnitModel
        )
        self.statuses_relation_name = STATUS_PEERS_RELATION
        self.statuses = StatusesState(self, self.statuses_relation_name)
        self.config = charm.config
        self.substrate = substrate

    @property
    def peer_relation(self) -> ops.model.Relation | None:
        """Get the Valkey peer relation."""
        return self.model.get_relation(PEER_RELATION)

    @property
    def s3_relation(self) -> ops.model.Relation | None:
        """Get the S3 credentials relation, if any."""
        return self.model.get_relation(S3_RELATION_NAME)

    @property
    def backup_relations(self) -> list[ops.model.Relation]:
        """Every related backup-storage integrator relation, per the registry."""
        return [
            relation
            for name in BACKUP_CREDENTIAL_FIELDS
            if (relation := self.model.get_relation(name)) is not None
        ]

    @property
    def backup_backends_conflict(self) -> bool:
        """True when more than one backup backend is related.

        They are mutually exclusive: with two related there is no single answer
        to "where do backups go", so the charm refuses rather than guessing.
        """
        return len(self.backup_relations) > 1

    @property
    def active_backup_credentials(self) -> BackupCredentials | None:
        """Stored credentials for the single related backup backend, else None.

        Gated on the relation, not just the databag: the leader clears the stored
        envelope on relation-broken, and until it does, a peer must not keep using
        credentials for a backend nobody is related to any more. None, too, when
        the related backend has nothing stored yet or when several are related.
        """
        if self.backup_backends_conflict:
            return None
        for name, field in BACKUP_CREDENTIAL_FIELDS.items():
            if self.model.get_relation(name) is not None:
                return getattr(self.cluster, field)
        return None

    @property
    def peer_units_data_interfaces(
        self,
    ) -> dict[ops.model.Unit, OpsOtherPeerUnitRepositoryInterface[PeerUnitModel]]:
        """Get unit data interface of all peer units from the Valkey peer relation."""
        if not self.peer_relation or not self.peer_relation.units:
            return {}

        return {
            unit: OpsOtherPeerUnitRepositoryInterface(
                model=self.charm.model,
                relation_name=PEER_RELATION,
                unit=unit,
                data_model=PeerUnitModel,
            )
            for unit in self.peer_relation.units
        }

    # Build one model per hook
    # Writes go through `RelationState.update`, which mutates the cached model in place.
    @cached_property
    def unit_server(self) -> ValkeyServer:
        """Get the server state of this unit."""
        return ValkeyServer(
            relation=self.peer_relation,
            data_interface=self.peer_unit_interface,
            component=self.model.unit,
        )

    @cached_property
    def cluster(self) -> ValkeyCluster:
        """Get the cluster state of the entire Valkey application."""
        return ValkeyCluster(
            relation=self.peer_relation,
            data_interface=self.peer_app_interface,
            component=self.model.app,
        )

    @cached_property
    def servers(self) -> set[ValkeyServer]:
        """Get all servers/units in the current peer relation, including this unit itself.

        Returns:
            Set of ValkeyServers with their unit data.
        """
        if not self.peer_relation:
            return set()

        servers = set()
        for unit, data_interface in self.peer_units_data_interfaces.items():
            servers.add(
                ValkeyServer(
                    relation=self.peer_relation,
                    data_interface=data_interface,
                    component=unit,
                )
            )
        servers.add(self.unit_server)

        return servers

    @property
    def client_tls_relation(self) -> ops.Relation | None:
        """Get the client certificates relation."""
        return self.model.get_relation(CLIENT_TLS_RELATION_NAME)

    @property
    def client_certificate(self) -> TLSCertificatesRequiresV4:
        """The client TLS requirer built by `TLSEvents`."""
        return self.charm.tls_events.client_certificate

    @property
    def external_client_relations(self) -> set[ops.Relation]:
        """Get the client relations."""
        return set(self.model.relations[EXTERNAL_CLIENTS_RELATION])

    @property
    def ldap_relation(self) -> ops.Relation | None:
        """Get the LDAP relation."""
        return self.model.get_relation(LDAP_RELATION)

    @property
    def ldap_ca_cert_relation(self) -> ops.Relation | None:
        """Get the certificate-transfer relation for LDAP."""
        return self.model.get_relation(LDAP_CA_CERT_RELATION)

    @property
    def bind_address(self) -> str:
        """The network binding address from the peer relation."""
        if not (
            binding := self.model.get_binding(self.peer_relation)  # pyright: ignore[reportArgumentType]
        ):
            raise ValueError("Network binding address not yet available")

        try:
            address = binding.network.bind_address
        except ops.ModelError:
            # network-get fails when the bound space has no address on this machine
            address = None

        if not address:
            raise ValueError("Network binding address not yet available")

        return str(address)

    @property
    def client_bind_address(self) -> str:
        """The network binding address of the client endpoint."""
        if not (binding := self.model.get_binding(EXTERNAL_CLIENTS_RELATION)):
            raise ValueError("Client binding address not yet available")

        try:
            address = binding.network.bind_address
        except ops.ModelError:
            # network-get fails when the bound space has no address on this machine
            address = None

        if not address:
            raise ValueError("Client binding address not yet available")

        return str(address)

    @property
    def ingress_addresses(self) -> list[str]:
        """The network ingress IP addresses from the peer relation.

        Hostnames that Juju could not resolve are skipped.
        """
        if not (
            binding := self.model.get_binding(self.peer_relation)  # pyright: ignore[reportArgumentType]
        ):
            raise ValueError

        try:
            addresses = binding.network.ingress_addresses
        except ops.ModelError:
            # network-get fails when the bound space has no address on this machine
            return []

        return [str(address) for address in addresses if not isinstance(address, str)]

    @cached_property
    def public_address(self) -> str:
        """Get the unit's public address from Juju directly, which ops does not expose."""
        try:
            result = subprocess.run(
                ["unit-get", "public-address"],
                capture_output=True,
                text=True,
                check=True,
                timeout=10,
            )
        except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
            return ""

        return result.stdout.strip() or ""

    @property
    def hostname(self) -> str:
        """The hostname of the unit.

        On Kubernetes this is the resolved pod DNS name, on VM it is the machine hostname.
        """
        if self.substrate == Substrate.VM:
            return socket.gethostname()
        return self.get_unit_hostname(self.model.unit.name)

    @property
    def endpoint(self) -> str:
        """The endpoint to be used by other units to connect to this unit.

        On VM, this is the recorded address, which only the address move changes.
        On Kubernetes, this is the fully qualified domain name of the unit.
        """
        if self.substrate == Substrate.VM:
            return self.unit_server.model.private_ip or self.bind_address
        return self.hostname

    @property
    def advertised_address(self) -> str:
        """The endpoint to be advertised/used for connections from Valkey's clients.

        This is the public IP addresses if public-ip-mode enabled, otherwise the regular endpoint.
        """
        if self.unit_server.is_public_ip_enabled:
            return self.unit_server.model.advertised_address

        return self.endpoint

    def get_secret_from_id(self, secret_id: str) -> dict[str, str]:
        """Resolve the given id of a Juju secret and return the content as a dict.

        Args:
            secret_id (str): The id of the secret.

        Returns:
            dict: The content of the secret.
        """
        try:
            secret_content = self.charm.model.get_secret(id=secret_id).get_content(refresh=True)
        except ops.SecretNotFoundError:
            raise ops.SecretNotFoundError(f"The secret '{secret_id}' does not exist.")
        except ops.ModelError:
            raise

        return secret_content

    def get_unit_hostname(self, unit_name: str | None = None) -> str:
        """Get the hostname.localdomain for a unit.

        Translate juju unit name to hostname.localdomain, necessary
        for correct name resolution under k8s.

        Args:
            unit_name: unit name
        Returns:
            A string representing the hostname.localdomain of the unit.
        """
        unit_name = unit_name or self.charm.unit.name
        service_name = f"{unit_name.replace('/', '-')}.{self.charm.app.name}-endpoints"
        return resolve_k8s_fqdn(service_name)

    @property
    def other_units_moving(self) -> list[str]:
        """The names of the other active units with an address move pending."""
        return [
            unit.unit_name
            for unit in self.servers
            if unit.is_active
            and unit.unit_name != self.unit_server.unit_name
            and (unit.model.pending_ip or unit.model.pending_advertised_address)
        ]

    @property
    def number_units_started(self) -> int:
        """Return the number of units in the cluster that have their Valkey server started."""
        return len([unit for unit in self.servers if unit.model and unit.is_started])

    @property
    def can_restore_workflow_proceed(self) -> bool:
        """True only when every restore participant has reached the current step.

        Gates the leader's next advance. Fail-closed: a departed participant is
        absent from ``servers`` and counts as not reached, so the restore stalls
        rather than silently skipping it.
        """
        instruction = self.cluster.restore_instruction
        by_name = {server.unit_name: server for server in self.servers}
        for name in self.cluster.restore_participants:
            server = by_name.get(name)
            if server is None or server.restore_step != instruction:
                return False
        return True

    @property
    def restore_participant_departed(self) -> bool:
        """True if a restore participant left the peer relation.

        A departed participant can never satisfy the barrier, so the restore would
        stall forever. Membership only changes on removal, never a restart, so a
        present-but-behind unit doesn't trip this.
        """
        live = {server.unit_name for server in self.servers}
        return any(name not in live for name in self.cluster.restore_participants)

    @property
    def is_backup_in_progress_any(self) -> bool:
        """True if ANY peer unit is uploading a backup (backup_id is per-unit)."""
        return any(server.is_backup_in_progress for server in self.servers)

    @property
    def all_units_local_data_offset_stored(self) -> bool:
        """True if all units have read and stored their local data offset in peer data."""
        return all(server.get_local_data_offset() for server in self.servers)

    @property
    def any_unit_local_data_offset_stored(self) -> bool:
        """True if any unit has read and stored its local data offset in peer data."""
        return any(server.get_local_data_offset() for server in self.servers)

    @property
    def latest_data_offset(self) -> LocalDataOffset | None:
        """Compare all collected local data offsets and return the latest one."""
        all_offsets = [server.get_local_data_offset() for server in self.servers]
        non_empty_offsets = [
            offset
            for offset in all_offsets
            if offset is not None and not offset.no_offset_data_found
        ]

        if len(non_empty_offsets) == 0:
            logger.debug("No previous database files on any unit")
            return None

        all_same_id = all(
            offset.replication_id == non_empty_offsets[0].replication_id  # pyright: ignore[reportOptionalMemberAccess]
            for offset in non_empty_offsets
        )

        if all_same_id and non_empty_offsets[0].replication_id != "0":  # pyright: ignore[reportOptionalMemberAccess]
            return max(
                non_empty_offsets,
                key=lambda o: (int(o.replication_offset), int(o.timestamp)),  # pyright: ignore[reportOptionalMemberAccess]
            )

        return max(non_empty_offsets, key=lambda o: int(o.timestamp))  # pyright: ignore[reportOptionalMemberAccess]

    @property
    def is_tls_transitioning(self) -> bool:
        """True while any unit is mid client-TLS enable/disable or a CA rotation.

        A restore restarts the primary, which would collide with the cert swap.
        """
        return any(server.is_tls_transitioning for server in self.servers)

    @property
    def is_public_ip_state_valid(self) -> bool:
        """Validate the config and relations required for public IP mode."""
        if self.substrate == Substrate.K8S:
            return False

        if self.unit_server.is_started and not self.unit_server.is_tls_enabled:
            return False

        # non-started units will enable TLS and public IP mode both on startup
        if not self.client_tls_relation:
            return False

        if self.public_address == self.unit_server.model.private_ip:
            return False

        return True

    @property
    def is_public_ip_transitioning(self) -> bool:
        """True while any unit is mid-enabling/disabling public IP mode."""
        if self.config.get("use-public-ips") and any(
            server for server in self.servers if not server.is_public_ip_enabled
        ):
            return True

        if not self.config.get("use-public-ips") and any(
            server for server in self.servers if server.is_public_ip_enabled
        ):
            return True

        return False

    @property
    def failed_restore_kind(self) -> str:
        """Failure kind of any participant that failed the CURRENT attempt, or ``""``.

        Scoped to ``restore_token`` so a stale marker from a prior attempt is
        ignored. UNHEALTHY wins over FAILED so a not-ready cluster surfaces the
        more specific status.
        """
        token = self.cluster.restore_token
        participants = set(self.cluster.restore_participants)
        # restore_failure_kind is "" for a participant that didn't fail this attempt.
        kinds = {
            kind
            for server in self.servers
            if server.unit_name in participants and (kind := server.restore_failure_kind(token))
        }
        if RestoreFailure.UNHEALTHY.value in kinds:
            return RestoreFailure.UNHEALTHY.value
        return RestoreFailure.FAILED.value if kinds else ""

    @property
    def ldap(self) -> LDAPState:
        """The ldap relation state."""
        return LDAPState(
            relation=self.ldap_relation,
        )

    @property
    def is_ldap_valid(self) -> bool:
        """Validate the LDAP relations and configuration."""
        if not self.ldap_relation:
            return False

        if not self.ldap_ca_cert_relation:
            logger.warning("LDAP: Missing relation for TLS CA certificate")
            return False

        if not self.config.get("ldap-map"):
            logger.warning("LDAP: Missing config value for `ldap-map`")
            return False

        if not self.is_ldap_query_template_valid:
            logger.warning("LDAP: Invalid config value for `ldap-query-template`")
            return False

        try:
            ldap_secret = self.get_secret_from_id(self.ldap.bind_password_secret)
        except (ops.SecretNotFoundError, TypeError) as e:
            logger.error("Cannot read LDAP bind secret: %s", e)
            return False
        # any other ModelError propagates, so a failed read keeps the current LDAP settings

        if not ldap_secret.get("password"):
            logger.warning("Password missing in LDAP bind secret")
            return False

        if not self.is_ldap_permission_config_valid:
            logger.warning("Permission request missing for LDAP group in `ldap-map`")
            return False

        return True

    @property
    def is_ldap_query_template_valid(self) -> bool:
        """Validate that `ldap-query-template` substitutes the group name and nothing else."""
        template = str(self.config.get("ldap-query-template", ""))

        try:
            rendered = template.format(group=LDAP_GROUP_PLACEHOLDER_PROBE)
        except (IndexError, KeyError, ValueError) as e:
            logger.debug("Cannot render `ldap-query-template`: %s", e)
            return False

        # A template without the placeholder would query the same members for every group
        return rendered != template

    @property
    def is_ldap_permission_config_valid(self) -> bool:
        """Validate the `ldap-map` config against the `requested entity-permissions`."""
        ldap_maps = str(self.config.get("ldap-map", "")).split(",")
        requested_permissions = [p.resource_name for p in self.requested_entity_permissions]

        for mapping in ldap_maps:
            try:
                _, permission = mapping.split(":")
            except ValueError:
                return False

            if permission not in requested_permissions:
                logger.debug("No requested entity-permission for ldap-map %s", permission)
                return False

        return True

    @property
    def requested_entity_permissions(self) -> list[EntityPermissionModel]:
        """All requested entity-permissions from client relations / Data integrator."""
        entity_permissions = []

        if not self.external_client_relations:
            return entity_permissions

        for relation in self.external_client_relations:
            if not relation.app:
                continue

            repository = OpsRelationRepository(self.model, relation, relation.app)
            if not (relation_data := repository.get_data()):
                continue

            if not (requests := relation_data.get("requests")):
                # Data integrator supports valkey-client with data-interfaces v1, no need for v0
                continue

            for request in requests:
                if not (requested_permissions := request.get("entity-permissions")):
                    continue

                for permission in requested_permissions:
                    entity_permissions.append(
                        EntityPermissionModel(
                            resource_name=permission.get("resource_name"),
                            resource_type=permission.get("resource_type"),
                            privileges=permission.get("privileges"),
                        )
                    )

        return entity_permissions

    def get_configured_k8s_service_type(self) -> K8sServiceType:
        """Get the configured type of K8s service."""
        expose_external = self.config.get("expose-external", "false")
        match expose_external:
            case "false":
                return K8sServiceType.CLUSTER_IP
            case "nodeport":
                return K8sServiceType.NODE_PORT
            case "loadbalancer":
                return K8sServiceType.LOAD_BALANCER
            case _:
                raise ValueError("Invalid config value for `expose-external`")

    def get_loadbalancer_extra_annotations(self) -> dict[str, str]:
        """Get the configured extra-annotations for a loadbalancer in K8s."""
        annotations_config = str(self.config.get("loadbalancer-extra-annotations", "{}"))

        try:
            extra_annotations = json.loads(annotations_config)
        except json.JSONDecodeError:
            raise ValueError("Cannot decode config value for `loadbalancer-extra-annotations`")

        if extra_annotations and not isinstance(extra_annotations, dict):
            raise ValueError("Config value for `loadbalancer-extra-annotations` must be dict")

        if (
            extra_annotations
            and self.get_configured_k8s_service_type() != K8sServiceType.LOAD_BALANCER
        ):
            raise ValueError("Invalid K8s service type")

        return extra_annotations
