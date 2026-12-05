(how-to-juju-spaces)=
# How to deploy on Juju spaces

```{caution}
Juju spaces work only on machines (VM). Kubernetes has no spaces.
```

A [Juju space](https://documentation.ubuntu.com/juju/3.6/reference/space/) is a logical, named group of subnets used to route traffic over a dedicated network, separate from the network the Juju agent uses.

Because Sentinel always responds to clients using the same address it uses for replication, Charmed Valkey can only use one data space. Hence, all replication, Sentinel, and client connections share the same space, and both Valkey and Sentinel listen only on the unit’s address in that space.

| Endpoints                                                       | Traffic                                   |
| --------------------------------------------------------------- | ----------------------------------------- |
| `valkey-peers`, `valkey-client`                                 | Replication, Sentinel, client connections |
| `s3-credentials`, `azure-credentials`, `gcs-credentials`        | Backup and restore                        |
| `ldap`, `ldap-ca-cert`                                          | LDAP authentication                       |
| `cos-agent`, `metrics-endpoint`, `logging`, `grafana-dashboard` | Monitoring                                |

Because of the limitation above, you must bind both `valkey-peers` and `valkey-client` to the same space. Otherwise, every unit goes blocked.

## Prerequisites

- Juju 3.6 on a cloud that supports spaces.
- The spaces exist in the model. See [How to manage spaces](https://documentation.ubuntu.com/juju/3.6/howto/manage-spaces/).

The examples below use the default space `alpha` and a space `data`:

```shell
juju add-space data 10.78.0.0/24
```

## Binding at deployment

First, give the machines an address in `data` with a constraint, then bind both data endpoints to it:

```shell
juju deploy valkey --channel 9/edge -n 3 \
  --constraints spaces=alpha,data \
  --bind "alpha valkey-peers=data valkey-client=data"
```

In `--bind`, if you specify a space without specifying an endpoint name, it is used as the default for every endpoint you don't explicitly list. In this example, the backup, LDAP, and monitoring endpoints stay in `alpha`. To put every endpoint in `data`, pass `--bind data` instead.

You can also rely on the model's `default-space` for endpoints that `--bind` doesn't cover. If you set it to `data` before you deploy, you can leave out `--bind`:

```shell
juju model-config default-space=data
juju deploy valkey --channel 9/edge -n 3 --constraints spaces=alpha,data
```

Deploy the client in the same space, or in a space with the same subnet in another model:

```shell
juju deploy data-integrator --constraints spaces=alpha,data --bind "alpha valkey=data"
juju config data-integrator prefix-name="test-keyspace:*"
juju integrate data-integrator valkey
```

Check that every endpoint in the output is in `10.78.0.0/24`:

```shell
juju run data-integrator/leader get-credentials
```

## Rebinding a deployed cluster to another space

First, you need to give the machines an address in the new space, for example, alt. Then bind both data endpoints to it:

```shell
juju bind valkey valkey-peers=alt valkey-client=alt
```

```{note}
`juju bind valkey alt` only moves the endpoints that follow the default binding. If you bound `valkey-peers` or `valkey-client` explicitly at deploy time, you will need to name them explicitly as well like we did before.
```

Rebinding charmed valkey is blocked if a refresh is in progress. The move is delayed until after the refresh is finished.

To avoid downtime during the move, the old addresses must stay reachable. This means the old network remains available until every unit is active on the new one.  When a TLS provider is not integrated, the charm uses self-signed certificates for its peer-to-peer connections. In this case, the charm gives each unit a new self-signed certificate with the new address. When a provider is integrated, each unit requests a certificate from the provider that covers both addresses before it moves. Once the move is complete, the charm regenerates certificates with only the new addresses, either via self-signed certificates if a provider is not integrated or via the provider if it is.
