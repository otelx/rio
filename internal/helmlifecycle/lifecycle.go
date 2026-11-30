// Package helmlifecycle implements the bounded operations used by chart hooks.
package helmlifecycle

import (
	"context"
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"fmt"
	"net/http"
	"net/url"
	"strings"
	"time"

	"github.com/otelx/rio/internal/operator"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	meta "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/client-go/dynamic"
)

const OwnerAnnotation = operator.Prefix + "helm-owner"

// Resource identifies a retained chart resource. Namespace is empty for cluster resources.
type Resource struct {
	Group     string `json:"group"`
	Version   string `json:"version"`
	Resource  string `json:"resource"`
	Namespace string `json:"namespace"`
	Name      string `json:"name"`
}

type Lifecycle struct {
	Dynamic dynamic.Interface
	Owner   string
	// Ready checks the serving webhook using its trusted CA before applying policy.
	Ready    func(context.Context) error
	Interval time.Duration
}

func (l *Lifecycle) wait(ctx context.Context, check func() (bool, error)) error {
	interval := l.Interval
	if interval == 0 {
		interval = time.Second
	}
	ticker := time.NewTicker(interval)
	defer ticker.Stop()
	for {
		done, err := check()
		if err != nil {
			return err
		}
		if done {
			return nil
		}
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-ticker.C:
		}
	}
}

// Apply creates or updates only the policy owned by this release. Disabling chart
// policy management removes the old owned policy before transferring ownership.
func (l *Lifecycle) Apply(ctx context.Context, specJSON string) error {
	if specJSON == "" {
		if err := l.removePolicy(ctx, false); err != nil {
			return err
		}
		return l.Ready(ctx)
	}
	var spec map[string]any
	if err := json.Unmarshal([]byte(specJSON), &spec); err != nil {
		return err
	}
	raw, _ := json.Marshal(spec)
	var p operator.Policy
	if err := json.Unmarshal([]byte(`{"metadata":{"name":"cluster"},"spec":`+string(raw)+`}`), &p); err != nil {
		return err
	}
	if err := p.Validate(); err != nil {
		return fmt.Errorf("policy: %w", err)
	}
	if err := l.Ready(ctx); err != nil {
		return fmt.Errorf("webhook readiness: %w", err)
	}
	client := l.Dynamic.Resource(operator.PolicyResource)
	current, err := client.Get(ctx, operator.PolicyName, meta.GetOptions{})
	if apierrors.IsNotFound(err) {
		current = &unstructured.Unstructured{Object: map[string]any{"apiVersion": operator.Group + "/v1alpha1", "kind": "Instrumentation", "metadata": map[string]any{"name": operator.PolicyName, "annotations": map[string]any{OwnerAnnotation: l.Owner}}, "spec": spec}}
		_, err = client.Create(ctx, current, meta.CreateOptions{})
		return err
	}
	if err != nil {
		return err
	}
	if current.GetAnnotations()[OwnerAnnotation] != l.Owner {
		return fmt.Errorf("Instrumentation cluster is externally owned; refusing to adopt it")
	}
	if current.GetDeletionTimestamp() != nil {
		return fmt.Errorf("Instrumentation cluster is terminating; finish cleanup before retrying")
	}
	current.Object["spec"] = spec
	_, err = client.Update(ctx, current, meta.UpdateOptions{})
	return err
}

func (l *Lifecycle) removePolicy(ctx context.Context, uninstall bool) error {
	client := l.Dynamic.Resource(operator.PolicyResource)
	current, err := client.Get(ctx, operator.PolicyName, meta.GetOptions{})
	if apierrors.IsNotFound(err) {
		return nil
	}
	if err != nil {
		return err
	}
	if current.GetAnnotations()[OwnerAnnotation] != l.Owner {
		if !uninstall {
			return nil
		}
		return fmt.Errorf("Instrumentation cluster is externally owned; delete it and wait for cleanup before uninstalling")
	}
	uid := current.GetUID()
	if err := client.Delete(ctx, operator.PolicyName, meta.DeleteOptions{Preconditions: &meta.Preconditions{UID: &uid}}); err != nil && !apierrors.IsNotFound(err) {
		return err
	}
	return l.wait(ctx, func() (bool, error) {
		_, err := client.Get(ctx, operator.PolicyName, meta.GetOptions{})
		if apierrors.IsNotFound(err) {
			return true, nil
		}
		return false, err
	})
}

// Delete waits for controller finalization BEFORE deleting retained resources.
// A failed hook leaves the controller, credentials, and webhook available.
func (l *Lifecycle) Delete(ctx context.Context, resources []Resource) error {
	if err := l.removePolicy(ctx, true); err != nil {
		return fmt.Errorf("policy cleanup (controller retained): %w", err)
	}
	// Preflight ownership for the entire set before making any deletions.
	objects := make([]*unstructured.Unstructured, len(resources))
	for i, r := range resources {
		client := l.Dynamic.Resource(schema.GroupVersionResource{Group: r.Group, Version: r.Version, Resource: r.Resource}).Namespace(r.Namespace)
		obj, err := client.Get(ctx, r.Name, meta.GetOptions{})
		if apierrors.IsNotFound(err) {
			continue
		}
		if err != nil {
			return err
		}
		if obj.GetAnnotations()["meta.helm.sh/release-name"] != l.releaseName() || obj.GetAnnotations()["meta.helm.sh/release-namespace"] != l.releaseNamespace() {
			return fmt.Errorf("refusing to delete resource %s/%s owned by another release", r.Resource, r.Name)
		}
		objects[i] = obj
	}
	for i, r := range resources {
		if objects[i] == nil {
			continue
		}
		uid := objects[i].GetUID()
		client := l.Dynamic.Resource(schema.GroupVersionResource{Group: r.Group, Version: r.Version, Resource: r.Resource}).Namespace(r.Namespace)
		err := client.Delete(ctx, r.Name, meta.DeleteOptions{Preconditions: &meta.Preconditions{UID: &uid}})
		if err != nil && !apierrors.IsNotFound(err) {
			return err
		}
	}
	return nil
}

func (l *Lifecycle) releaseName() string      { _, name, _ := strings.Cut(l.Owner, "/"); return name }
func (l *Lifecycle) releaseNamespace() string { ns, _, _ := strings.Cut(l.Owner, "/"); return ns }

// WebhookReady verifies TLS and a real admission response. It does not prove
// telemetry delivery, and readiness failures never trigger policy replacement.
func WebhookReady(ctx context.Context, endpoint string, ca []byte) error {
	readyURL, err := url.Parse(endpoint)
	if err != nil {
		return err
	}
	readyURL.Path = "/readyz"
	roots := x509.NewCertPool()
	if !roots.AppendCertsFromPEM(ca) {
		return fmt.Errorf("invalid webhook CA bundle")
	}
	transport := &http.Transport{TLSClientConfig: &tls.Config{RootCAs: roots, MinVersion: tls.VersionTLS12}}
	defer transport.CloseIdleConnections()
	client := &http.Client{Transport: transport, Timeout: 5 * time.Second}
	l := Lifecycle{}
	return l.wait(ctx, func() (bool, error) {
		req, err := http.NewRequestWithContext(ctx, http.MethodGet, readyURL.String(), nil)
		if err != nil {
			return false, err
		}
		resp, err := client.Do(req)
		if err != nil {
			return false, nil
		}
		_ = resp.Body.Close()
		if resp.StatusCode != http.StatusOK {
			return false, nil
		}
		req, err = http.NewRequestWithContext(ctx, http.MethodPost, endpoint, nil)
		if err != nil {
			return false, err
		}
		resp, err = client.Do(req)
		if err != nil {
			return false, nil
		}
		defer resp.Body.Close()
		// A deliberately empty request is rejected by the serving admission handler.
		return resp.StatusCode == http.StatusBadRequest, nil
	})
}
