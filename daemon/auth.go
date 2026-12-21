package main

import (
	"fmt"
	"log"
	"log/slog"
	"os"
	"sync"
	"time"

	"github.com/tiredkangaroo/mechanicaldinosaurs/server"
)

const authLogPath = "md-daemon-auth.log"

// newAuth builds the daemon's bearer-token check from API_SECRET and stops the
// daemon if the secret is missing or too short.
func newAuth(secret string) *server.BearerAuth {
	auth, err := server.NewBearerAuth("API_SECRET", secret)
	if err != nil {
		log.Fatalf("refusing to start: %v", err)
	}
	auth.OnFailure = func(e server.AuthEvent) {
		msg := fmt.Sprintf("%s failed authentication from %s (token sha256 prefix: %q)", time.Now().UTC().Format(time.RFC3339), e.RemoteHost, e.Fingerprint)
		if e.Blocked {
			msg += fmt.Sprintf("; blocked for %s", auth.Limiter.Cooldown)
		}
		writeLog(msg)
	}
	return auth
}

var authLogMu sync.Mutex

func writeLog(msg string) {
	authLogMu.Lock()
	defer authLogMu.Unlock()
	f, err := os.OpenFile(authLogPath, os.O_APPEND|os.O_CREATE|os.O_WRONLY, 0600)
	if err != nil {
		slog.Error("open auth log file", "path", authLogPath, "error", err)
		return
	}
	defer f.Close()
	// an older daemon created this file world-readable
	if err := f.Chmod(0600); err != nil {
		slog.Error("restrict auth log file permissions", "path", authLogPath, "error", err)
	}
	if _, err := f.WriteString(msg + "\n"); err != nil {
		slog.Error("write auth log file", "path", authLogPath, "error", err)
	}
}
