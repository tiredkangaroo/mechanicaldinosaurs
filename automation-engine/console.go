package main

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"os"
	"strings"
	"time"
)

// The engine reads Kubernetes state from the console and asks the console to run
// Kubernetes and VM actions, so credentials and the audit log stay in one place.
var consoleURL = strings.TrimRight(getenvDefault("CONSOLE_URL", "http://localhost:8000"), "/")

var consoleClient = &http.Client{Timeout: 60 * time.Second}

func getenvDefault(name, fallback string) string {
	if v := os.Getenv(name); v != "" {
		return v
	}
	return fallback
}

func consoleRequest(method, path string, body any, out any) error {
	var reader io.Reader
	if body != nil {
		data, err := json.Marshal(body)
		if err != nil {
			return err
		}
		reader = bytes.NewReader(data)
	}
	req, err := http.NewRequest(method, consoleURL+path, reader)
	if err != nil {
		return err
	}
	req.Header.Set("Authorization", "Bearer "+AUTOMATION_ENGINE_SECRET)
	req.Header.Set("Content-Type", "application/json")
	// the console redirects plain HTTP to HTTPS in production unless it is told the
	// request already came over HTTPS (SECURE_PROXY_SSL_HEADER)
	req.Header.Set("X-Forwarded-Proto", "https")
	resp, err := consoleClient.Do(req)
	if err != nil {
		return fmt.Errorf("reach console: %w", err)
	}
	defer resp.Body.Close()
	data, _ := io.ReadAll(io.LimitReader(resp.Body, 8<<20))
	if resp.StatusCode >= 300 {
		var e struct {
			Error string `json:"error"`
		}
		if json.Unmarshal(data, &e) == nil && e.Error != "" {
			return fmt.Errorf("%s", e.Error)
		}
		return fmt.Errorf("console answered %s", resp.Status)
	}
	if out != nil {
		return json.Unmarshal(data, out)
	}
	return nil
}

var fetchDeployments = func() (map[string]DeploymentState, error) {
	var resp struct {
		Deployments []DeploymentState `json:"deployments"`
	}
	if err := consoleRequest(http.MethodGet, "/internal/automations/state/", nil, &resp); err != nil {
		return nil, err
	}
	out := make(map[string]DeploymentState, len(resp.Deployments))
	for _, d := range resp.Deployments {
		out[d.Key()] = d
	}
	return out, nil
}

// runConsoleAction asks the console to run (or, with dryRun, describe) a deployment or
// VM action. The console fills in targets left empty from the event, and refuses actions
// for automations that were deleted, or disabled unless the run was started by hand.
var runConsoleAction = func(a *AutomationData, action Action, event map[string]any, dryRun, manual bool) (string, error) {
	var resp struct {
		Message string `json:"message"`
	}
	err := consoleRequest(http.MethodPost, "/internal/automations/actions/", map[string]any{
		"automation_id":   a.ID,
		"automation_name": a.Name,
		"action":          action,
		"event":           event,
		"dry_run":         dryRun,
		"manual":          manual,
	}, &resp)
	return resp.Message, err
}
