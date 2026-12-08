package main

import (
	"context"
	"encoding/json"
	"fmt"
	"os"
	"time"

	"github.com/otelx/rio/internal/helmlifecycle"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/dynamic"
	"k8s.io/client-go/kubernetes"
	"k8s.io/client-go/rest"
)

func runHelmLifecycle() error {
	cfg, err := rest.InClusterConfig()
	if err != nil {
		return err
	}
	cfg.Timeout = 15 * time.Second
	dyn, err := dynamic.NewForConfig(cfg)
	if err != nil {
		return err
	}
	duration, err := time.ParseDuration(os.Getenv("RIO_HOOK_TIMEOUT"))
	if err != nil {
		return err
	}
	ctx, cancel := context.WithTimeout(context.Background(), duration)
	defer cancel()
	l := &helmlifecycle.Lifecycle{Dynamic: dyn, Owner: os.Getenv("RIO_HELM_OWNER"), Ready: func(ctx context.Context) error {
		// Read CA trust from the admission configuration, including cert-manager injection.
		kube, err := kubernetes.NewForConfig(cfg)
		if err != nil {
			return err
		}
		for {
			webhook, err := kube.AdmissionregistrationV1().MutatingWebhookConfigurations().Get(ctx, os.Getenv("RIO_WEBHOOK_NAME"), metav1.GetOptions{})
			if err != nil {
				return err
			}
			if len(webhook.Webhooks) == 1 && len(webhook.Webhooks[0].ClientConfig.CABundle) > 0 {
				return helmlifecycle.WebhookReady(ctx, os.Getenv("RIO_WEBHOOK_URL"), webhook.Webhooks[0].ClientConfig.CABundle)
			}
			select {
			case <-ctx.Done():
				return ctx.Err()
			case <-time.After(time.Second):
			}
		}
	}}
	switch os.Getenv("RIO_HOOK_ACTION") {
	case "apply":
		spec, err := os.ReadFile(os.Getenv("RIO_POLICY_FILE"))
		if err != nil {
			return fmt.Errorf("read mounted policy: %w", err)
		}
		return l.Apply(ctx, string(spec))
	case "delete":
		var resources []helmlifecycle.Resource
		if err := json.Unmarshal([]byte(os.Getenv("RIO_RETAINED_RESOURCES")), &resources); err != nil {
			return err
		}
		return l.Delete(ctx, resources)
	default:
		return fmt.Errorf("unknown Helm hook action")
	}
}
