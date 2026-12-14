# Copyright 2025 Canonical Ltd.
# See LICENSE file for licensing details.

"""Statuses for the Charmed Valkey Operator.

This module defines various status enums that represent the state of the charm,
"""

from enum import Enum

from charmlibs.interfaces.tls_certificates import CertificateRequestErrorCode
from data_platform_helpers.advanced_statuses.models import StatusObject


class CharmStatuses(Enum):
    """Collection of possible statuses for the charm."""

    ACTIVE_IDLE = StatusObject(
        status="active",
        message="",
    )
    SECRET_ACCESS_ERROR = StatusObject(
        status="blocked",
        message="Cannot access configured secret, check permissions",
        running="async",
    )


class ClusterStatuses(Enum):
    """Collection of possible cluster related statuses."""

    PASSWORD_UPDATE_FAILED = StatusObject(
        status="blocked",
        message="Failed to update an internal user's password",
        running="async",
    )

    VALKEY_UNHEALTHY_RESTART = StatusObject(
        status="maintenance",
        message="Valkey unhealthy",
    )

    SENTINEL_UNHEALTHY_RESTART = StatusObject(
        status="maintenance",
        message="Sentinel unhealthy",
    )

    UNHEALTHY_AFTER_REFRESH = StatusObject(
        status="blocked",
        message="Health check failed after refresh",
    )

    NO_ADDRESS_IN_SPACE = StatusObject(
        status="blocked",
        message="No address in the space bound to valkey-peers",
        short_message="No address in the valkey-peers space",
        action="Give the machine an address in that space or bind valkey-peers to another space",
    )

    CLIENT_SPACE_MISMATCH = StatusObject(
        status="blocked",
        message="valkey-client must be bound to the same space as valkey-peers",
        short_message="valkey-client bound to another space",
        action="Bind valkey-client to the space of valkey-peers",
    )

    MOVING_ADDRESS = StatusObject(
        status="maintenance",
        message="Moving to the address in the bound space",
    )

    PUBLIC_IP_TRANSITION = StatusObject(
        status="maintenance",
        message="Public IP transition in progress",
    )

    PUBLIC_IP_MODE_TLS_MISSING = StatusObject(
        status="blocked",
        message="Public IP mode enabled, but required TLS relation is missing",
    )

    PUBLIC_IP_MODE_K8S = StatusObject(
        status="blocked",
        message="Public IP mode only supported on VM",
    )

    PUBLIC_IP_MODE_NO_PUBLIC_IP = StatusObject(
        status="blocked",
        message="Public IP mode enabled, but no public IP available",
    )


class PersistenceStatuses(Enum):
    """Collection of possible statuses related to persistence."""

    INVALID_CONFIG = StatusObject(
        status="blocked",
        message="Invalid persistence config, revert it, check logs for details",
    )
    NOT_APPLIED = StatusObject(
        status="maintenance",
        message="Persistence settings failed to apply, retrying, check logs for details",
        running="async",
    )
    AOF_CORRUPTED = StatusObject(
        status="blocked",
        message="Corrupted AOF, no healthy unit to resync from, check logs for details",
        action="Restore a backup",
        running="async",
    )
    AOF_ARCHIVE_NO_SPACE = StatusObject(
        status="blocked",
        message="Corrupted AOF, the archive volume has no room for it",
        action="Free space on the archive volume or allocate more storage",
        running="async",
    )
    AOF_HEAL_FAILED = StatusObject(
        status="maintenance",
        message="Corrupted AOF, healing failed, retrying, check logs for details",
        running="async",
    )


class ConfigStatuses(Enum):
    """Collection of statuses for configuration."""

    EXPOSE_EXTERNAL_INVALID = StatusObject(
        status="blocked",
        message="Invalid value for config option `expose-external`",
    )

    LOADBALANCER_ANNOTATIONS_INVALID = StatusObject(
        status="blocked",
        message="Invalid value for config option `loadbalancer-extra-annotations`",
    )


class StartStatuses(Enum):
    """Collection of possible statuses related to the service start."""

    SERVICE_NOT_STARTED = StatusObject(
        status="maintenance",
        message="Service not started",
    )
    WAITING_TO_START = StatusObject(
        status="maintenance",
        message="Waiting for leader to allow service start",
    )
    CONFIGURATION_ERROR = StatusObject(
        status="blocked",
        message="Configuration error, check logs for details",
    )
    SERVICE_STARTING = StatusObject(
        status="maintenance",
        message="Waiting for Valkey to start...",
    )
    WAITING_FOR_SENTINEL_DISCOVERY = StatusObject(
        status="maintenance",
        message="Waiting for sentinel to start and be discovered by other units...",
    )

    WAITING_FOR_REPLICA_SYNC = StatusObject(
        status="maintenance",
        message="Waiting for replica to sync with primary...",
    )

    WAITING_FOR_PRIMARY_START = StatusObject(
        status="maintenance",
        message="Waiting to discover the primary unit...",
    )
    ERROR_ON_START = StatusObject(
        status="blocked",
        message="Error occurred during service start, check logs for details",
    )


class ScaleDownStatuses(Enum):
    """Collection of possible statuses related to scale down operations."""

    WAIT_FOR_LOCK = StatusObject(
        status="maintenance",
        message="Waiting for lock to scale down...",
        running="async",
    )
    SCALING_DOWN = StatusObject(
        status="maintenance",
        message="Scaling down...",
        running="async",
    )
    GOING_AWAY = StatusObject(
        status="maintenance",
        message="Waiting for juju to remove the unit...",
    )
    SENTINEL_NOT_REMOVED_AFTER_SCALEDOWN = StatusObject(
        status="maintenance",
        message="Not all Sentinels removed after scale down",
    )


class TLSStatuses(Enum):
    """Collection of TLS related statuses."""

    ENABLING_CLIENT_TLS = StatusObject(status="maintenance", message="Enabling client TLS...")
    DISABLING_CLIENT_TLS = StatusObject(status="maintenance", message="Disabling client TLS...")
    DISABLING_CLIENT_TLS_FAILED = StatusObject(
        status="blocked", message="Failed to disable client TLS..."
    )
    CERTIFICATE_EXPIRING = StatusObject(
        status="maintenance",
        message="TLS certificates expiring soon. Please ensure new certificates are provided",
        short_message="TLS certificates expiring soon",
    )
    CA_ROTATION_DETECTED = StatusObject(
        status="maintenance", message="TLS CA rotation: new CA detected"
    )
    CA_ROTATION_CA_ADDED = StatusObject(
        status="maintenance", message="TLS CA rotation: new CA certificate added"
    )
    CA_ROTATION_UPDATED = StatusObject(
        status="maintenance", message="TLS CA rotation: certificates updated"
    )
    PRIVATE_KEY_BUT_NO_TLS = StatusObject(
        status="blocked", message="Private Key provided, but client TLS not enabled"
    )
    PRIVATE_KEY_INVALID = StatusObject(
        status="blocked",
        message="The private key provided is not valid. Please provide a valid private key",
    )
    SANS_CONFIG_INVALID = StatusObject(
        status="blocked",
        message="Invalid value for config option 'certificate-extra-sans'",
        short_message="Invalid value `certificate-extra-sans`",
    )
    CERTIFICATE_DENIED = StatusObject(
        status="blocked", message="Certificate request was denied, check logs for details"
    )
    IP_SANS_NOT_SUPPORTED = StatusObject(
        status="blocked", message="TLS: IP SANs not allowed by provider"
    )
    DOMAIN_NOT_ALLOWED = StatusObject(
        status="blocked", message="TLS: domains not allowed by provider"
    )
    WILDCARD_NOT_ALLOWED = StatusObject(
        status="blocked", message="TLS: wildcards not allowed by provider"
    )
    PROVIDER_UNAVAILABLE = StatusObject(
        status="blocked", message="TLS: provider server unavailable"
    )


TLS_ERROR_CODE_STATUSES: dict[int, TLSStatuses] = {
    CertificateRequestErrorCode.IP_NOT_ALLOWED: TLSStatuses.IP_SANS_NOT_SUPPORTED,
    CertificateRequestErrorCode.DOMAIN_NOT_ALLOWED: TLSStatuses.DOMAIN_NOT_ALLOWED,
    CertificateRequestErrorCode.WILDCARD_NOT_ALLOWED: TLSStatuses.WILDCARD_NOT_ALLOWED,
    CertificateRequestErrorCode.SERVER_NOT_AVAILABLE: TLSStatuses.PROVIDER_UNAVAILABLE,
}


class ExternalClientsStatuses(Enum):
    """Collection of external clients related statuses."""

    RESOURCE_REQUEST_UNPROCESSED = StatusObject(
        status="maintenance", message="Client relation: Request not processed yet"
    )

    USER_ACL_OUT_OF_DATE = StatusObject(
        status="maintenance", message="Client relation: Unit has not updated ACLs for client users"
    )


class BackupStatuses(Enum):
    """Collection of backup-related statuses."""

    BACKUP_IN_PROGRESS = StatusObject(
        status="maintenance",
        message="Creating database backup...",
        running="async",
    )
    BACKUP_CREDENTIALS_MISSING = StatusObject(
        status="blocked",
        message="Missing or invalid backup storage credentials",
    )
    BACKUP_BACKENDS_CONFLICT = StatusObject(
        status="blocked",
        message="More than one backup storage integrator related; relate exactly one",
    )
    BACKUP_FAILED = StatusObject(
        status="blocked",
        message="Last backup attempt failed - check juju debug-log",
        running="async",
    )


class RestoreStatuses(Enum):
    """Collection of restore-related statuses."""

    RESTORE_IN_PROGRESS = StatusObject(
        status="maintenance",
        message="Database restore is in progress",
        running="async",
    )
    RESTORE_FAILED = StatusObject(
        status="blocked",
        message="Last restore attempt failed - check juju debug-log",
        running="async",
    )
    RESTORE_UNHEALTHY = StatusObject(
        status="blocked",
        message="Cluster unhealthy after restoring backup - check juju debug-log",
        running="async",
    )


class AuthStatuses(Enum):
    """Collection of statuses related to authentication or authorization."""

    LDAP_CA_CERT_MISSING = StatusObject(
        status="blocked", message="LDAP: Missing CA certificate integration"
    )

    LDAP_MAP_CONFIG_MISSING = StatusObject(
        status="blocked", message="LDAP: Missing config for `ldap-map`"
    )

    LDAP_QUERY_TEMPLATE_INVALID = StatusObject(
        status="blocked", message="LDAP: Invalid config for `ldap-query-template`"
    )

    LDAP_MAP_INTEGRATION_MISSING = StatusObject(
        status="blocked",
        message="LDAP: Missing `entity-permissions`",
    )

    LDAP_MAP_PERMISSION_REQUEST_MISSING = StatusObject(
        status="blocked",
        message="LDAP: Permission request missing for group in `ldap-map`",
    )

    LDAP_NOT_ENABLED = StatusObject(
        status="blocked", message="LDAP not yet enabled, see `debug-log` for details"
    )

    LDAP_USER_SYNC_FAILED = StatusObject(
        status="blocked", message="LDAP: User synchronization failed, see `debug-log` for details"
    )
