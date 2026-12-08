# Install RIO with Helm

RIO is experimental. This chart preserves the [compatibility boundaries](compatibility.md), including Kubernetes 1.35, Linux amd64/arm64, one operator replica with Recreate strategy, the singleton cluster-scoped `Instrumentation/cluster`, supported workload update strategies, and fail-open webhook transport behavior. It does not establish additional runtime, security-profile, signal, or cross-release compatibility. CI runs chart contracts with Helm 3 and Helm 4, lifecycle tests with Helm 3 on both architectures and delivery modes, and a Helm 4 lifecycle lane on amd64 with init-container delivery. Exact CI Helm versions are pinned in the workflows through `azure/setup-helm`; Renovate updates those versions within each major and maintains the action's commit pin. The Kubernetes range is checked explicitly when RIO is enabled, including as a dependency; a disabled dependency does not restrict its parent's Kubernetes version.

## Availability and installation

Chart `0.1.0` and matching controller/payload `v0.1.0` are **not published by this contribution**. The commands using OCI below become available after maintainers merge, release the matching application images, and publish the chart. Alpha.3 images cannot run the lifecycle hooks or reload serving certificates. To evaluate source before publication, build both images from this checkout with `make images` and override both image references using `image.repository/tag` and `policy.image.repository/tag`. Load those images into your disposable cluster or push them to your own accessible registry.

Install from this checkout now, using accessible candidate images:

```bash
helm lint charts/rio --strict --kube-version 1.35.0
helm install rio ./charts/rio --namespace operators --create-namespace \
  --set image.repository=ghcr.io/otelx/rio/operator --set image.tag=dev \
  --set policy.image.repository=ghcr.io/otelx/rio/instrumentation --set policy.image.tag=dev \
  --wait --timeout 20m
```

After publication:

```bash
helm install rio oci://ghcr.io/otelx/rio/charts/rio --version 0.1.0 \
  --namespace operators --create-namespace --wait --timeout 20m
```

Run as a trusted cluster administrator. The chart creates workload-changing cluster RBAC, admission configuration, and a CRD. No application namespaces or Collector are created, and no policy is selected by default. Select applications explicitly; the operator namespace and Kubernetes system namespaces are always excluded, as are system-critical priority Pods. Keep telemetry infrastructure in a separate unselected namespace.

A second chart installation conflicts on fixed ClusterRole `rio-operator`; Helm's ownership error identifies the existing release and namespace. The policy and CRD names are also fixed. `fullnameOverride` changes release resources, not these singleton names. When supplying external RBAC, administrators must enforce the singleton themselves. An existing script-based webhook is detected and installation fails with migration instructions.

## Configure applications and verify traces

The [complete example](../examples/helm/applications.yaml) creates namespaces `applications` and `telemetry`, an ordinary OpenTelemetry Collector with an OTLP HTTP/protobuf receiver and debug trace exporter, and a Node.js HTTP service. The [standalone values](../examples/helm/standalone.yaml) select only `applications` and enable traces. No other injector should select the same workloads: disable overlapping injection selectors/annotations in any other installed instrumentation system before enabling RIO. Coexistence remains unvalidated.

```bash
kubectl apply -f examples/helm/applications.yaml
helm upgrade rio ./charts/rio --namespace operators --reuse-values \
  -f examples/helm/standalone.yaml --wait --timeout 20m
kubectl rollout status deployment/hello -n applications --timeout=5m
kubectl get instrumentation cluster -o yaml
kubectl port-forward -n applications deployment/hello 8080:8080
```

In another terminal, send a request with a fresh marker and known W3C trace identity:

```bash
trace_id=$(openssl rand -hex 16)
span_id=$(openssl rand -hex 8)
curl -H "traceparent: 00-${trace_id}-${span_id}-01" "http://localhost:8080/work/${trace_id}"
printf 'Find this trace ID in Collector output: %s\n' "$trace_id"
kubectl logs -n telemetry deployment/collector --since=5m
```

Verify a fresh server span with that trace ID, a nonzero span ID, the request path, successful HTTP status, timestamps from this request, and the expected application service resource. Merely seeing Ready Pods, loaded agents, or policy phase Ready does not prove telemetry delivery. A Collector outage can leave all of those healthy. Check DNS, network access, endpoint/protocol, batching delay, sampling, and Collector errors when the marker is missing. The automated Helm integration check also includes an uninstrumented negative control, checks actual Pod injection/delivery annotations and removal of payload volumes, and asserts actual OTLP reception.

The base OTLP URL is `http://collector.telemetry.svc.cluster.local:4318`; RIO owns the `http/protobuf` protocol and exporter settings. Metrics and logs default off in the chart example. Their actual coverage depends on the bundled agents, runtime/framework, logging libraries, and image version; read the [signal matrix](compatibility.md#runtimes-and-signals). RIO exports application telemetry through the agents; it does not collect container stdout. Do not apply candidate signal guarantees to older alpha payloads.

## Values and ownership

[values.yaml](../charts/rio/values.yaml) is the complete interface; [values.schema.json](../charts/rio/values.schema.json) validates it. Unknown top-level values and invalid typed policy fields fail early. Helm's parent-supplied `global` object is accepted. Kubernetes scheduling/resource subobjects remain extensible and receive API-server validation.

| Values | Behavior |
| --- | --- |
| `image.repository`, `tag`, `digest`, `pullPolicy` | Explicit compatible operator version; a nonempty SHA-256 digest takes precedence over tag. `latest` is rejected. |
| `policy.image.repository`, `tag`, `digest` | Independently selectable payload, including digest pinning. Keep controller and payload from a compatible release, including rule overrides. |
| `imagePullSecrets` | Existing Secrets in the operator namespace, used by operator and hook Pods. For private payloads, configure pull credentials in selected application namespaces too. |
| `resources`, `lifecycle.resources` | Operator and short-lived lifecycle Job resource requests/limits. |
| `podSecurityContext`, `securityContext` | Nonroot operator/hook identity, seccomp, groups and container settings. Nonroot execution, dropped ALL capabilities, no privilege escalation, and a read-only root filesystem remain required. These values do not change injected application security requirements. |
| `nodeSelector`, `tolerations`, `affinity`, `topologySpreadConstraints`, `priorityClassName` | Operator and hook scheduling. Linux selection is required. Do not impose constraints that prevent cleanup Jobs scheduling. |
| `serviceAccount.create/name/annotations`, `rbac.create` | Supply operator ServiceAccount and operator RBAC externally if needed. Hook ServiceAccount/RBAC remain independently chart-managed because they must survive until pre-delete finishes. Refer to rendered RBAC for the exact required external permissions. |
| `nameOverride`, `fullnameOverride` | Stable resource names, limited to 40 characters to reserve suffix space. Never change installed identity to migrate a release. |
| `commonLabels/Annotations`, `podLabels/Annotations`, `webhook.annotations` | Metadata extension; required selectors, ownership, retention, and certificate annotations cannot be overridden. |
| `webhook.timeoutSeconds`, `webhook.tls.*` | Bounded admission timeout, generated/cert-manager/external certificate paths described below. Admission failure policy remains Ignore. |
| `policy.create` | False by default: manage `Instrumentation/cluster` yourself. True: hooks apply and own it after verifying webhook TLS and synchronization. |
| `policy.endpoint/signals/env/rules/timeoutSeconds/retryToken` | Real CRD configuration. Rules support exact application namespaces, workload selectors, Inject/Skip, and per-rule image/endpoint/signals/env overrides. Policy environment values can reference Secrets in application namespaces; do not put credentials in Helm values or release history. |
| `lifecycle.timeoutSeconds` | Hook deadline, default 900 seconds. Helm's timeout must exceed this plus scheduling/startup time; use 20 minutes by default. |
| `lifecycle.decommission` | False by default. With `enabled=true` and `policy.create=false`, the upgrade hook finalizes policy cleanup and removes retained RIO resources before a parent dependency is disabled. |

Required arguments, probes, ports, Secret mount, replica count, and Recreate strategy are intentionally fixed. The controller has no leader election. Additional replicas and changing these runtime contracts are unsupported. Parent `global` values do not implicitly replace image registries or telemetry endpoints.

For externally managed policies, apply a manifest matching [config/example.yaml](../config/example.yaml) after the operator is ready. Neither install nor upgrade adopts or updates a foreign policy. A chart-managed policy is created by a Job, outside Helm's ordinary resource deletion ordering, and carries `rio.otelx.github.io/helm-owner: NAMESPACE/RELEASE`. Hook input is mounted from a ConfigMap so larger policies do not encounter the operating system's per-environment-variable size limit; chart-managed policy JSON is subject to the ConfigMap's 1 MiB size limit. Changes use optimistic resource-version checks and preserve finalizers and status. Setting `policy.create=false` cleans up the previously chart-owned policy; it does not silently transfer an actively instrumenting policy to external ownership. Wait for that upgrade to finish before applying the external policy.

## Optional parent-chart dependency

The [minimal parent](../examples/helm/parent/Chart.yaml) uses an exact published version and the `rio.enabled` condition:

```yaml
dependencies:
  - name: rio
    version: 0.1.0
    repository: oci://ghcr.io/otelx/rio/charts
    condition: rio.enabled
```

After chart publication:

```bash
helm dependency update examples/helm/parent
helm install platform examples/helm/parent --namespace operators --create-namespace \
  --set rio.enabled=true --wait --timeout 20m
```

When enabling RIO for the first time in an **existing** parent release, install the CRD explicitly before the upgrade. Helm does not install a newly enabled dependency's native CRDs during an ordinary upgrade; the chart rejects that case before creating operator resources:

```bash
helm show crds oci://ghcr.io/otelx/rio/charts/rio --version 0.1.0 > rio-crds.yaml
kubectl apply -f rio-crds.yaml
kubectl wait --for=condition=Established crd/instrumentations.rio.otelx.github.io --timeout=60s
helm upgrade platform examples/helm/parent --namespace operators \
  --set rio.enabled=true --wait --timeout 20m
```

For offline upgrade rendering, pass `--is-upgrade --api-versions rio.otelx.github.io/v1alpha1` after verifying the target cluster's CRD separately.

Pin `helm show crds --version` to the exact dependency version. Review the exported CRD before applying it; for source evaluation before publication, use `kubectl apply -f charts/rio/crds/instrumentations.yaml` from the matching checkout instead.

Its default `rio.enabled=false` installs nothing from RIO, including no CRD or cluster-scoped RBAC/webhook. This relies on Helm removing the disabled dependency from the chart tree, and is tested with `--include-crds` rendering and a real installation. `enabled` is a dependency condition; Helm's native `crds/` processing does not inspect a standalone chart's `enabled=false` value. To suppress all resources, disable the dependency through the parent condition rather than installing a standalone disabled chart.

The parent release name and operator namespace are arbitrary. Application namespace selectors under `rio.policy.rules` remain independent. A parent chart's install/upgrade hooks must account for the child post-install hook if they require instrumentation before creating their own Pods; ordinary resources are submitted before post-install hooks, and the controller subsequently rolls supported selected workloads.

To remove RIO while preserving the parent release and its other components, use two upgrades with the same parent chart version and full production values. First, keep RIO enabled and request decommission:

```bash
helm upgrade platform examples/helm/parent --namespace operators \
  --reuse-values --set rio.enabled=true --set rio.policy.create=false \
  --set rio.lifecycle.decommission=true --wait --timeout 20m
```

The post-upgrade hook deletes only the release-owned policy, waits for controller finalization, then removes retained RIO webhook/controller resources. An external policy blocks decommission until its owner deletes it and cleanup finishes. A cleanup failure fails the upgrade and retains the controller; resolve the cause and retry this first command. Setting only `policy.create=false` removes the owned policy but keeps the operator running.

**Wait for the decommission upgrade to succeed before disabling or removing the dependency.** Then remove the remaining lifecycle RBAC/configuration by disabling it:

```bash
helm upgrade platform examples/helm/parent --namespace operators \
  --reuse-values --set rio.enabled=false --wait --timeout 20m
```

The parent release and unrelated resources stay installed. The CRD, operator namespace, recovery authority Secret, externally supplied ServiceAccount/RBAC/TLS, and externally managed application resources remain. Keep `decommission=true` until the dependency is disabled; to install RIO again later, explicitly set it back to false and choose the desired policy settings. Avoid rollback to a revision with active RIO unless reinstalling it is intended.

Helm does not run child pre-delete hooks when an upgrade disables/removes that child. Essential operator resources therefore use `helm.sh/resource-policy: keep`: an accidental disable retains the Deployment, ServiceAccount, operator RBAC, TLS, and webhook, keeping policy finalization possible. Lifecycle RBAC is removed with the dependency. Re-enable the same dependency under the same release identity, then follow the two-step decommission workflow. Do not delete the release record, use `--no-hooks`, or delete the namespace to work around this guard. Moving RIO between Helm releases is an explicit migration, not an enable toggle.

## CRDs, upgrades, and rollback

The chart ships the exact upstream CRD in `crds/`. On installation Helm installs missing CRDs before rendering resources, skips existing CRDs without adopting them, and neither upgrades nor deletes them. Use `--skip-crds` when another component owns CRD installation. This flag affects all CRDs of a parent release; coordinate with that parent's other dependencies. A preexisting incompatible CRD must be updated by its administrator before installing the chart. See [Helm's CRD guidance](https://helm.sh/docs/chart_best_practices/custom_resource_definitions/).

For a schema upgrade, review the target CRD against stored objects, back it up, then explicitly apply it before upgrading the operator. Do not blindly downgrade schema during a rollback. CRD deletion would delete the singleton policy and its recovery coordination; it is not routine cleanup.

```bash
kubectl apply -f charts/rio/crds/instrumentations.yaml
kubectl wait --for=condition=Established crd/instrumentations.rio.otelx.github.io --timeout=60s
helm upgrade rio ./charts/rio --namespace operators -f my-reviewed-values.yaml \
  --wait --timeout 20m
helm rollback rio PREVIOUS_REVISION --namespace operators --wait --timeout 20m
```

Ordinary upgrades/rollbacks preserve the controller-created immutable `rio-snapshot-authority` Secret and authenticated workload state. The chart never generates, owns, or replaces this signing Secret. Keep the same operator namespace; securely back up the authority, policy, and workload state together, retaining payload images referenced by recovery. The namespace itself is not chart-managed. Do not delete it after uninstall until you have an explicit recovery-state retirement plan. A reinstall in that namespace reuses the authority; moving to a namespace with a new key invalidates retained workload signatures.

Helm rollback reruns the historical chart's post-rollback policy hook. It is a real configuration change and can roll workloads. It does not prove cross-version controller/state/payload downgrade compatibility: follow [tested version transitions](compatibility.md#operatorinstrumentation-versions-and-upgrades). Changing a payload reference requires the existing [uninstrumented recovery baseline](configuration.md#upgrading-existing-releases), including rule overrides. Chart-only upgrades should keep both image defaults unchanged. Never use a historical chart lacking these hooks for active instrumentation.

Do not use automatic install cleanup (`--atomic`) for a first installation that creates an active policy: Helm may attempt cleanup during a partially completed lifecycle. Keep failed releases for inspection and explicitly retry/roll back/uninstall with hooks. Successful hook Jobs are removed immediately; failed Jobs remain available for inspection for up to one day. Failed upgrades are retained for diagnosis; repairing readiness, admission, workload rollout, or credentials and rerunning the same upgrade is supported. Interrupted cleanup can be retried because policy and resource deletes are idempotent and UID-guarded. A stuck finalizer or failed hook must be investigated with the controller still running, rather than bypassed.

## Webhook certificates

The default `generated` mode creates a private CA (ten-year lifetime) and a one-year serving certificate for `SERVICE.NAMESPACE.svc` and `SERVICE.NAMESPACE.svc.cluster.local`. It stores the CA key and serving pair in the retained release TLS Secret, and puts the matching CA in the webhook. Online rendering uses `lookup` to reuse the live material on ordinary upgrades. Offline `helm template` cannot query Secrets and generates fresh private material; treat that output as sensitive, do not commit it, and do not use repeated offline renders as an upgrade/rotation mechanism. Helm's release Secret also contains rendered private material; protect access to release history.

Renew the leaf before expiry by changing a token, preserving the CA and recovery authority:

```bash
helm upgrade rio ./charts/rio --namespace operators --reuse-values \
  --set-string webhook.tls.renewalToken=renewal-2027-01 --wait --timeout 20m
```

Certificate configuration alone does not restart the operator. Kubernetes eventually refreshes the projected Secret; the operator loads the current pair on each new TLS handshake. Verify the new serial/expiry over a fresh TLS connection after the volume refresh. The post-upgrade hook proves trusted serving readiness but can connect to the old still-valid leaf before projection completes. Renewal is manual; monitor expiry of both leaf and CA. An expired leaf can be renewed with the same procedure. An expiring CA requires an administrator-planned trust overlap and external mode; do not delete the Secret to force a new CA. Rollback uses stored certificate manifests under the same CA, so check certificate expiry after rollback and renew again if needed. Do not change TLS mode, Secret name, or issuer during an active rollout without a reviewed trust migration; retained old certificate resources are not automatically garbage-collected by mode changes.

For cert-manager, install it independently first and provide an existing Issuer/ClusterIssuer:

```yaml
webhook:
  tls:
    mode: certManager
    certManager:
      issuerRef:
        name: webhook-ca
        kind: ClusterIssuer
        group: cert-manager.io
```

The chart creates a Certificate with the service DNS names. cert-manager must populate the TLS Secret and its CA injector must populate the webhook trust before the hook succeeds. The operator reloads renewed leaf certificates. Use an issuer with a stable CA and monitor renewal; CA rotation still needs explicit overlapping trust. With cert-manager unavailable, installation times out safely without applying a chart-managed policy. Issuer operation and full cert-manager renewal are separate from the local generated-certificate integration coverage.

For an externally managed TLS Secret, set `webhook.tls.mode=external`, `secretName`, and `caBundle` to its PEM trust bundle (for example, `--set-file webhook.tls.caBundle=ca.pem`). The Secret must contain `tls.crt` and `tls.key` for the rendered service DNS names. The chart neither creates nor deletes it. Arrange renewal and CA trust overlap externally; mount refresh plus handshake reload supports stable-CA leaf renewal. A wrong CA/hostname prevents the post-install hook from applying policy. Certificates and signing material are independent; certificate renewal never rotates the authority key.

## Removal and recovery

```bash
# External policy only: remove it explicitly while RIO is still running.
kubectl delete instrumentation cluster --wait=true --timeout=15m
# For a chart-owned policy the pre-delete hook performs the deletion and wait.
helm uninstall rio --namespace operators --wait --timeout 20m
```

The controller finalizes deletion from authenticated workload history even when the policy's desired configuration is invalid; unreadable or unauthenticated workload state still blocks cleanup. The pre-delete Job refuses to delete an externally owned policy. For its own policy, it requests UID-guarded deletion and waits until the controller removes its finalizer. Only then does it verify ownership of and delete retained webhook/controller resources; Helm removes hook RBAC afterward. If cleanup is blocked, the hook fails and the controller stays available. Investigate policy status, workload strategies, authenticated recovery state, payload image availability, Pod health and admission errors. Retry uninstall after resolving the cause. Helm records a failed pre-delete operation as `uninstalling`; finish that uninstall before attempting another Helm upgrade/install. If cleanup requires a controller fix, update the retained Deployment to a compatible image while preserving its namespace, authority, arguments, and mounts, then retry uninstall. Never strip finalizers or delete the CRD to make cleanup appear successful. Helm flags that bypass hooks also bypass this safety workflow.

Automatic cleanup covers the controller's supported Deployments, StatefulSets and DaemonSets. Admission-only Pods and Pods owned by Jobs/CronJobs or unmanaged ReplicaSets need recreation/retirement by their owner; policy finalization does not restart them. Verify application Pods no longer contain RIO volumes, init containers, preload configuration, or applied revision annotations before retiring recovery state. Retained authority and CRD are deliberate; keep them for future reinstall or recovery. Workload bookkeeping and old ReplicaSet/ControllerRevision history also remain subject to the [state retirement guidance](compatibility.md#operatorinstrumentation-versions-and-upgrades).

## Migration from script installation

Do not run the shell installer/uninstaller/renewal script against a Helm installation; those tools use fixed names and the script uninstaller deletes its namespace and CRD. In-place Helm adoption of script resources and unsigned legacy state is not automated.

1. Record the current image versions/digests, policy, workload state and signatures, and securely back up the existing `rio-snapshot-authority` Secret if present. Follow the existing release's recovery/reset procedure; old releases without authenticated state cannot share a new recovery history.
2. With the old operator running, delete `Instrumentation/cluster` and wait for its finalizer. Verify managed workloads are uninstrumented; explicitly recreate admission-only Pods as needed.
3. Remove the old webhook, Deployment, Service, RBAC, and ServiceAccount using reviewed resource names from that installation's manifest. Keep the CRD, operator namespace, authority Secret, and backups. Do not use the script uninstaller if those need preservation.
4. Install Helm into the same namespace if retaining authenticated state. Use `--skip-crds`, after explicitly updating schema if required. Let Helm generate a separate release TLS Secret, or provide reviewed external certificates with the new service DNS names. Never reuse a serving certificate for a different service name.
5. Start with an externally managed policy/no selection, verify the new operator, then apply reviewed selection with matching payload versions. Check real telemetry again.

This clean handoff requires a maintenance window. Renaming/moving a live operator or adopting policy ownership by editing metadata is not a supported shortcut.

## Development and publication

CI installs Helm through the commit-pinned `azure/setup-helm` action with literal version inputs and no token input. Before using Helm, `scripts/helm_tool.py` verifies the upstream detached release signature against its SHA-256 pin in [helm-tools.json](../.github/helm-tools.json) and verifies the archive with GnuPG. Cached executables must match the binary in that verified archive. The vendored public key is from [Helm v4.3.2's KEYS](https://github.com/helm/helm/blob/v4.3.2/KEYS), fingerprint `208DD36ED5BB3745A16743A4C7C6FBB5B91C1155`. Key changes require explicit maintainer review; no keyserver is consulted. Renovate's release-attachment manager updates signature pins alongside version inputs, grouped separately for Helm 3 and 4. This preserves review of accepted release artifacts even if a download host's checksum response changes.

Chart validation, tag/version and application-image checks, and packaging run in a read-only job. A separate publisher downloads only that job's artifact ID, checks its SHA-256 and chart identity, and installs the Git-pinned Helm 4 binary using the standard-library installer. The publisher does not run setup actions, install Python dependencies, render templates, or execute tests. The publisher declares only `contents: read` and `packages: write`. Its token belongs to the entire job: checkout and artifact-download actions remain trusted and can access it before registry login. Registry credentials use temporary config files removed on exit. Fork PR validation uses read-only tokens and has no path into this tag-only publication workflow. Apply live chart-tag protections before creating release tags.

The November 30, 2026 assessment used the latest official releases, Helm 3.22.1 for read-only compatibility tests and Helm 4.3.2 for validation/publication. That binary scan reports [legacy OpenPGP code](https://pkg.go.dev/vuln/GO-2026-5932) in both. Helm 3 also retains [GO-2026-6809](https://pkg.go.dev/vuln/GO-2026-6809), [GO-2026-6859](https://pkg.go.dev/vuln/GO-2026-6859), [GO-2026-6860](https://pkg.go.dev/vuln/GO-2026-6860), and [GO-2026-6866](https://pkg.go.dev/vuln/GO-2026-6866). These are residual upstream findings, not a claim of vulnerability-free tooling or an exception for RIO images. The publisher uses Helm 4, does not use Helm's OpenPGP provenance signing/verification, and accepts only the locally validated chart package. Reassess findings and command reachability when updating these pins; prefer the tested Helm 4 release for new installations.

CI reads its Python version from `.python-version` and installs shared validation dependencies from `.github/requirements.txt`; Renovate maintains both files through its built-in managers.

Run `make helm-test` with Helm, Python/PyYAML, and OpenSSL available. `make helm-e2e` additionally requires Docker 28+ (native-platform image archives), kind v0.33.0, kubectl and accessible candidate images through `OPERATOR_IMAGE` and `PAYLOAD_IMAGE`. It creates its own cluster and private kubeconfig, refuses existing cluster names, removes successful runs, and preserves failed runs under ignored `.artifacts/helm-e2e/`. It never uses the current kubeconfig. `KEEP_CLUSTER=true` preserves a successful cluster for inspection. Do not upload rendered Secrets, kubeconfig, private keys, or Helm release records as test artifacts.

Chart versions follow SemVer independently of `appVersion`. Increment `version` for every chart change; increment `appVersion` and both image defaults only for a compatible tested application release. Chart-only fixes retain the same application defaults. Update the exact dependency example version with each chart release.

Git tags use `chart-v<version>` for chart releases and `v<version>` for application releases. The `chart-v` prefix is a repository convention, not a Helm requirement: it gives chart publication its own workflow trigger and tag protection pattern, allowing chart fixes without rebuilding application images. For example, `chart-v0.1.1` can publish chart version `0.1.1` while retaining `appVersion: 0.1.0` and application image tags `v0.1.0`. The prefix appears only in the Git tag; the chart package and OCI version remain `0.1.1`, and users select it with `--version 0.1.1`.

After merge and a successful CI push run on protected `main`, release the matching application images through the existing release process. Before the first chart tag, a repository administrator must apply and verify the versioned release-tag creation/immutability rules for `chart-v*`; editing `.github/rulesets/` does not change live GitHub settings. Review repository/organization package-creation permissions for the job token. Create a `chart-v0.1.0` tag at that reviewed, CI-validated merge commit. Source authorization relies on GitHub branch protection with required reviews and CI checks, restricted release-tag creation, immutable release tags, and the maintainer selecting the reviewed commit. The chart workflow does not query merged PRs or historical CI runs.

It checks that the tag matches the chart version and that the default application image tags match `appVersion` and exist. It validates and packages the chart, then publishes `oci://ghcr.io/otelx/rio/charts/rio:0.1.0`. It refuses existing versions. After the first push, maintainers must link the new GHCR chart package to `otelx/rio`, verify inherited permissions and Actions write access limited to that repository, configure public read access, and verify an anonymous `helm pull` and parent `helm dependency update` before announcing availability. Application tags do not automatically publish a chart. No chart or application release is created by this PR.
