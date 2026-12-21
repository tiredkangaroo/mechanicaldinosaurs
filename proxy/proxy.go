package main

import (
	"bufio"
	"bytes"
	"context"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"net/url"
	"os"
	"strconv"
	"sync"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
)

var PORT = os.Getenv("PORT")
var DISCONNECT_PORT = os.Getenv("DISCONNECT_PORT")
var DISCONNECT_SECRET = os.Getenv("DISCONNECT_SECRET")
var DATABASE_URL = os.Getenv("DATABASE_URL")

// claimWindow is how long after creation a session can be claimed. The console
// reads the same PROXY_SESSION_CLAIM_SECONDS variable and cleans up older ones.
var claimWindow = claimWindowFromEnv()

// how long to wait for a client to speak first before treating it as a raw TCP
// (VNC) client; VNC clients wait for the server, so they never send anything first.
const firstBytesWait = 750 * time.Millisecond

// how long a client has to finish sending its initial HTTP request.
const httpRequestWait = 10 * time.Second

var db *pgxpool.Pool

func claimWindowFromEnv() time.Duration {
	seconds, err := strconv.Atoi(os.Getenv("PROXY_SESSION_CLAIM_SECONDS"))
	if err != nil || seconds <= 0 {
		seconds = 60
	}
	return time.Duration(seconds) * time.Second
}

var sessionIDsToErrChan = make(map[string]chan error)
var sessionIDsToErrChanLock = &sync.Mutex{}

func main() {
	if len(DISCONNECT_SECRET) != 128 {
		log.Fatalf("DISCONNECT_SECRET must be 128 characters long")
	}

	var err error
	// a pool, not a single *pgx.Conn: connections are handled concurrently and a
	// pgx.Conn is not safe for concurrent use (the pool also reconnects).
	db, err = pgxpool.New(context.Background(), DATABASE_URL)
	if err != nil {
		log.Fatalf("failed to connect to database: %v", err)
	}
	defer db.Close()

	listener, err := net.Listen("tcp", ":"+PORT)
	if err != nil {
		log.Fatalf("Failed to start listener: %v", err)
	}
	defer listener.Close()

	disconnectListener, err := net.Listen("tcp", ":"+DISCONNECT_PORT)
	if err != nil {
		log.Fatalf("Failed to start disconnect listener: %v", err)
	}
	defer disconnectListener.Close()

	go func() {
		for {
			conn, err := disconnectListener.Accept()
			if err != nil {
				log.Printf("failed to accept disconnect connection: %v", err)
				continue
			}
			go handleDisconnect(conn)
		}
	}()

	log.Printf("listening on port %s", PORT)
	log.Printf("disconnect listener on port %s", DISCONNECT_PORT)

	for {
		conn, err := listener.Accept()
		if err != nil {
			log.Printf("failed to accept connection: %v", err)
			continue
		}
		go handleConnection(conn)
	}
}

// claimedSession is a session the proxy has atomically claimed for one client.
type claimedSession struct {
	sessionID        string
	proxyURL         string
	createdAt        time.Time
	initialReqIsHTTP bool
	hostport         string
	secretKey        string
}

// claimQuery atomically claims at most one unclaimed session that is still within
// the claim window. $1 is the client address, $2 whether the client sent an HTTP
// request, $3 the SHA-256 of its claim token ("" for raw clients) and $4 the claim
// window in seconds.
//
// An HTTP client (a shell's WebSocket) gets only the session whose token hash it
// presented. A raw TCP client (a VNC/SPICE viewer, which can't present a token)
// gets only a raw session, never a shell. FOR UPDATE SKIP LOCKED plus the
// claimed = FALSE recheck make sure two clients can't claim the same session.
const claimQuery = `
UPDATE console_proxysession s
	SET claimed = TRUE, claimed_by = $1
	FROM console_machine m
	WHERE s.machine_id = m.name
	AND s.claimed = FALSE
	AND s.id = (
		SELECT c.id FROM console_proxysession c
		WHERE c.claimed = FALSE
			AND c.initial_req_is_http = $2
			AND c.created_at > now() - make_interval(secs => $4)
			AND (NOT $2 OR (c.claim_token_hash <> '' AND c.claim_token_hash = $3))
		ORDER BY c.created_at DESC
		LIMIT 1
		FOR UPDATE SKIP LOCKED
	)
	RETURNING s.session_id, s.proxy_url, s.created_at, s.initial_req_is_http, m.hostport, m.secret_key
`

func claimSession(ctx context.Context, clientAddr string, isHTTP bool, token string) (*claimedSession, error) {
	tokenHash := ""
	if isHTTP {
		if token == "" {
			return nil, errors.New("no claim token presented")
		}
		sum := sha256.Sum256([]byte(token))
		tokenHash = hex.EncodeToString(sum[:])
	}
	var c claimedSession
	err := db.QueryRow(ctx, claimQuery, clientAddr, isHTTP, tokenHash, claimWindow.Seconds()).Scan(
		&c.sessionID, &c.proxyURL, &c.createdAt, &c.initialReqIsHTTP, &c.hostport, &c.secretKey,
	)
	if err == pgx.ErrNoRows {
		return nil, errors.New("no matching unclaimed session")
	}
	if err != nil {
		return nil, fmt.Errorf("database error: %w", err)
	}
	return &c, nil
}

// clientSpeaksHTTP waits briefly for the client's first bytes and reports whether
// they start an HTTP request. A client that sends nothing (VNC waits for the server
// to speak first) or sends something else (SPICE) is a raw TCP client. Bytes read
// here stay buffered in r.
func clientSpeaksHTTP(conn net.Conn, r *bufio.Reader) bool {
	conn.SetReadDeadline(time.Now().Add(firstBytesWait))
	defer conn.SetReadDeadline(time.Time{})
	head, _ := r.Peek(4)
	return bytes.Equal(head, []byte("GET "))
}

func handleConnection(clientConn net.Conn) {
	defer clientConn.Close()

	clientAddr := clientConn.RemoteAddr().String()
	clientReader := bufio.NewReader(clientConn)

	isHTTP := clientSpeaksHTTP(clientConn, clientReader)
	var req *http.Request
	token := ""
	if isHTTP {
		clientConn.SetReadDeadline(time.Now().Add(httpRequestWait))
		var err error
		req, err = http.ReadRequest(clientReader)
		clientConn.SetReadDeadline(time.Time{})
		if err != nil {
			log.Printf("failed to read initial HTTP request from %s: %v", clientAddr, err)
			return
		}
		token = req.URL.Query().Get("token")
	}

	session, err := claimSession(context.Background(), clientAddr, isHTTP, token)
	if err != nil {
		log.Printf("refused connection from %s (http: %t): %v", clientAddr, isHTTP, err)
		if isHTTP {
			io.WriteString(clientConn, "HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
		}
		return
	}
	sessionID, proxyURL, createdAt, hostport, secretKey := session.sessionID, session.proxyURL, session.createdAt, session.hostport, session.secretKey

	defer func() {
		deleteQuery := `DELETE FROM console_proxysession WHERE session_id = $1`
		if _, err := db.Exec(context.Background(), deleteQuery, sessionID); err != nil {
			log.Printf("failed to delete session %s after closing: %v", sessionID, err)
		} else {
			log.Printf("successfully deleted session %s from database", sessionID)
		}
	}()

	log.Printf("forwarding connection from %s to %s (created at %s, session id: %s)", clientAddr, proxyURL, createdAt.String(), sessionID)

	daemonConn, err := net.DialTimeout("tcp", hostport, 5*time.Second)
	if err != nil {
		log.Printf("failed to connect to backend %s: %v", hostport, err)
		return
	}
	defer daemonConn.Close()

	// Parse target destination URL from DB
	targetURL, err := url.Parse(proxyURL)
	if err != nil {
		log.Printf("failed to parse proxyURL %s: %v", proxyURL, err)
		return
	}

	if !isHTTP {
		req, err = http.NewRequest("GET", proxyURL, nil)
		if err != nil {
			log.Printf("failed to create request: %v", err)
			return
		}
	}

	// update dest
	req.URL.Scheme = "http"
	req.URL.Host = hostport
	req.URL.Path = targetURL.Path
	req.URL.RawQuery = targetURL.RawQuery
	req.Host = hostport
	req.RequestURI = "" // clear RequestURI so req.Write uses req.URL
	req.Header.Set("Authorization", "Bearer "+secretKey)

	if err := req.Write(daemonConn); err != nil {
		log.Printf("failed to write request: %v", err)
		return
	}

	errChan := make(chan error, 3)

	sessionIDsToErrChanLock.Lock()
	sessionIDsToErrChan[sessionID] = errChan
	sessionIDsToErrChanLock.Unlock()

	defer func() {
		sessionIDsToErrChanLock.Lock()
		delete(sessionIDsToErrChan, sessionID)
		sessionIDsToErrChanLock.Unlock()
	}()

	// Read from clientReader instead of clientConn to prevent losing buffered bytes
	go func() {
		_, err := io.Copy(daemonConn, clientReader)
		errChan <- err
	}()

	// daemon to client
	go func() {
		_, err := io.Copy(clientConn, daemonConn)
		errChan <- err
	}()

	if err := <-errChan; err != nil {
		log.Printf("connection closed for session %s: %v", sessionID, err)
	}
}

func handleDisconnect(conn net.Conn) {
	defer conn.Close()

	secret := make([]byte, 128)
	if _, err := io.ReadFull(conn, secret); err != nil {
		log.Printf("failed to read complete secret: %v", err)
		return
	}

	if subtle.ConstantTimeCompare(secret, []byte(DISCONNECT_SECRET)) != 1 {
		log.Printf("unauthorized disconnect attempt from %s", conn.RemoteAddr())
		return
	}

	sessionID := make([]byte, 36)
	if _, err := io.ReadFull(conn, sessionID); err != nil {
		log.Printf("failed to read complete session ID: %v", err)
		return
	}

	sessionIDStr := string(sessionID)
	log.Printf("received disconnect request for session ID: %s", sessionIDStr)

	sessionIDsToErrChanLock.Lock()
	errChan, exists := sessionIDsToErrChan[sessionIDStr]
	if exists {
		// remove it immediately so double-disconnect requests don't duplicate efforts
		delete(sessionIDsToErrChan, sessionIDStr)
	}
	sessionIDsToErrChanLock.Unlock()

	if !exists {
		log.Printf("no active connection found for session ID: %s", sessionIDStr)
		return
	}

	// this safe send works because errChan is buffered to 3 items
	errChan <- fmt.Errorf("disconnect requested remotely")
	log.Printf("successfully sent disconnect signal for session ID: %s", sessionIDStr)
}
