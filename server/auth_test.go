package server

import (
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/labstack/echo/v4"
)

var goodSecret = strings.Repeat("a1", 16) // 32 characters

type fakeClock struct {
	mu sync.Mutex
	t  time.Time
}

func (c *fakeClock) Now() time.Time {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.t
}

func (c *fakeClock) Advance(d time.Duration) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.t = c.t.Add(d)
}

func newTestAuth(t *testing.T) (*BearerAuth, *fakeClock, *echo.Echo) {
	t.Helper()
	auth, err := NewBearerAuth("TEST_SECRET", goodSecret)
	if err != nil {
		t.Fatal(err)
	}
	clock := &fakeClock{t: time.Date(2026, 1, 1, 0, 0, 0, 0, time.UTC)}
	auth.Limiter.Now = clock.Now
	e := echo.New()
	g := e.Group("", auth.Middleware)
	g.GET("/ok", func(c echo.Context) error { return c.String(http.StatusOK, "ok") })
	return auth, clock, e
}

func do(e *echo.Echo, remoteAddr, authorization string) *httptest.ResponseRecorder {
	req := httptest.NewRequest(http.MethodGet, "/ok", nil)
	req.RemoteAddr = remoteAddr
	if authorization != "" {
		req.Header.Set("Authorization", authorization)
	}
	rec := httptest.NewRecorder()
	e.ServeHTTP(rec, req)
	return rec
}

func TestValidateSecret(t *testing.T) {
	for _, s := range []string{"", " ", "short", strings.Repeat("x", MinSecretLength-1)} {
		if err := ValidateSecret("X", s); err == nil {
			t.Errorf("ValidateSecret(%q) = nil, want error", s)
		}
		if _, err := NewBearerAuth("X", s); err == nil {
			t.Errorf("NewBearerAuth(%q) = nil error, want error", s)
		}
	}
	if err := ValidateSecret("X", goodSecret); err != nil {
		t.Errorf("ValidateSecret(32 chars) = %v, want nil", err)
	}
}

func TestBearerAuthAcceptsCorrectToken(t *testing.T) {
	_, _, e := newTestAuth(t)
	if rec := do(e, "10.0.0.1:1234", "Bearer "+goodSecret); rec.Code != http.StatusOK {
		t.Fatalf("correct token: got %d, want 200", rec.Code)
	}
}

func TestBearerAuthRejectsWrongToken(t *testing.T) {
	_, _, e := newTestAuth(t)
	for _, h := range []string{"", "Bearer ", "Bearer", "Bearer wrong", goodSecret, "Bearer " + goodSecret + "x", "bearer " + goodSecret} {
		if rec := do(e, "10.0.0.1:1234", h); rec.Code != http.StatusUnauthorized {
			t.Errorf("Authorization %q: got %d, want 401", h, rec.Code)
		}
	}
}

func TestBearerAuthFailureEventHasNoToken(t *testing.T) {
	auth, _, e := newTestAuth(t)
	var events []AuthEvent
	auth.OnFailure = func(ev AuthEvent) { events = append(events, ev) }
	do(e, "10.0.0.1:1234", "Bearer guessed-token")
	if len(events) != 1 {
		t.Fatalf("got %d events, want 1", len(events))
	}
	ev := events[0]
	if ev.RemoteHost != "10.0.0.1" {
		t.Errorf("RemoteHost = %q, want 10.0.0.1", ev.RemoteHost)
	}
	if ev.Fingerprint != TokenFingerprint("guessed-token") || strings.Contains(fmt.Sprint(ev), "guessed-token") {
		t.Errorf("event %+v should carry only the fingerprint", ev)
	}
}

func TestBearerAuthLockoutAndExpiry(t *testing.T) {
	auth, clock, e := newTestAuth(t)
	n := auth.Limiter.MaxFailures
	for i := 0; i < n; i++ {
		if rec := do(e, "10.0.0.1:1234", "Bearer wrong"); rec.Code != http.StatusUnauthorized {
			t.Fatalf("attempt %d: got %d, want 401", i, rec.Code)
		}
	}
	// now blocked, even with the right token and from another source port
	rec := do(e, "10.0.0.1:5555", "Bearer "+goodSecret)
	if rec.Code != http.StatusTooManyRequests {
		t.Fatalf("blocked client: got %d, want 429", rec.Code)
	}
	if rec.Header().Get("Retry-After") == "" {
		t.Error("blocked response has no Retry-After")
	}
	// another client is unaffected
	if rec := do(e, "10.0.0.2:1234", "Bearer "+goodSecret); rec.Code != http.StatusOK {
		t.Fatalf("other client: got %d, want 200", rec.Code)
	}
	// still blocked just before the cooldown ends
	clock.Advance(auth.Limiter.Cooldown - time.Second)
	if rec := do(e, "10.0.0.1:1234", "Bearer "+goodSecret); rec.Code != http.StatusTooManyRequests {
		t.Fatalf("before expiry: got %d, want 429", rec.Code)
	}
	clock.Advance(2 * time.Second)
	if rec := do(e, "10.0.0.1:1234", "Bearer "+goodSecret); rec.Code != http.StatusOK {
		t.Fatalf("after expiry: got %d, want 200", rec.Code)
	}
}

func TestBearerAuthFailuresOutsideWindowDoNotBlock(t *testing.T) {
	auth, clock, e := newTestAuth(t)
	for i := 0; i < 3*auth.Limiter.MaxFailures; i++ {
		if rec := do(e, "10.0.0.1:1234", "Bearer wrong"); rec.Code != http.StatusUnauthorized {
			t.Fatalf("attempt %d: got %d, want 401", i, rec.Code)
		}
		clock.Advance(auth.Limiter.Window / time.Duration(auth.Limiter.MaxFailures-2))
	}
}

func TestBearerAuthIPv6RemoteAddr(t *testing.T) {
	auth, _, e := newTestAuth(t)
	for i := 0; i < auth.Limiter.MaxFailures; i++ {
		do(e, fmt.Sprintf("[2001:db8::1]:%d", 1000+i), "Bearer wrong")
	}
	if rec := do(e, "[2001:db8::1]:9999", "Bearer "+goodSecret); rec.Code != http.StatusTooManyRequests {
		t.Fatalf("got %d, want 429", rec.Code)
	}
}

func TestBearerAuthIgnoresForwardedFor(t *testing.T) {
	auth, _, e := newTestAuth(t)
	for i := 0; i < auth.Limiter.MaxFailures; i++ {
		req := httptest.NewRequest(http.MethodGet, "/ok", nil)
		req.RemoteAddr = "10.0.0.1:1234"
		req.Header.Set("X-Forwarded-For", fmt.Sprintf("192.0.2.%d", i))
		req.Header.Set("Authorization", "Bearer wrong")
		e.ServeHTTP(httptest.NewRecorder(), req)
	}
	if rec := do(e, "10.0.0.1:1234", "Bearer "+goodSecret); rec.Code != http.StatusTooManyRequests {
		t.Fatalf("got %d, want 429", rec.Code)
	}
}

func TestFailureLimiterBoundedMemory(t *testing.T) {
	l := NewFailureLimiter()
	l.MaxEntries = 50
	for i := 0; i < 1000; i++ {
		l.Fail(fmt.Sprintf("10.1.%d.%d", i/256, i%256))
		if l.Len() > l.MaxEntries {
			t.Fatalf("tracking %d clients, limit %d", l.Len(), l.MaxEntries)
		}
	}
}

func TestBearerAuthConcurrent(t *testing.T) {
	auth, _, e := newTestAuth(t)
	auth.Limiter.MaxEntries = 20
	var wg sync.WaitGroup
	for i := 0; i < 64; i++ {
		wg.Add(1)
		go func(i int) {
			defer wg.Done()
			for j := 0; j < 20; j++ {
				h := "Bearer wrong"
				if j%2 == 0 {
					h = "Bearer " + goodSecret
				}
				do(e, fmt.Sprintf("10.2.0.%d:1", i), h)
			}
		}(i)
	}
	wg.Wait()
}
