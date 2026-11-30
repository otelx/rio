#!/usr/bin/env python3
"""Exercise chart lifecycle against a private disposable kind cluster."""
import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import socket
import ssl
import subprocess
import time
import urllib.request
import uuid

import yaml

ROOT = Path(__file__).resolve().parents[1]


def run(*args, check=True, **kwargs):
    result = subprocess.run(
        list(map(str, args)), capture_output=True, text=True, **kwargs
    )
    if check and result.returncode:
        # Inputs can contain certificate data. Report the operation, never its body.
        raise RuntimeError(f"{args[0]} {args[1]} failed: {result.stderr[:2000]}")
    return result


def wait(check, description, timeout=180):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(2)
    raise RuntimeError("Timed out: " + description)


class Suite:
    def __init__(self):
        self.cluster = os.environ.get(
            "CLUSTER_NAME", "rio-helm-" + uuid.uuid4().hex[:8]
        )
        if (
            not re.fullmatch(r"[a-z0-9]([-a-z0-9]*[a-z0-9])?", self.cluster)
            or len(self.cluster) > 50
        ):
            raise ValueError("Invalid CLUSTER_NAME")
        self.kind = os.environ.get("KIND", "kind")
        self.helm_binary = os.environ.get("HELM", "helm")
        self.directory = ROOT / ".artifacts/helm-e2e" / self.cluster
        self.directory.mkdir(parents=True, exist_ok=False)
        self.kubeconfig = self.directory / "kubeconfig"
        # Even kind and Helm receive an explicit private kubeconfig.
        self.env = dict(os.environ, KUBECONFIG=str(self.kubeconfig))
        self.namespace = "operators-example"
        self.operator = os.environ.get(
            "OPERATOR_IMAGE", "ghcr.io/otelx/rio/operator:dev"
        )
        self.payload = os.environ.get(
            "PAYLOAD_IMAGE", "ghcr.io/otelx/rio/instrumentation:dev"
        )
        self.release = "evaluation"
        self.chart = ROOT / "charts/rio"
        self.values = {
            "image": self.image(self.operator),
            "policy": {"image": self.image(self.payload)},
            "lifecycle": {"timeoutSeconds": 20},
        }

    @staticmethod
    def image(reference):
        if "@" in reference:
            repository, digest = reference.split("@", 1)
            return {"repository": repository, "digest": digest}
        repository, separator, tag = reference.rpartition(":")
        if not separator or "/" in tag:
            raise ValueError("Explicit image tag or digest required")
        return {"repository": repository, "tag": tag}

    def k(self, *args, **kwargs):
        return run(
            "kubectl", "--kubeconfig", self.kubeconfig, *args, env=self.env, **kwargs
        )

    def get(self, resource, name, namespace=None):
        args = ["get", resource, name, "-o", "json", "--ignore-not-found"]
        if namespace:
            args.extend(["-n", namespace])
        output = self.k(*args).stdout
        return json.loads(output) if output.strip() else None

    def helm(self, action, *, parent=False, check=True, extra=()):
        values = self.directory / "values.yaml"
        values.write_text(
            yaml.safe_dump({"rio": self.values} if parent else self.values)
        )
        values.chmod(0o600)
        args = [self.helm_binary, action, self.release]
        if action in ("install", "upgrade"):
            args.extend([self.chart, "-f", values])
        args.extend(
            [
                "--namespace",
                self.namespace,
                "--kubeconfig",
                self.kubeconfig,
                "--timeout",
                "90s",
            ]
        )
        if action == "install":
            args.append("--create-namespace")
        if action in ("install", "upgrade"):
            args.append("--wait")
        result = run(*args, *extra, check=check, env=self.env)
        if not check and result.returncode == 0:
            raise RuntimeError("Expected Helm failure: " + action)
        return result

    def policy_ready(self):
        def ready():
            policy = self.get("instrumentation", "cluster")
            return (
                policy
                and policy.get("status", {}).get("phase") == "Ready"
                and policy["status"].get("observedGeneration")
                == policy["metadata"]["generation"]
            )

        wait(ready, "policy Ready for current generation")

    def instrumented(self, enabled):
        def ready():
            deployment = self.get("deployment", "hello", "applications")
            spec = deployment["spec"]["template"]
            raw = (
                spec.get("metadata", {})
                .get("annotations", {})
                .get("rio.otelx.github.io/configuration", "{}")
            )
            configured = json.loads(raw).get("enabled", False)
            status = deployment.get("status", {})
            pods = json.loads(
                self.k(
                    "get", "pods", "-n", "applications", "-l", "app=hello", "-o", "json"
                ).stdout
            )["items"]
            active = [p for p in pods if not p["metadata"].get("deletionTimestamp")]
            if not active:
                return False
            expected = os.environ.get(
                "EXPECT_DELIVERY",
                (
                    "imageVolume"
                    if os.environ.get("IMAGE_VOLUME_ENABLED") == "true"
                    else "initContainer"
                ),
            )
            for pod in active:
                annotations = pod["metadata"].get("annotations", {})
                injected = bool(annotations.get("rio.otelx.github.io/applied-revision"))
                if injected != enabled:
                    return False
                if (
                    enabled
                    and annotations.get("rio.otelx.github.io/delivery") != expected
                ):
                    return False
                if not enabled and any(
                    v["name"] == "rio-payload" for v in pod["spec"].get("volumes", [])
                ):
                    return False
            return (
                configured == enabled
                and status.get("observedGeneration")
                == deployment["metadata"]["generation"]
                and status.get("updatedReplicas", 0) == 1
                and status.get("availableReplicas", 0) == 1
                and status.get("replicas", 0) == 1
            )

        wait(ready, "application instrumentation=" + str(enabled), timeout=300)

    @contextlib.contextmanager
    def forward(self, target, namespace, remote):
        log = self.directory / ("forward-" + uuid.uuid4().hex + ".log")
        with log.open("w") as output:
            process = subprocess.Popen(
                [
                    "kubectl",
                    "--kubeconfig",
                    str(self.kubeconfig),
                    "-n",
                    namespace,
                    "port-forward",
                    "--address=127.0.0.1",
                    target,
                    ":" + str(remote),
                ],
                stdout=output,
                stderr=subprocess.STDOUT,
                env=self.env,
            )
            try:
                match = None

                def connected():
                    nonlocal match
                    match = re.search(r"127\.0\.0\.1:(\d+) ->", log.read_text())
                    return match is not None

                wait(connected, "port-forward", timeout=30)
                yield int(match[1])
            finally:
                process.terminate()
                process.wait(timeout=10)

    def trace(self, enabled):
        marker = uuid.uuid4().hex
        trace = uuid.uuid4().hex
        with self.forward("deployment/hello", "applications", 8080) as port:
            request = urllib.request.Request(
                f"http://127.0.0.1:{port}/work/{marker}",
                headers={"traceparent": f"00-{trace}-0123456789abcdef-01"},
            )
            with urllib.request.urlopen(request, timeout=10) as response:
                assert response.status == 200

        def received():
            logs = self.k("logs", "-n", "telemetry", "deployment/collector").stdout
            return (
                trace in logs
                and marker in logs
                and re.search(r"Kind\s*:\s*Server", logs)
                and "hello" in logs
            )

        if enabled:
            wait(received, "fresh OTLP server span received by Collector", timeout=90)
        else:
            time.sleep(10)
            assert not received(), "Uninstrumented negative control exported a span"

    def tls_fingerprint(self):
        secret = self.get("secret", self.release + "-rio-tls", self.namespace)
        import base64

        return hashlib.sha256(base64.b64decode(secret["data"]["tls.crt"])).hexdigest()

    def authority(self):
        secret = self.get("secret", "rio-snapshot-authority", self.namespace)
        return hashlib.sha256(
            json.dumps(secret["data"], sort_keys=True).encode()
        ).hexdigest()

    def renew(self):
        old = self.tls_fingerprint()
        old_ca = self.get("secret", self.release + "-rio-tls", self.namespace)["data"][
            "ca.crt"
        ]
        self.values["webhook"] = {"tls": {"renewalToken": "integration-renewal"}}
        self.helm("upgrade")
        assert old != self.tls_fingerprint(), "Leaf certificate did not renew"
        import base64

        secret = self.get("secret", self.release + "-rio-tls", self.namespace)
        assert old_ca == secret["data"]["ca.crt"], "Leaf renewal changed the CA"
        webhook = self.get("mutatingwebhookconfiguration", self.release + "-rio")
        assert webhook["webhooks"][0]["clientConfig"]["caBundle"] == old_ca
        ca = base64.b64decode(secret["data"]["ca.crt"]).decode()
        expected = ssl.PEM_cert_to_DER_cert(
            base64.b64decode(secret["data"]["tls.crt"]).decode()
        )
        context = ssl.create_default_context(cadata=ca)
        with self.forward(
            "deployment/" + self.release + "-rio", self.namespace, 9443
        ) as port:

            def activated():
                with socket.create_connection(("127.0.0.1", port), timeout=5) as raw:
                    with context.wrap_socket(
                        raw, server_hostname=f"{self.release}-rio.{self.namespace}.svc"
                    ) as connection:
                        return connection.getpeercert(binary_form=True) == expected

            wait(
                activated,
                "renewed certificate served on a fresh TLS connection",
                timeout=180,
            )

    def execute(self):
        assert (
            self.cluster not in run(self.kind, "get", "clusters").stdout.splitlines()
        ), "Refusing existing cluster"
        config = self.directory / "kind.yaml"
        image_volume = os.environ.get("IMAGE_VOLUME_ENABLED", "false")
        if image_volume not in ("true", "false"):
            raise ValueError("IMAGE_VOLUME_ENABLED must be true or false")
        config.write_text(
            "kind: Cluster\napiVersion: kind.x-k8s.io/v1alpha4\nfeatureGates:\n  ImageVolume: "
            + image_volume
            + "\nnodes:\n  - role: control-plane\n"
        )
        run(
            self.kind,
            "create",
            "cluster",
            "--name",
            self.cluster,
            "--image",
            os.environ.get("NODE_IMAGE", "kindest/node:v1.35.0"),
            "--config",
            config,
            "--kubeconfig",
            self.kubeconfig,
            "--wait",
            "180s",
            env=self.env,
        )
        app = json.loads(
            (ROOT / "scripts/telemetry/fixtures/node/fixture.json").read_text()
        )["images"]["glibc"]
        collector = "otel/opentelemetry-collector-contrib:0.163.2"
        run("docker", "pull", collector)
        run("docker", "pull", app)
        # A local tag allows kind image loading without a Docker digest-reference ambiguity.
        run("docker", "tag", app, "rio-helm-application:validation")
        architecture = run(
            "docker", "version", "--format", "{{.Server.Arch}}"
        ).stdout.strip()
        archive = self.directory / "images.tar"
        run(
            "docker",
            "image",
            "save",
            "--platform=linux/" + architecture,
            "--output",
            archive,
            self.operator,
            self.payload,
            collector,
            "rio-helm-application:validation",
        )
        run(self.kind, "load", "image-archive", "--name", self.cluster, archive)
        archive.unlink()
        print("Testing disabled parent, including native CRD installation", flush=True)
        parent = self.directory / "parent"
        shutil.copytree(ROOT / "examples/helm/parent", parent)
        shutil.copytree(ROOT / "charts/rio", parent / "charts/rio")
        # A parent-owned resource must survive every child lifecycle operation.
        (parent / "templates").mkdir()
        (parent / "templates/unrelated.yaml").write_text(
            "apiVersion: v1\nkind: ConfigMap\nmetadata:\n"
            "  name: unrelated-parent-component\ndata:\n  marker: keep-me\n"
        )
        self.chart = parent
        self.values["enabled"] = False
        self.helm("install", parent=True)
        assert self.get("configmap", "unrelated-parent-component", self.namespace)
        assert self.get("crd", "instrumentations.rio.otelx.github.io") is None
        assert self.get("clusterrole", "rio-operator") is None
        assert not self.k(
            "get", "deployment", "-n", self.namespace, "-o", "name"
        ).stdout.strip()
        self.values["enabled"] = True
        self.helm("upgrade", parent=True, check=False)
        assert self.get("deployment", "evaluation-rio", self.namespace) is None
        self.k("apply", "-f", ROOT / "charts/rio/crds/instrumentations.yaml")
        self.k(
            "wait",
            "--for=condition=Established",
            "crd/instrumentations.rio.otelx.github.io",
            "--timeout=60s",
        )
        self.helm("upgrade", parent=True)
        self.helm("uninstall")
        self.chart = ROOT / "charts/rio"
        self.values["enabled"] = True
        print(
            "Testing standalone TLS, external policy ownership, and clean telemetry baseline",
            flush=True,
        )
        self.helm("install")
        authority = self.authority()
        tls = self.tls_fingerprint()
        app_yaml = (
            (ROOT / "examples/helm/applications.yaml")
            .read_text()
            .replace(app, "rio-helm-application:validation")
        )
        self.k("apply", "-f", "-", input=app_yaml)
        self.k(
            "rollout",
            "status",
            "deployment/collector",
            "-n",
            "telemetry",
            "--timeout=180s",
        )
        self.k(
            "rollout",
            "status",
            "deployment/hello",
            "-n",
            "applications",
            "--timeout=180s",
        )
        self.trace(False)
        print(
            "Testing unavailable trusted webhook blocks policy application", flush=True
        )
        import base64

        rendered = run(
            self.helm_binary,
            "template",
            "untrusted",
            ROOT / "charts/rio",
            "--kube-version",
            "1.35.0",
        ).stdout
        other = next(
            d
            for d in yaml.safe_load_all(rendered)
            if d and d["kind"] == "MutatingWebhookConfiguration"
        )
        wrong_ca = base64.b64decode(
            other["webhooks"][0]["clientConfig"]["caBundle"]
        ).decode()
        self.values["webhook"] = {
            "tls": {
                "mode": "external",
                "secretName": self.release + "-rio-tls",
                "caBundle": wrong_ca,
            }
        }
        self.helm("upgrade", check=False)
        assert self.get("instrumentation", "cluster") is None
        assert self.get("deployment", self.release + "-rio", self.namespace)
        self.values.pop("webhook")
        self.helm("upgrade")
        spec = yaml.safe_load((ROOT / "examples/helm/standalone.yaml").read_text())[
            "policy"
        ]
        external = {
            "apiVersion": "rio.otelx.github.io/v1alpha1",
            "kind": "Instrumentation",
            "metadata": {"name": "cluster"},
            "spec": {
                "image": self.payload,
                **{k: v for k, v in spec.items() if k != "create"},
            },
        }
        self.k("apply", "-f", "-", input=yaml.safe_dump(external))
        self.policy_ready()
        self.helm("uninstall", check=False)
        assert self.get("deployment", self.release + "-rio", self.namespace)
        self.k("delete", "instrumentation", "cluster", "--wait=true", "--timeout=180s")
        self.instrumented(False)
        # A failed pre-delete hook leaves Helm's release in uninstalling state.
        # Finish that operation before starting another install/upgrade.
        self.helm("uninstall")
        print(
            "Testing chart policy, actual admission/injection and OTLP reception",
            flush=True,
        )
        self.values["policy"].update(spec)
        self.values["policy"]["env"] = [{"name": "OTEL_SERVICE_NAME", "value": "hello"}]
        self.helm("install")
        self.policy_ready()
        self.instrumented(True)
        self.trace(True)
        tls = self.tls_fingerprint()
        self.helm("upgrade")
        assert tls == self.tls_fingerprint(), "Unrelated upgrade regenerated TLS"
        assert authority == self.authority()
        print("Testing policy update, rollback and certificate activation", flush=True)
        previous = json.loads(
            run(
                self.helm_binary,
                "history",
                self.release,
                "-n",
                self.namespace,
                "--kubeconfig",
                self.kubeconfig,
                "-o",
                "json",
                env=self.env,
            ).stdout
        )[-1]["revision"]
        self.values["policy"]["rules"][0]["action"] = "Skip"
        self.helm("upgrade")
        self.policy_ready()
        self.instrumented(False)
        run(
            self.helm_binary,
            "rollback",
            self.release,
            str(previous),
            "-n",
            self.namespace,
            "--kubeconfig",
            self.kubeconfig,
            "--wait",
            "--timeout",
            "90s",
            env=self.env,
        )
        self.values["policy"]["rules"][0]["action"] = "Inject"
        self.policy_ready()
        self.instrumented(True)
        self.renew()
        assert authority == self.authority(), "Certificate renewal rotated authority"
        self.trace(True)
        print("Testing external TLS Secret ownership", flush=True)
        import base64

        secret = self.get("secret", self.release + "-rio-tls", self.namespace)
        self.values["webhook"] = {
            "tls": {
                "mode": "external",
                "secretName": self.release + "-rio-tls",
                "caBundle": base64.b64decode(secret["data"]["ca.crt"]).decode(),
            }
        }
        self.helm("upgrade")
        self.trace(True)
        self.values["webhook"] = {"tls": {"renewalToken": "integration-renewal"}}
        self.helm("upgrade")
        print(
            "Testing blocked finalization retains controller and allows retry",
            flush=True,
        )
        self.k(
            "patch",
            "instrumentation",
            "cluster",
            "--type=merge",
            "-p",
            json.dumps(
                {
                    "spec": {"rules": self.values["policy"]["rules"] * 2},
                    "metadata": {
                        "finalizers": [
                            "rio.otelx.github.io/remove-instrumentation",
                            "example.com/test-hold",
                        ]
                    },
                }
            ),
        )
        wait(
            lambda: self.get("instrumentation", "cluster")
            .get("status", {})
            .get("phase")
            == "Invalid",
            "invalid desired policy observed",
        )
        self.helm("uninstall", check=False)
        assert self.get("deployment", self.release + "-rio", self.namespace)
        policy = self.get("instrumentation", "cluster")
        assert policy["metadata"]["finalizers"] == [
            "example.com/test-hold"
        ], "Controller cleanup did not finish"
        # Remove only the synthetic test-owned hold AFTER RIO completed finalization.
        self.k(
            "patch",
            "instrumentation",
            "cluster",
            "--type=json",
            "-p",
            '[{"op":"remove","path":"/metadata/finalizers/0"}]',
        )
        self.instrumented(False)
        self.helm("uninstall")
        assert self.get("deployment", self.release + "-rio", self.namespace) is None
        assert self.get("mutatingwebhookconfiguration", self.release + "-rio") is None
        assert self.get("crd", "instrumentations.rio.otelx.github.io")
        assert authority == self.authority()
        print("Testing enabled parent and accidental disable retention", flush=True)
        self.chart = parent
        self.release = "platform"
        self.helm("install", parent=True)
        self.policy_ready()
        self.instrumented(True)
        self.values["enabled"] = False
        self.helm("upgrade", parent=True)
        assert self.get("deployment", "platform-rio", self.namespace)
        assert self.get("serviceaccount", "platform-rio", self.namespace)
        assert self.get("mutatingwebhookconfiguration", "platform-rio")
        assert self.get("clusterrole", "rio-operator")
        self.values["enabled"] = True
        self.helm("upgrade", parent=True)
        assert authority == self.authority()
        print(
            "Testing parent-preserving decommission and failed cleanup retry",
            flush=True,
        )
        unrelated = self.get("configmap", "unrelated-parent-component", self.namespace)
        unrelated_uid = unrelated["metadata"]["uid"]
        # A decommission upgrade must leave the controller available if policy
        # finalization cannot finish. This hold belongs only to the test.
        self.k(
            "patch",
            "instrumentation",
            "cluster",
            "--type=merge",
            "-p",
            json.dumps(
                {
                    "metadata": {
                        "finalizers": [
                            "rio.otelx.github.io/remove-instrumentation",
                            "example.com/test-hold",
                        ]
                    }
                }
            ),
        )
        self.values["policy"]["create"] = False
        self.values["lifecycle"]["decommission"] = True
        self.helm("upgrade", parent=True, check=False)
        assert self.get("deployment", "platform-rio", self.namespace)
        policy = self.get("instrumentation", "cluster")
        assert policy["metadata"]["finalizers"] == ["example.com/test-hold"]
        self.instrumented(False)
        self.k(
            "patch",
            "instrumentation",
            "cluster",
            "--type=json",
            "-p",
            '[{"op":"remove","path":"/metadata/finalizers/0"}]',
        )
        self.helm("upgrade", parent=True)
        assert self.get("instrumentation", "cluster") is None
        self.assert_parent_preserved(unrelated_uid)
        for resource, name, namespace in (
            ("deployment", "platform-rio", self.namespace),
            ("service", "platform-rio", self.namespace),
            ("secret", "platform-rio-tls", self.namespace),
            ("serviceaccount", "platform-rio", self.namespace),
            ("mutatingwebhookconfiguration", "platform-rio", None),
            ("clusterrole", "rio-operator", None),
            ("clusterrolebinding", "platform-rio", None),
            ("role", "platform-rio", self.namespace),
            ("rolebinding", "platform-rio", self.namespace),
        ):
            wait(
                lambda: self.get(resource, name, namespace) is None,
                resource + " removed",
            )
        # Only after successful cleanup may Helm remove the child and its
        # lifecycle RBAC; the parent release and unrelated resources remain.
        self.values["enabled"] = False
        self.helm("upgrade", parent=True)
        self.assert_parent_preserved(unrelated_uid)
        for resource in ("serviceaccount", "role", "rolebinding", "configmap"):
            suffix = "-policy" if resource == "configmap" else ""
            assert (
                self.get(resource, "platform-rio-lifecycle" + suffix, self.namespace)
                is None
            )
        for resource in ("clusterrole", "clusterrolebinding"):
            assert self.get(resource, "platform-rio-lifecycle") is None
        assert self.get("crd", "instrumentations.rio.otelx.github.io")
        self.instrumented(False)
        assert self.get("deployment", "platform-rio", self.namespace) is None
        assert authority == self.authority()
        self.trace(False)
        self.helm("uninstall")
        print("Helm lifecycle integration passed", flush=True)

    def assert_parent_preserved(self, uid):
        unrelated = self.get("configmap", "unrelated-parent-component", self.namespace)
        assert unrelated["metadata"]["uid"] == uid, "Parent resource was replaced"
        assert unrelated["data"]["marker"] == "keep-me"
        status = json.loads(
            run(
                self.helm_binary,
                "status",
                self.release,
                "-n",
                self.namespace,
                "--kubeconfig",
                self.kubeconfig,
                "-o",
                "json",
                env=self.env,
            ).stdout
        )
        assert status["info"]["status"] == "deployed", "Parent release is not deployed"


def main():
    os.umask(0o077)
    suite = Suite()
    success = False
    try:
        suite.execute()
        success = True
    finally:
        if success and os.environ.get("KEEP_CLUSTER", "false") != "true":
            run(suite.kind, "delete", "cluster", "--name", suite.cluster, env=suite.env)
        else:
            print(
                f"Private cluster retained: {suite.cluster}; kubeconfig: {suite.kubeconfig}",
                flush=True,
            )


if __name__ == "__main__":
    main()
