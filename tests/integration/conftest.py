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

from literals import Substrate
from tests.integration.helpers import GLIDE_RUNNER_NAME, are_apps_active_and_agents_idle

K8S_CLOUD_NAME = "ck8s"
K8S_CONTROLLER_NAME = "k8s-controller"
K8S_SNAP_CHANNEL = "1.36-classic/stable"
K8S_BOOTSTRAP_CONFIG_PATH = "/tmp/k8s-bootstrap-config.yaml"
# Load-balancer address pool handed to the Canonical K8s load-balancer feature
K8S_LB_CIDR = "10.64.140.43-10.64.140.49"
# Pin the pod CIDR away from the default 10.1.0.0/16, which collides with some CI runners' host network
K8S_POD_CIDR = "10.42.0.0/16"
# Components a plain bootstrap brings up; `k8s status --wait-ready` returns as soon as one node is
# ready (https://github.com/canonical/k8s-snap/issues/1789) while these may still be initialising.
K8S_COMPONENTS = (
    "deployment/cilium-operator",
    "deployment/coredns",
    "deployment/metrics-server",
    "daemonset/cilium",
    "daemonset/ck-storage-rawfile-csi-node",
    "statefulset/ck-storage-rawfile-csi-controller",
)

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


def _find_k8s_controller(juju: jubilant.Juju) -> str | None:
    """Return the name of an existing Juju controller backed by a k8s cloud, if any."""
    try:
        clouds = json.loads(juju.cli("clouds", "--format", "json", include_model=False))
        k8s_clouds = {name for name, d in clouds.items() if d.get("type") == "k8s"}
        controllers = (
            json.loads(juju.cli("controllers", "--format", "json", include_model=False)).get(
                "controllers"
            )
            or {}
        )
        for name, details in controllers.items():
            if details.get("cloud") in k8s_clouds:
                logger.info(f"Reusing existing k8s controller: {name}")
                return name
    except Exception as e:
        logger.warning(f"Could not query controllers/clouds: {e}")
    return None


def _ensure_default_storage_class() -> None:
    """Mark a default StorageClass so the bootstrapped controller has storage to provision.

    Canonical K8s' local-storage feature ships the `ck-storage` class but does not always flag it
    default; `juju bootstrap` needs a default class for the controller's own PVC and for workload
    storage in the models deployed onto it.
    """
    default_annotation = "storageclass.kubernetes.io/is-default-class"
    storage_classes = json.loads(
        subprocess.check_output(["sudo", "k8s", "kubectl", "get", "storageclass", "-o", "json"])
    )["items"]

    if not storage_classes:
        raise RuntimeError(
            "Canonical K8s reported no StorageClass after the local-storage rollout"
        )

    if any(
        storage_class["metadata"].get("annotations", {}).get(default_annotation) == "true"
        for storage_class in storage_classes
    ):
        return

    name = storage_classes[0]["metadata"]["name"]
    subprocess.run(
        [
            "sudo",
            "k8s",
            "kubectl",
            "patch",
            "storageclass",
            name,
            "-p",
            json.dumps({"metadata": {"annotations": {default_annotation: "true"}}}),
        ],
        check=True,
    )


def _bootstrap_canonical_k8s_controller(juju: jubilant.Juju) -> None:
    """Install Canonical Kubernetes and bootstrap a dedicated Juju controller on it."""
    logger.info("Installing Canonical Kubernetes")
    subprocess.run(
        ["sudo", "snap", "install", "k8s", "--classic", "--channel", K8S_SNAP_CHANNEL],
        check=True,
    )
    subprocess.run(["sudo", "snap", "install", "kubectl", "--classic"], check=True)

    # Canonical K8s' pre-init check refuses to bootstrap while Docker's /run/containerd exists;
    subprocess.run(["systemctl", "stop", "containerd.service"])
    subprocess.run(["rm", "-rf", "/run/containerd"])

    bootstrap_config = textwrap.dedent(
        f"""\
        cluster-config:
          network:
            enabled: true
          dns:
            enabled: true
          local-storage:
            enabled: true
          gateway:
            enabled: true
          metrics-server:
            enabled: true
          load-balancer:
            enabled: true
            l2-mode: true
            cidrs:
            - {K8S_LB_CIDR}
        pod-cidr: {K8S_POD_CIDR}
        """
    )
    logger.info("Bootstrap config: %s", bootstrap_config)

    with open(K8S_BOOTSTRAP_CONFIG_PATH, "w") as f:
        f.write(bootstrap_config)

    result = subprocess.run(
        ["sudo", "k8s", "bootstrap", "--timeout", "5m", "--file", K8S_BOOTSTRAP_CONFIG_PATH],
        check=True,
        capture_output=True,
    )
    logger.info(result)

    subprocess.run(["sudo", "k8s", "status", "--wait-ready"], check=True)

    # `k8s status --wait-ready` returns as soon as one node is ready, but Cilium, CoreDNS, and
    # storage may still be initializing — wait for each component to finish
    for res in K8S_COMPONENTS:
        exists = subprocess.run(
            ["sudo", "k8s", "kubectl", "-n", "kube-system", "get", res],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if exists.returncode != 0:
            logger.info(f"Skipping rollout status for missing {res}")
            continue
        subprocess.run(
            ["sudo", "k8s", "kubectl", "-n", "kube-system", "rollout", "status", res]
            + ["--timeout=5m"],
            check=True,
        )

    _ensure_default_storage_class()

    # Register the cluster as a client-side cloud, then bootstrap a dedicated controller on it.
    subprocess.run(["mkdir", "-p", str(pathlib.Path.home() / ".kube")], check=True)
    kubeconfig = subprocess.check_output(["sudo", "k8s", "config"]).decode()
    with open(str(pathlib.Path.home() / ".kube" / "config"), "w") as f:
        f.write(kubeconfig)

    juju.cli("add-k8s", K8S_CLOUD_NAME, "--client", stdin=kubeconfig, include_model=False)

    logger.info(f"Bootstrapping Juju controller {K8S_CONTROLLER_NAME} on cloud {K8S_CLOUD_NAME}")
    juju.cli("bootstrap", K8S_CLOUD_NAME, K8S_CONTROLLER_NAME, include_model=False)


def _destroy_canonical_k8s_controller(juju: jubilant.Juju) -> None:
    """Destroy the k8s controller, drop the client cloud, and uninstall packages."""
    try:
        juju.cli(
            "destroy-controller",
            K8S_CONTROLLER_NAME,
            "--destroy-all-models",
            "--destroy-storage",
            "--force",
            "--no-prompt",
            include_model=False,
        )
    except Exception as e:
        logger.warning(f"Could not destroy controller {K8S_CONTROLLER_NAME}: {e}")
    try:
        juju.cli("remove-cloud", K8S_CLOUD_NAME, "--client", include_model=False)
    except Exception as e:
        logger.warning(f"Could not remove client cloud {K8S_CLOUD_NAME}: {e}")
    subprocess.run(["sudo", "snap", "remove", "--purge", "k8s"], check=True)
    subprocess.run(["sudo", "snap", "remove", "--purge", "kubectl"], check=True)


@pytest.fixture(scope="module")
def k8s_controller(lxd_controller: str, juju: jubilant.Juju, substrate: Substrate):
    """Provide a dedicated Canonical K8s controller for cross-model tests; return its name."""
    if substrate == Substrate.K8S:
        yield ""
        return

    existing = _find_k8s_controller(juju)
    if existing:
        yield existing
        return

    try:
        _bootstrap_canonical_k8s_controller(juju)
    except subprocess.CalledProcessError as e:
        pytest.exit(str(e))

    # `juju bootstrap` makes the new controller current; switch back so bare-model operations on
    # the `juju` fixture keep targeting the VM controller.
    if lxd_controller:
        juju.cli("switch", lxd_controller, include_model=False)

    yield K8S_CONTROLLER_NAME

    _destroy_canonical_k8s_controller(juju)


@pytest.fixture(scope="module")
def juju_k8s_model(arch: str, k8s_controller: str, substrate: Substrate, model_name: str):
    if substrate == Substrate.K8S:
        juju_k8s = jubilant.Juju(model=model_name)
        juju_k8s.wait_timeout = 1000
        yield juju_k8s
    else:
        # temp_model uses the controller's default (k8s) cloud; `.model` is `<controller>:<model>`,
        # which is exactly the controller-qualified ref cross-controller offers/consume need.
        with jubilant.temp_model(controller=k8s_controller) as juju_k8s:
            juju_k8s.wait_timeout = 1000
            juju_k8s.cli("set-model-constraints", f"arch={arch}")
            yield juju_k8s
