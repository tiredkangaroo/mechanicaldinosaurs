package main

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/labstack/echo/v4"
)

func TestEngineAuthRejectsMissingOrShortSecret(t *testing.T) {
	for _, s := range []string{"", "secret", strings.Repeat("x", 31)} {
		if _, err := newEngineAuth(s); err == nil {
			t.Errorf("newEngineAuth(%q) = nil error, want error", s)
		}
	}
}

func TestEngineAPIAuth(t *testing.T) {
	secret := strings.Repeat("s", 32)
	auth, err := newEngineAuth(secret)
	if err != nil {
		t.Fatal(err)
	}
	srv := echo.New()
	registerRoutes(srv, auth)
	call := func(remoteAddr, authorization string) int {
		req := httptest.NewRequest(http.MethodPost, "/api/automations/does-not-exist/enable", nil)
		req.RemoteAddr = remoteAddr
		if authorization != "" {
			req.Header.Set("Authorization", authorization)
		}
		rec := httptest.NewRecorder()
		srv.ServeHTTP(rec, req)
		return rec.Code
	}

	if got := call("10.0.0.1:1", "Bearer "+secret); got != http.StatusNotFound {
		t.Fatalf("correct token: got %d, want 404 from the handler", got)
	}
	if got := call("10.0.0.1:1", "Bearer "); got != http.StatusUnauthorized {
		t.Fatalf("empty token: got %d, want 401", got)
	}
	for i := 0; i < auth.Limiter.MaxFailures; i++ {
		if got := call("10.0.0.9:1", "Bearer nope"); got != http.StatusUnauthorized {
			t.Fatalf("wrong token: got %d, want 401", got)
		}
	}
	// one wrong request no longer locks out everyone
	if got := call("10.0.0.1:1", "Bearer "+secret); got != http.StatusNotFound {
		t.Fatalf("console after another client's failures: got %d, want 404", got)
	}
	if got := call("10.0.0.9:1", "Bearer "+secret); got != http.StatusTooManyRequests {
		t.Fatalf("blocked client: got %d, want 429", got)
	}
}
