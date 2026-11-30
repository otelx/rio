# RIO Helm chart

Install the experimental RIO operator, webhook, RBAC, certificates, and CRD with Helm. The chart supports independently managed policies, optional parent-chart dependencies, generated TLS, cert-manager, and external certificate Secrets.

**Publication pending:** chart `0.1.0` targets the forthcoming controller/payload `v0.1.0`. Existing alpha images lack the chart lifecycle command and certificate reload support. Use a source-built candidate to evaluate this PR; the OCI commands below require merge, application release, and chart publication.

```bash
helm install rio oci://ghcr.io/otelx/rio/charts/rio --version 0.1.0 \
  --namespace operators --create-namespace --wait --timeout 20m
```

No policy is installed by default. Read the [complete installation, values, ownership, certificates, upgrade, and removal guide](https://github.com/otelx/rio/blob/main/docs/helm.md) before selecting applications. To remove RIO from a parent release, first upgrade with `enabled=true`, `policy.create=false`, and `lifecycle.decommission=true`. Wait for successful cleanup, then disable the dependency in a second upgrade; the parent and unrelated components remain installed. Accidental dependency removal retains the controller so cleanup remains possible after re-enabling it. Never use `--no-hooks` or delete the operator namespace during recovery.
