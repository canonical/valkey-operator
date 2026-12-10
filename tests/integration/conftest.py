# Copyright 2025 Canonical Ltd.
# See LICENSE file for licensing details.

import json
import logging
import pathlib
import subprocess
import textwrap
from platform import machine

import jubilant
import pytest
from tenacity import Retrying, stop_after_delay, wait_fixed

from literals import Substrate
from tests.integration.helpers import GLIDE_RUNNER_NAME, are_apps_active_and_agents_idle

K8S_CLOUD_NAME = "ck8s"
# Keep in step with the `k8s` snap channel pinned in concierge-k8s.yaml.
K8S_SNAP_CHANNEL = "1.36-classic/stable"
# Load-balancer address pool handed to the Canonical K8s load-balancer feature.
K8S_LB_CIDR = "10.64.140.43-10.64.140.49"

logger = logging.getLogger(__name__)


@pytest.fixture
def glide_runner_charm(arch: str) -> str:
    """Path to the charm file to use for testing."""
    # Return str instead of pathlib.Path since python-libjuju's model.deploy(), juju deploy, and
    # juju bundle files expect local charms to begin with `./` or `/` to distinguish them from
    # Charmhub charms.
    return f"./tests/integration/clients/requirer-charm/requirer-charm_ubuntu@26.04-{arch}.charm"


@pytest.fixture(scope="function")
def glide_runner(juju: jubilant.Juju, glide_runner_charm: str) -> None:
    """Deploy continuous writes runner charm if not already deployed."""
    if GLIDE_RUNNER_NAME not in juju.status().apps:
        juju.deploy(glide_runner_charm, app=GLIDE_RUNNER_NAME)
        juju.wait(
            lambda status: are_apps_active_and_agents_idle(
                status, GLIDE_RUNNER_NAME, idle_period=30
            ),
            timeout=600,
            delay=5,
            successes=3,
        )


@pytest.fixture(scope="session")
def substrate(request) -> Substrate:
    """Substrate that we are testing."""
    return Substrate(request.config.option.substrate)


@pytest.fixture(scope="session")
def model_name(request) -> str:
    """Juju model that the tests run in."""
    return request.config.option.model


@pytest.fixture(scope="package")
def arch() -> str:
    """Fixture to provide the platform architecture for testing."""
    platforms = {
        "x86_64": "amd64",
        "aarch64": "arm64",
    }
    return platforms.get(machine(), "amd64")


@pytest.fixture
def charm(arch: str) -> str:
    """Path to the charm file to use for testing."""
    # Return str instead of pathlib.Path since python-libjuju's model.deploy(), juju deploy, and
    # juju bundle files expect local charms to begin with `./` or `/` to distinguish them from
    # Charmhub charms.
    return f"./valkey_ubuntu@26.04-{arch}.charm"


@pytest.fixture(scope="module")
def juju(arch: str, model_name: str):
    juju = jubilant.Juju(model=model_name)
    juju.wait_timeout = 1000
    # set-model-constraints replaces them all: keep any set on the model beforehand
    existing = [c for c in juju.cli("model-constraints").split() if not c.startswith("arch=")]
    juju.cli("set-model-constraints", *existing, f"arch={arch}")

    if juju.version().major >= 4:
        # Juju 4 does not add SSH keys by default anymore
        for key_file in (pathlib.Path.home() / ".local/share/juju/ssh").glob("juju_id_*.pub"):
            key = key_file.read_text().strip()
            juju.cli("add-ssh-key", key)
            # add-ssh-key exits 0 even when it rejects the key
            assert key.split()[1] in juju.cli("ssh-keys", "--full"), f"{key_file} not added"

    yield juju


@pytest.fixture(scope="module")
def lxd_controller(juju: jubilant.Juju, substrate: Substrate) -> str:
    """Return the controller hosting the VM test model; cross-model tests add K8s models there.

    Any machine cloud works (LXD in CI, GCE, ...): the K8s cloud is looked up on this controller.
    """
    if substrate == Substrate.K8S:
        return ""

    controller = juju.show_model().controller_name
    logger.info(f"Identified machine controller: {controller}")
    return controller


def _find_k8s_cloud_on_controller(juju: jubilant.Juju, controller: str) -> str | None:
    """Find an existing k8s cloud registered on the specified controller."""
    if not controller:
        return None
    try:
        clouds = json.loads(
            juju.cli("clouds", "--controller", controller, "--format", "json", include_model=False)
        )
        for cloud, details in clouds.items():
            if details.get("type") == "k8s":
                logger.info(f"Identified existing k8s cloud on controller {controller}: {cloud}")
                return cloud
    except Exception as e:
        logger.warning(f"Could not query clouds on controller {controller}: {e}")
    return None


def _find_client_k8s_cloud(juju: jubilant.Juju) -> str | None:
    """Find an existing k8s cloud defined on the client."""
    clouds = json.loads(juju.cli("clouds", "--format", "json", include_model=False))
    for cloud, details in clouds.items():
        if details.get("type") == "k8s":
            logger.info(f"Identified client-side k8s cloud: {cloud}")
            return cloud
    return None


def _install_canonical_k8s_cloud(juju: jubilant.Juju, controller: str) -> None:
    """Install Canonical Kubernetes and register it with the controller."""
    subprocess.run(
        ["sudo", "snap", "install", "k8s", "--classic", "--channel", K8S_SNAP_CHANNEL],
        check=True,
    )
    subprocess.run(["sudo", "snap", "install", "kubectl", "--classic"], check=True)

    # Canonical K8s' pre-init check refuses to bootstrap while Docker's /run/containerd exists;
    subprocess.run(["systemctl", "stop", "containerd.service"])
    subprocess.run(["rm", "-rf", "/run/containerd"])

    # Bootstrap a single-node cluster with DNS and local storage, plus the load-balancer in L2 mode
    bootstrap_config = textwrap.dedent(
        f"""\
        cluster-config:
          network:
            enabled: true
          dns:
            enabled: true
          local-storage:
            enabled: true
          load-balancer:
            enabled: true
            l2-mode: true
            cidrs:
            - {K8S_LB_CIDR}
        """
    )
    subprocess.run(
        ["sudo", "k8s", "bootstrap", "--file", "-"],
        input=bootstrap_config.encode(),
        check=True,
    )
    subprocess.run(["sudo", "k8s", "status", "--wait-ready"], check=True)

    # Configure kubectl now
    subprocess.run(["mkdir", "-p", str(pathlib.Path.home() / ".kube")], check=True)
    kubeconfig = subprocess.check_output(["sudo", "k8s", "config"])
    with open(str(pathlib.Path.home() / ".kube" / "config"), "w") as f:
        f.write(kubeconfig.decode())
    for attempt in Retrying(stop=stop_after_delay(150), wait=wait_fixed(15)):
        with attempt:
            if (
                len(
                    subprocess.check_output(
                        "kubectl get po -A  --field-selector=status.phase!=Running",
                        shell=True,
                        stderr=subprocess.DEVNULL,
                    ).decode()
                )
                != 0
            ):
                raise Exception()

    config = kubeconfig.decode()
    juju.cli(
        "add-k8s",
        K8S_CLOUD_NAME,
        "--client",
        "--controller",
        controller,
        stdin=config,
        include_model=False,
    )


def _cleanup_canonical_k8s_cloud(juju: jubilant.Juju, controller: str) -> None:
    """Destroy k8s models, remove cloud from controller, and uninstall packages."""
    models = json.loads(juju.cli("models", "--format", "json", include_model=False))
    for model in models["models"]:
        if K8S_CLOUD_NAME == model.get("cloud"):
            logger.info(f"Destroying model {model.get('name')}...")
            juju.destroy_model(model=model.get("name"), destroy_storage=True, force=True)

    juju.cli(
        "remove-k8s",
        "--client",
        K8S_CLOUD_NAME,
        "--controller",
        controller,
        include_model=False,
    )
    subprocess.run(["sudo", "snap", "remove", "--purge", "k8s"], check=True)
    subprocess.run(["sudo", "snap", "remove", "--purge", "kubectl"], check=True)


@pytest.fixture(scope="module")
def k8s_cloud(arch: str, lxd_controller: str, juju: jubilant.Juju, substrate: Substrate):
    """Provision a Canonical K8s cloud if no k8s cloud is present, and return its name."""
    if substrate == Substrate.K8S:
        yield ""
        return

    controller_k8s = _find_k8s_cloud_on_controller(juju, lxd_controller)
    if controller_k8s:
        yield controller_k8s
        return

    client_k8s = _find_client_k8s_cloud(juju)
    if client_k8s and lxd_controller:
        logger.info(f"Adding existing k8s cloud {client_k8s} to controller {lxd_controller}")
        juju.cli("add-k8s", client_k8s, "--controller", lxd_controller, include_model=False)
        yield client_k8s
        try:
            juju.cli("remove-k8s", client_k8s, "--controller", lxd_controller, include_model=False)
        except Exception as e:
            logger.warning(
                f"Could not remove k8s cloud {client_k8s} from controller {lxd_controller}: {e}"
            )
        return

    try:
        _install_canonical_k8s_cloud(juju, lxd_controller)
    except subprocess.CalledProcessError as e:
        pytest.exit(str(e))

    yield K8S_CLOUD_NAME

    _cleanup_canonical_k8s_cloud(juju, lxd_controller)


@pytest.fixture(scope="module")
def juju_k8s_model(
    arch: str, k8s_cloud: str, lxd_controller: str, substrate: Substrate, model_name: str
):
    if substrate == Substrate.K8S:
        juju_k8s = jubilant.Juju(model=model_name)
        juju_k8s.wait_timeout = 1000
        yield juju_k8s
    else:
        with jubilant.temp_model(cloud=k8s_cloud, controller=lxd_controller) as juju_k8s:
            juju_k8s.wait_timeout = 1000
            juju_k8s.cli("set-model-constraints", f"arch={arch}")
            yield juju_k8s
