package main

import (
	"bufio"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"io"
	"net"
	"os"
	"testing"
	"time"

	"github.com/jackc/pgx/v5/pgxpool"
)

func TestClientSpeaksHTTP(t *testing.T) {
	cases := []struct {
		name  string
		sends []byte // nil: the client sends nothing first (VNC)
		want  bool
	}{
		{"websocket upgrade", []byte("GET /?token=abc HTTP/1.1\r\nHost: proxy\r\n\r\n"), true},
		{"vnc client waits for the server", nil, false},
		{"spice client", []byte("REDQ\x02\x00\x00\x00"), false},
		{"other http method", []byte("POST / HTTP/1.1\r\n\r\n"), false},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			server, client := net.Pipe()
			defer server.Close()
			defer client.Close()
			if tc.sends != nil {
				go client.Write(tc.sends)
			}
			r := bufio.NewReader(server)
			start := time.Now()
			if got := clientSpeaksHTTP(server, r); got != tc.want {
				t.Fatalf("clientSpeaksHTTP = %v, want %v", got, tc.want)
			}
			if tc.sends == nil && time.Since(start) > 2*firstBytesWait {
				t.Fatalf("waited %s for a silent client", time.Since(start))
			}
			if tc.sends != nil {
				// the peeked bytes must still be readable for forwarding
				buf := make([]byte, 4)
				if _, err := io.ReadFull(r, buf); err != nil || string(buf) != string(tc.sends[:4]) {
					t.Fatalf("buffered bytes lost: %q, %v", buf, err)
				}
			}
		})
	}
}

// TestClaimSession runs the claim query against a real Postgres. Set
// PROXY_TEST_DATABASE_URL to run it; it works in a throwaway schema.
func TestClaimSession(t *testing.T) {
	dbURL := os.Getenv("PROXY_TEST_DATABASE_URL")
	if dbURL == "" {
		t.Skip("PROXY_TEST_DATABASE_URL not set")
	}
	ctx := context.Background()
	schema := fmt.Sprintf("proxytest_%d", time.Now().UnixNano())

	admin, err := pgxpool.New(ctx, dbURL)
	if err != nil {
		t.Fatal(err)
	}
	defer admin.Close()
	if _, err := admin.Exec(ctx, "CREATE SCHEMA "+schema); err != nil {
		t.Fatal(err)
	}
	defer admin.Exec(ctx, "DROP SCHEMA "+schema+" CASCADE")

	cfg, err := pgxpool.ParseConfig(dbURL)
	if err != nil {
		t.Fatal(err)
	}
	cfg.ConnConfig.RuntimeParams["search_path"] = schema
	db, err = pgxpool.NewWithConfig(ctx, cfg)
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()

	// the columns the proxy uses, as the console's migrations create them
	mustExec := func(sql string, args ...any) {
		t.Helper()
		if _, err := db.Exec(ctx, sql, args...); err != nil {
			t.Fatalf("%s: %v", sql, err)
		}
	}
	mustExec(`CREATE TABLE console_machine (name varchar(64) PRIMARY KEY, hostport varchar(512) NOT NULL, secret_key varchar(256) NOT NULL)`)
	mustExec(`CREATE TABLE console_proxysession (
		id bigserial PRIMARY KEY, session_id varchar(36) UNIQUE NOT NULL,
		machine_id varchar(64) NOT NULL REFERENCES console_machine(name),
		proxy_url varchar(512) NOT NULL, claimed boolean NOT NULL DEFAULT false,
		claimed_by varchar(256), initial_req_is_http boolean NOT NULL,
		claim_token_hash varchar(64) NOT NULL DEFAULT '', created_at timestamptz NOT NULL DEFAULT now())`)
	mustExec(`INSERT INTO console_machine VALUES ('m1', '10.0.0.1:8000', 'daemon-secret')`)

	hash := func(token string) string {
		sum := sha256.Sum256([]byte(token))
		return hex.EncodeToString(sum[:])
	}
	addSession := func(id string, isHTTP bool, token string, age time.Duration) {
		t.Helper()
		tokenHash := ""
		if token != "" {
			tokenHash = hash(token)
		}
		mustExec(`INSERT INTO console_proxysession (session_id, machine_id, proxy_url, initial_req_is_http, claim_token_hash, created_at)
			VALUES ($1, 'm1', 'http://10.0.0.1:8000/x', $2, $3, now() - make_interval(secs => $4))`,
			id, isHTTP, tokenHash, age.Seconds())
	}
	claim := func(isHTTP bool, token string) string {
		s, err := claimSession(ctx, "attacker:1", isHTTP, token)
		if err != nil {
			return ""
		}
		return s.sessionID
	}

	addSession("shell", true, "right-token", 0)

	if got := claim(false, ""); got != "" {
		t.Fatalf("raw client claimed %q; it must never get a shell session", got)
	}
	if got := claim(true, ""); got != "" {
		t.Fatalf("http client without a token claimed %q", got)
	}
	if got := claim(true, "wrong-token"); got != "" {
		t.Fatalf("wrong token claimed %q", got)
	}
	if got := claim(true, "right-token"); got != "shell" {
		t.Fatalf("right token claimed %q, want shell", got)
	}
	if got := claim(true, "right-token"); got != "" {
		t.Fatalf("token reused to claim %q", got)
	}

	addSession("old-shell", true, "old-token", claimWindow+time.Second)
	if got := claim(true, "old-token"); got != "" {
		t.Fatalf("expired session %q was claimed", got)
	}

	addSession("vm", false, "", 0)
	if got := claim(true, "right-token"); got != "" {
		t.Fatalf("http client claimed raw session %q", got)
	}
	if got := claim(false, ""); got != "vm" {
		t.Fatalf("raw client claimed %q, want vm", got)
	}

	addSession("old-vm", false, "", claimWindow+time.Second)
	if got := claim(false, ""); got != "" {
		t.Fatalf("expired raw session %q was claimed", got)
	}

	// two clients racing for one session: exactly one wins
	addSession("race", false, "", 0)
	results := make(chan string, 2)
	for i := 0; i < 2; i++ {
		go func() { results <- claim(false, "") }()
	}
	wins := 0
	for i := 0; i < 2; i++ {
		if <-results == "race" {
			wins++
		}
	}
	if wins != 1 {
		t.Fatalf("%d clients claimed the same session, want 1", wins)
	}
}
