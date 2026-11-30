"""Public chart contracts; requires Helm and PyYAML, never a Kubernetes context."""

import base64
import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import unittest

try:
    import yaml
except ImportError:
    yaml = None

ROOT = Path(__file__).resolve().parents[2]
HELM = os.environ.get("HELM") or shutil.which("helm")
if not HELM and (ROOT / ".artifacts/bin/helm").exists():
    HELM = str(ROOT / ".artifacts/bin/helm")


@unittest.skipUnless(HELM and yaml, "Helm and PyYAML required (make helm-test)")
class ChartTests(unittest.TestCase):
    def helm(self, *args, ok=True):
        result = subprocess.run(
            [HELM, *map(str, args)], cwd=ROOT, capture_output=True, text=True
        )
        self.assertEqual(result.returncode == 0, ok, result.stderr)
        return result.stdout if ok else result.stderr

    def render(self, values=None, release="evaluation", namespace="operators"):
        with tempfile.TemporaryDirectory(dir=ROOT / ".artifacts") as directory:
            values_file = Path(directory) / "values.yaml"
            values_file.write_text(yaml.safe_dump(values or {}))
            return [
                d
                for d in yaml.safe_load_all(
                    self.helm(
                        "template",
                        release,
                        "charts/rio",
                        "--namespace",
                        namespace,
                        "--include-crds",
                        "--kube-version",
                        "1.35.0",
                        "-f",
                        values_file,
                    )
                )
                if d
            ]

    def test_crd_matches_source(self):
        self.assertEqual(
            (ROOT / "config/crd.yaml").read_bytes(),
            (ROOT / "charts/rio/crds/instrumentations.yaml").read_bytes(),
        )

    def test_runtime_and_references(self):
        docs = self.render()
        deployment = next(d for d in docs if d["kind"] == "Deployment")
        spec = deployment["spec"]
        self.assertEqual(spec["replicas"], 1)
        self.assertEqual(spec["strategy"]["type"], "Recreate")
        pod = spec["template"]["spec"]
        self.assertEqual(pod["containers"][0]["args"], ["--namespace=operators"])
        self.assertEqual(pod["serviceAccountName"], "evaluation-rio")
        self.assertEqual(
            pod["containers"][0]["readinessProbe"]["httpGet"]["path"], "/readyz"
        )
        webhook = next(d for d in docs if d["kind"] == "MutatingWebhookConfiguration")[
            "webhooks"
        ][0]
        self.assertEqual(
            webhook["clientConfig"]["service"]["name"], deployment["metadata"]["name"]
        )
        self.assertEqual(webhook["clientConfig"]["service"]["namespace"], "operators")
        self.assertEqual(webhook["failurePolicy"], "Ignore")
        self.assertIn(
            "operators", webhook["namespaceSelector"]["matchExpressions"][0]["values"]
        )
        self.assertFalse(any(d["kind"] == "Instrumentation" for d in docs))
        retained = {"Deployment", "MutatingWebhookConfiguration", "Secret", "Service"}
        for doc in docs:
            if doc["kind"] in retained:
                self.assertEqual(
                    doc["metadata"]["annotations"]["helm.sh/resource-policy"], "keep"
                )

    def test_certificate_bundle_and_hostname(self):
        docs = self.render(
            {"fullnameOverride": "custom-name"}, namespace="custom-system"
        )
        secret = next(d for d in docs if d["kind"] == "Secret")
        webhook = next(d for d in docs if d["kind"] == "MutatingWebhookConfiguration")
        self.assertEqual(
            secret["data"]["ca.crt"], webhook["webhooks"][0]["clientConfig"]["caBundle"]
        )
        with tempfile.TemporaryDirectory(dir=ROOT / ".artifacts") as directory:
            for key in ("ca.crt", "tls.crt"):
                (Path(directory) / key).write_bytes(
                    base64.b64decode(secret["data"][key])
                )
            result = subprocess.run(
                [
                    "openssl",
                    "verify",
                    "-CAfile",
                    str(Path(directory) / "ca.crt"),
                    "-verify_hostname",
                    "custom-name.custom-system.svc",
                    str(Path(directory) / "tls.crt"),
                ],
                capture_output=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_overrides_and_external_ownership(self):
        digest = "sha256:" + "a" * 64
        values = {
            "image": {"digest": digest},
            "policy": {
                "create": True,
                "image": {"digest": digest},
                "rules": [
                    {
                        "name": "apps",
                        "selector": {"namespaces": ["applications"]},
                        "action": "Inject",
                    }
                ],
            },
            "imagePullSecrets": [{"name": "registry"}],
            "fullnameOverride": "custom",
            "serviceAccount": {"create": False, "name": "provided"},
            "rbac": {"create": False},
            "tolerations": [{"key": "dedicated", "operator": "Exists"}],
            "podAnnotations": {"example.com/version": "one"},
        }
        docs = self.render(values)
        self.assertFalse(
            any(
                d["kind"] == "ServiceAccount" and d["metadata"]["name"] == "provided"
                for d in docs
            )
        )
        self.assertFalse(
            any(
                d["kind"] == "ClusterRole" and d["metadata"]["name"] == "rio-operator"
                for d in docs
            )
        )
        pod = next(d for d in docs if d["kind"] == "Deployment")["spec"]["template"][
            "spec"
        ]
        self.assertTrue(pod["containers"][0]["image"].endswith("@" + digest))
        self.assertEqual(pod["imagePullSecrets"], [{"name": "registry"}])
        self.assertEqual(pod["tolerations"], values["tolerations"])
        hook = next(
            d
            for d in docs
            if d["kind"] == "Job" and d["metadata"]["name"].endswith("-apply")
        )
        env = {
            v["name"]: v["value"]
            for v in hook["spec"]["template"]["spec"]["containers"][0]["env"]
        }
        self.assertEqual(env["RIO_POLICY_FILE"], "/policy/spec.json")
        config = next(d for d in docs if d["kind"] == "ConfigMap")
        self.assertTrue(
            json.loads(config["data"]["spec.json"])["image"].endswith("@" + digest)
        )
        resources = json.loads(env["RIO_RETAINED_RESOURCES"])
        self.assertFalse(
            any(r["resource"] in ("clusterroles", "serviceaccounts") for r in resources)
        )

    def test_large_policy_uses_mounted_configuration(self):
        values = {
            "policy": {
                "create": True,
                "rules": [
                    {
                        "name": "apps",
                        "selector": {"namespaces": ["applications"]},
                        "action": "Inject",
                    }
                ],
                "env": [
                    {"name": f"OTEL_EXTRA_{i}", "value": "a" * 3000} for i in range(100)
                ],
            }
        }
        docs = self.render(values)
        config = next(d for d in docs if d["kind"] == "ConfigMap")
        self.assertGreater(len(config["data"]["spec.json"]), 131072)
        apply = next(
            d
            for d in docs
            if d["kind"] == "Job" and d["metadata"]["name"].endswith("-apply")
        )
        pod = apply["spec"]["template"]["spec"]
        self.assertEqual(
            pod["volumes"][0]["configMap"]["name"], config["metadata"]["name"]
        )
        self.assertTrue(
            all(len(v["value"]) < 10000 for v in pod["containers"][0]["env"])
        )
        cleanup = next(
            d
            for d in docs
            if d["kind"] == "Job" and d["metadata"]["name"].endswith("-delete")
        )
        self.assertNotIn("volumes", cleanup["spec"]["template"]["spec"])

    def test_certificate_modes(self):
        docs = self.render(
            {
                "webhook": {
                    "tls": {
                        "mode": "external",
                        "secretName": "provided",
                        "caBundle": "example-ca",
                    }
                }
            }
        )
        self.assertFalse(any(d["kind"] == "Secret" for d in docs))
        docs = self.render(
            {
                "webhook": {
                    "tls": {
                        "mode": "certManager",
                        "certManager": {"issuerRef": {"name": "issuer"}},
                    }
                }
            }
        )
        cert = next(d for d in docs if d["kind"] == "Certificate")
        self.assertEqual(cert["spec"]["issuerRef"]["name"], "issuer")
        self.assertFalse(any(d["kind"] == "Secret" for d in docs))
        webhook = next(d for d in docs if d["kind"] == "MutatingWebhookConfiguration")
        self.assertEqual(
            webhook["metadata"]["annotations"]["cert-manager.io/inject-ca-from"],
            "operators/evaluation-rio",
        )

    def test_decommission_uses_cleanup_hooks(self):
        docs = self.render({"lifecycle": {"decommission": True}})
        # Keep the controller rendered until the post-upgrade cleanup hook has
        # finalized the policy; disabling the dependency would skip that hook.
        self.assertTrue(any(d["kind"] == "Deployment" for d in docs))
        hooks = [d for d in docs if d["kind"] == "Job"]
        self.assertEqual(len(hooks), 2)
        for hook in hooks:
            pod = hook["spec"]["template"]["spec"]
            env = {v["name"]: v["value"] for v in pod["containers"][0]["env"]}
            self.assertEqual(env["RIO_HOOK_ACTION"], "delete")
            self.assertNotIn("RIO_POLICY_FILE", env)
            self.assertNotIn("volumes", pod)
            resources = json.loads(env["RIO_RETAINED_RESOURCES"])
            self.assertTrue(any(r["resource"] == "deployments" for r in resources))
            self.assertFalse(
                any(r["name"] == "rio-snapshot-authority" for r in resources)
            )
        error = self.helm(
            "template",
            "test",
            "charts/rio",
            "--kube-version",
            "1.35.0",
            "--set",
            "lifecycle.decommission=true,policy.create=true",
            "--set",
            "policy.rules[0].name=apps,policy.rules[0].action=Inject",
            "--set",
            "policy.rules[0].selector.namespaces[0]=applications",
            ok=False,
        )
        self.assertIn("lifecycle.decommission requires policy.create=false", error)

    def test_invalid_values(self):
        for argument in [
            "image.tag=latest",
            "image.digest=sha256:bad",
            "policy.create=true",
            "webhook.tls.mode=external",
            "serviceAccount.create=false",
            "nodeSelector.kubernetes\\.io/os=windows",
            "webhook.timeoutSeconds=31",
            "replicaCount=2",
            "securityContext.allowPrivilegeEscalation=true",
        ]:
            with self.subTest(argument=argument):
                error = self.helm(
                    "template", "test", "charts/rio", "--set", argument, ok=False
                )
                self.assertTrue("Error" in error or "error" in error)

    def test_parent_disabled_and_globals(self):
        with tempfile.TemporaryDirectory(dir=ROOT / ".artifacts") as directory:
            parent = Path(directory)
            shutil.copytree(ROOT / "examples/helm/parent", parent, dirs_exist_ok=True)
            (parent / "charts").mkdir()
            shutil.copytree(ROOT / "charts/rio", parent / "charts/rio")
            output = self.helm("template", "platform", parent, "--include-crds")
            self.assertEqual(list(yaml.safe_load_all(output)), [])
            output = self.helm(
                "template",
                "other-name",
                parent,
                "--namespace",
                "different-system",
                "--include-crds",
                "--kube-version",
                "1.35.0",
                "--set",
                "rio.enabled=true",
                "--set",
                "global.region=example",
            )
            docs = [d for d in yaml.safe_load_all(output) if d]
            self.assertTrue(any(d["kind"] == "CustomResourceDefinition" for d in docs))
            deployment = next(d for d in docs if d["kind"] == "Deployment")
            self.assertEqual(deployment["metadata"]["name"], "other-name-rio")
            self.assertEqual(deployment["metadata"]["namespace"], "different-system")

    def test_missing_crd_upgrade_has_actionable_error(self):
        error = self.helm(
            "template",
            "platform",
            "charts/rio",
            "--kube-version",
            "1.35.0",
            "--is-upgrade",
            ok=False,
        )
        self.assertIn("RIO CRD is missing", error)
        self.helm(
            "template",
            "platform",
            "charts/rio",
            "--kube-version",
            "1.35.0",
            "--is-upgrade",
            "--api-versions",
            "rio.otelx.github.io/v1alpha1",
        )

    def test_parent_enforces_kubernetes_range_only_when_enabled(self):
        with tempfile.TemporaryDirectory(dir=ROOT / ".artifacts") as directory:
            parent = Path(directory)
            shutil.copytree(ROOT / "examples/helm/parent", parent, dirs_exist_ok=True)
            shutil.copytree(ROOT / "charts/rio", parent / "charts/rio")
            for version in ("1.34.0", "1.35.0", "1.35.3", "1.36.0"):
                args = ["template", "platform", parent, "--kube-version", version]
                with self.subTest(version=version):
                    disabled = self.helm(*args, "--include-crds")
                    self.assertEqual(list(yaml.safe_load_all(disabled)), [])
                    supported = version.startswith("1.35.")
                    output = self.helm(*args, "--set", "rio.enabled=true", ok=supported)
                    if supported:
                        self.assertIn("kind: Deployment", output)
                    else:
                        self.assertIn(
                            "RIO requires Kubernetes >=1.35.0-0 <1.36.0-0", output
                        )
                        self.assertIn("detected v" + version, output)

    def test_package(self):
        with tempfile.TemporaryDirectory(dir=ROOT / ".artifacts") as directory:
            self.helm("package", "charts/rio", "--destination", directory)
            with tarfile.open(Path(directory) / "rio-0.1.0.tgz") as archive:
                names = archive.getnames()
                self.assertIn("rio/values.schema.json", names)
                self.assertIn("rio/crds/instrumentations.yaml", names)
                self.assertIn("rio/LICENSE", names)
                self.assertFalse(any(n.endswith((".key", ".crt")) for n in names))


if __name__ == "__main__":
    unittest.main()
