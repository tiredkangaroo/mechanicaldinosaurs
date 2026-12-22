package server

import (
	"crypto/sha256"
	"crypto/subtle"
	"encoding/hex"
	"fmt"
	"net"
	"net/http"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/labstack/echo/v4"
)

// MinSecretLength is the shortest shared secret the daemon and the automation
// engine will start with. Generate one with e.g. `openssl rand -hex 32`.
const MinSecretLength = 32

// ValidateSecret reports whether secret (read from the environment variable
// name) is long enough to be used as a bearer token.
func ValidateSecret(name, secret string) error {
	if secret == "" {
		return fmt.Errorf("%s is not set; set it to a random value of at least %d characters (e.g. `openssl rand -hex 32`)", name, MinSecretLength)
	}
	if len(secret) < MinSecretLength {
		return fmt.Errorf("%s is too short (%d characters); use a random value of at least %d characters (e.g. `openssl rand -hex 32`)", name, len(secret), MinSecretLength)
	}
	return nil
}

// TokenFingerprint returns a short, non-reversible identifier for a token so a
// failed attempt can be logged without writing the token itself.
func TokenFingerprint(token string) string {
	sum := sha256.Sum256([]byte(token))
	return hex.EncodeToString(sum[:6])
}

// RemoteHost is the host part of r.RemoteAddr. Forwarding headers are ignored
// on purpose: they are set by the client and cannot be trusted here.
func RemoteHost(r *http.Request) string {
	host, _, err := net.SplitHostPort(r.RemoteAddr)
	if err != nil {
		return r.RemoteAddr
	}
	return host
}

// FailureLimiter counts failed authentication attempts per client and blocks a
// client for Cooldown after MaxFailures failures within Window. It is safe for
// concurrent use and tracks at most MaxEntries clients.
type FailureLimiter struct {
	MaxFailures int
	Window      time.Duration
	Cooldown    time.Duration
	MaxEntries  int
	Now         func() time.Time

	mu      sync.Mutex
	entries map[string]*failureEntry
}

type failureEntry struct {
	failures     int
	windowStart  time.Time
	blockedUntil time.Time
	lastSeen     time.Time
}

// NewFailureLimiter returns a limiter with defaults suited to a machine-to-machine
// API: 10 failures per minute blocks the client for 15 minutes.
func NewFailureLimiter() *FailureLimiter {
	return &FailureLimiter{
		MaxFailures: 10,
		Window:      time.Minute,
		Cooldown:    15 * time.Minute,
		MaxEntries:  10000,
		Now:         time.Now,
	}
}

func (l *FailureLimiter) now() time.Time {
	if l.Now != nil {
		return l.Now()
	}
	return time.Now()
}

// Blocked reports whether key is currently blocked and, if so, for how long.
func (l *FailureLimiter) Blocked(key string) (bool, time.Duration) {
	l.mu.Lock()
	defer l.mu.Unlock()
	e := l.entries[key]
	if e == nil {
		return false, 0
	}
	now := l.now()
	if now.Before(e.blockedUntil) {
		return true, e.blockedUntil.Sub(now)
	}
	return false, 0
}

// Fail records a failed attempt by key and reports whether key became blocked
// because of it.
func (l *FailureLimiter) Fail(key string) (blockedNow bool) {
	l.mu.Lock()
	defer l.mu.Unlock()
	now := l.now()
	if l.entries == nil {
		l.entries = make(map[string]*failureEntry)
	}
	e := l.entries[key]
	if e == nil {
		l.makeRoom(now)
		e = &failureEntry{windowStart: now}
		l.entries[key] = e
	}
	e.lastSeen = now
	if now.Before(e.blockedUntil) {
		return false
	}
	if now.Sub(e.windowStart) > l.Window {
		e.failures = 0
		e.windowStart = now
	}
	e.failures++
	if e.failures >= l.MaxFailures {
		e.blockedUntil = now.Add(l.Cooldown)
		e.failures = 0
		e.windowStart = now
		return true
	}
	return false
}

// Succeed forgets earlier failures by key.
func (l *FailureLimiter) Succeed(key string) {
	l.mu.Lock()
	defer l.mu.Unlock()
	if e := l.entries[key]; e != nil && !l.now().Before(e.blockedUntil) {
		delete(l.entries, key)
	}
}

// Len is the number of clients being tracked.
func (l *FailureLimiter) Len() int {
	l.mu.Lock()
	defer l.mu.Unlock()
	return len(l.entries)
}

// makeRoom drops expired entries once the table is full, then the least
// recently seen entry if it is still full. Called with l.mu held.
func (l *FailureLimiter) makeRoom(now time.Time) {
	max := l.MaxEntries
	if max <= 0 {
		max = 10000
	}
	if len(l.entries) < max {
		return
	}
	for k, e := range l.entries {
		if !now.Before(e.blockedUntil) && now.Sub(e.windowStart) > l.Window {
			delete(l.entries, k)
		}
	}
	for len(l.entries) >= max {
		var oldestKey string
		var oldest time.Time
		for k, e := range l.entries {
			if oldestKey == "" || e.lastSeen.Before(oldest) {
				oldestKey, oldest = k, e.lastSeen
			}
		}
		delete(l.entries, oldestKey)
	}
}

// AuthEvent describes a rejected request, for logging. It never carries the
// token itself.
type AuthEvent struct {
	RemoteHost  string
	Fingerprint string // TokenFingerprint of the bearer token given, "" if none
	Blocked     bool   // the client has just been blocked
}

// BearerAuth checks `Authorization: Bearer <secret>` in constant time and
// rate-limits clients that fail.
type BearerAuth struct {
	expected []byte
	Limiter  *FailureLimiter
	// OnFailure, if set, is called for each rejected attempt (but not for
	// requests rejected because the client is already blocked).
	OnFailure func(AuthEvent)
}

// NewBearerAuth refuses secrets that ValidateSecret rejects.
func NewBearerAuth(envName, secret string) (*BearerAuth, error) {
	if err := ValidateSecret(envName, secret); err != nil {
		return nil, err
	}
	return &BearerAuth{
		expected: []byte("Bearer " + secret),
		Limiter:  NewFailureLimiter(),
	}, nil
}

// Check reports whether the Authorization header value is correct.
func (a *BearerAuth) Check(authorization string) bool {
	return len(a.expected) > len("Bearer ") && subtle.ConstantTimeCompare([]byte(authorization), a.expected) == 1
}

// Middleware rejects requests without the right bearer token.
func (a *BearerAuth) Middleware(next echo.HandlerFunc) echo.HandlerFunc {
	return func(c echo.Context) error {
		host := RemoteHost(c.Request())
		if blocked, wait := a.Limiter.Blocked(host); blocked {
			c.Response().Header().Set("Retry-After", strconv.Itoa(int(wait.Seconds())+1))
			return c.JSON(http.StatusTooManyRequests, map[string]string{"error": "too many failed authentication attempts; try again later"})
		}
		authorization := c.Request().Header.Get("Authorization")
		if !a.Check(authorization) {
			blocked := a.Limiter.Fail(host)
			if a.OnFailure != nil {
				fp := ""
				if authorization != "" {
					fp = TokenFingerprint(strings.TrimPrefix(authorization, "Bearer "))
				}
				a.OnFailure(AuthEvent{RemoteHost: host, Fingerprint: fp, Blocked: blocked})
			}
			return c.JSON(http.StatusUnauthorized, map[string]string{"error": "unauthorized"})
		}
		a.Limiter.Succeed(host)
		return next(c)
	}
}
