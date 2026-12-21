package main

import (
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"testing"

	"github.com/labstack/echo/v4"
)

func TestDaemonAuthLogsFingerprintOnly(t *testing.T) {
	t.Chdir(t.TempDir())
	// a log left behind by an older daemon
	if err := os.WriteFile(authLogPath, nil, 0644); err != nil {
		t.Fatal(err)
	}
	secret := strings.Repeat("k", 32)
	auth := newAuth(secret)
	e := echo.New()
	e.Group("", auth.Middleware).GET("/x", func(c echo.Context) error { return c.String(200, "ok") })

	req := httptest.NewRequest(http.MethodGet, "/x", nil)
	req.Header.Set("Authorization", "Bearer guessed-secret-value")
	rec := httptest.NewRecorder()
	e.ServeHTTP(rec, req)
	if rec.Code != http.StatusUnauthorized {
		t.Fatalf("got %d, want 401", rec.Code)
	}

	data, err := os.ReadFile(authLogPath)
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(string(data), "guessed-secret-value") {
		t.Fatalf("auth log contains the attempted token: %q", data)
	}
	if !strings.Contains(string(data), "failed authentication") {
		t.Fatalf("auth log missing entry: %q", data)
	}
	info, err := os.Stat(authLogPath)
	if err != nil {
		t.Fatal(err)
	}
	if info.Mode().Perm() != 0600 {
		t.Fatalf("auth log mode %v, want 0600", info.Mode().Perm())
	}
}
