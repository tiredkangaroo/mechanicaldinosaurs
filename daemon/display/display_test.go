package display

import (
	"bytes"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/gorilla/websocket"
)

func TestBridgeCopiesBothWaysAndCloses(t *testing.T) {
	daemonSide, vnc := net.Pipe()
	finished := make(chan struct{})
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		Bridge(w, r, daemonSide)
		close(finished)
	}))
	defer srv.Close()

	ws, _, err := websocket.DefaultDialer.Dial("ws"+strings.TrimPrefix(srv.URL, "http"), nil)
	if err != nil {
		t.Fatal(err)
	}
	defer ws.Close()

	go vnc.Write([]byte("RFB 003.008\n"))
	kind, got, err := ws.ReadMessage()
	if err != nil || kind != websocket.BinaryMessage || string(got) != "RFB 003.008\n" {
		t.Fatalf("browser got %d %q, %v", kind, got, err)
	}

	sent := bytes.Repeat([]byte{0, 1, 0xff}, 1000)
	go ws.WriteMessage(websocket.BinaryMessage, sent)
	received := make([]byte, len(sent))
	if _, err := io.ReadFull(vnc, received); err != nil || !bytes.Equal(received, sent) {
		t.Fatalf("VNC server got different bytes (%v)", err)
	}

	vnc.Close() // the VM stops
	if _, _, err := ws.ReadMessage(); err == nil {
		t.Error("the browser's connection should close with the display")
	}
	select {
	case <-finished:
	case <-time.After(5 * time.Second):
		t.Fatal("Bridge did not return")
	}
}
