package helmlifecycle

import (
	"context"
	"encoding/pem"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/otelx/rio/internal/operator"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	meta "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/runtime/schema"
	dynamicfake "k8s.io/client-go/dynamic/fake"
	ktesting "k8s.io/client-go/testing"
)

func policy(owner string) *unstructured.Unstructured {
	return &unstructured.Unstructured{Object: map[string]any{"apiVersion": operator.Group + "/v1alpha1", "kind": "Instrumentation", "metadata": map[string]any{"name": "cluster", "uid": "policy-uid", "annotations": map[string]any{OwnerAnnotation: owner}, "finalizers": []any{operator.Finalizer}}, "spec": map[string]any{}}}
}
func controller(owner string) *unstructured.Unstructured {
	parts := strings.Split(owner, "/")
	return &unstructured.Unstructured{Object: map[string]any{"apiVersion": "apps/v1", "kind": "Deployment", "metadata": map[string]any{"name": "operator", "namespace": "system", "uid": "controller-uid", "annotations": map[string]any{"meta.helm.sh/release-name": parts[1], "meta.helm.sh/release-namespace": parts[0]}}}}
}

var deployment = Resource{Group: "apps", Version: "v1", Resource: "deployments", Namespace: "system", Name: "operator"}
var deploymentGVR = schema.GroupVersionResource{Group: "apps", Version: "v1", Resource: "deployments"}

func lifecycle(objects ...runtime.Object) *Lifecycle {
	return &Lifecycle{Dynamic: dynamicfake.NewSimpleDynamicClient(runtime.NewScheme(), objects...), Owner: "system/release", Interval: time.Millisecond, Ready: func(context.Context) error { return nil }}
}
func TestExternalPolicyBlocksUninstall(t *testing.T) {
	l := lifecycle(policy("external"), controller("system/release"))
	err := l.Delete(context.Background(), []Resource{deployment})
	if err == nil || !strings.Contains(err.Error(), "externally owned") {
		t.Fatal(err)
	}
	for _, a := range l.Dynamic.(*dynamicfake.FakeDynamicClient).Actions() {
		if a.GetVerb() == "delete" {
			t.Fatal("deleted before ownership verified")
		}
	}
}
func TestFinalizationPrecedesControllerDeletion(t *testing.T) {
	l := lifecycle(policy(lifecycle().Owner), controller("system/release"))
	fake := l.Dynamic.(*dynamicfake.FakeDynamicClient)
	deleting, finalized := false, false
	reads := 0
	fake.PrependReactor("delete", "instrumentations", func(a ktesting.Action) (bool, runtime.Object, error) {
		if a.(ktesting.DeleteAction).GetDeleteOptions().Preconditions == nil {
			t.Fatal("missing UID precondition")
		}
		deleting = true
		return true, nil, nil
	})
	fake.PrependReactor("get", "instrumentations", func(a ktesting.Action) (bool, runtime.Object, error) {
		if deleting {
			reads++
			if reads == 3 {
				finalized = true
				return true, nil, apierrors.NewNotFound(operator.PolicyResource.GroupResource(), "cluster")
			}
		}
		return false, nil, nil
	})
	fake.PrependReactor("delete", "deployments", func(a ktesting.Action) (bool, runtime.Object, error) {
		if !finalized {
			t.Fatal("controller deleted before finalization")
		}
		return false, nil, nil
	})
	if err := l.Delete(context.Background(), []Resource{deployment}); err != nil {
		t.Fatal(err)
	}
	if !finalized {
		t.Fatal("did not await finalizer")
	}
}
func TestFinalizerTimeoutRetainsController(t *testing.T) {
	l := lifecycle(policy("system/release"), controller("system/release"))
	l.Dynamic.(*dynamicfake.FakeDynamicClient).PrependReactor("delete", "instrumentations", func(ktesting.Action) (bool, runtime.Object, error) { return true, nil, nil })
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Millisecond)
	defer cancel()
	if err := l.Delete(ctx, []Resource{deployment}); err == nil {
		t.Fatal("expected bounded failure")
	}
	if _, err := l.Dynamic.Resource(deploymentGVR).Namespace("system").Get(context.Background(), "operator", meta.GetOptions{}); err != nil {
		t.Fatal("lost controller", err)
	}
}
func TestResourceOwnershipPreflight(t *testing.T) {
	l := lifecycle(controller("system/other"))
	if err := l.Delete(context.Background(), []Resource{deployment}); err == nil {
		t.Fatal("deleted foreign resource")
	}
}

const validSpec = `{"image":"ghcr.io/otelx/rio/instrumentation:v0.1.0","endpoint":"http://collector.telemetry.svc:4318","signals":{"traces":true,"metrics":false,"logs":false},"timeoutSeconds":300,"rules":[{"name":"applications","selector":{"namespaces":["applications"]},"action":"Inject"}]}`

func TestApplyOwnershipAndReadiness(t *testing.T) {
	for _, owner := range []string{"external", "system/release"} {
		t.Run(owner, func(t *testing.T) {
			l := lifecycle(policy(owner))
			err := l.Apply(context.Background(), validSpec)
			if owner == "external" {
				if err == nil {
					t.Fatal("adopted external policy")
				}
				return
			}
			if err != nil {
				t.Fatal(err)
			}
			p, err := l.Dynamic.Resource(operator.PolicyResource).Get(context.Background(), "cluster", meta.GetOptions{})
			if err != nil || len(p.GetFinalizers()) != 1 {
				t.Fatal("lost finalizer", err)
			}
		})
	}
	l := lifecycle()
	l.Ready = func(context.Context) error { return fmt.Errorf("unavailable") }
	if err := l.Apply(context.Background(), validSpec); err == nil {
		t.Fatal("ignored unavailable webhook")
	}
	if _, err := l.Dynamic.Resource(operator.PolicyResource).Get(context.Background(), "cluster", meta.GetOptions{}); !apierrors.IsNotFound(err) {
		t.Fatal("applied before readiness")
	}
}
func TestExternalPolicySurvivesManagementDisabled(t *testing.T) {
	l := lifecycle(policy("external"))
	if err := l.Apply(context.Background(), ""); err != nil {
		t.Fatal(err)
	}
	if _, err := l.Dynamic.Resource(operator.PolicyResource).Get(context.Background(), "cluster", meta.GetOptions{}); err != nil {
		t.Fatal(err)
	}
}
func TestWebhookTLSVerification(t *testing.T) {
	server := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/readyz" {
			w.WriteHeader(http.StatusOK)
		} else {
			w.WriteHeader(http.StatusBadRequest)
		}
	}))
	defer server.Close()
	ca := pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: server.Certificate().Raw})
	ctx, cancel := context.WithTimeout(context.Background(), time.Second)
	defer cancel()
	if err := WebhookReady(ctx, server.URL, ca); err != nil {
		t.Fatal(err)
	}
	if err := WebhookReady(ctx, server.URL, []byte("invalid")); err == nil {
		t.Fatal("accepted invalid trust")
	}
}
