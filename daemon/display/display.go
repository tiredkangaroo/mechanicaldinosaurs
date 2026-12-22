// Package display bridges a browser's WebSocket to a VM's VNC server.
package display

import (
	"io"
	"net"
	"net/http"
	"sync"
	"time"

	"github.com/gorilla/websocket"
)

const (
	bufferSize = 32 * 1024
	// a ping keeps idle displays open through Cloudflare and other proxies, and
	// notices browsers that went away without closing the connection.
	pingInterval = 30 * time.Second
	pongWait     = 75 * time.Second
	writeWait    = 20 * time.Second
	// browsers only send input events and clipboard text
	maxClientMessage = 16 * 1024 * 1024
)

var upgrader = websocket.Upgrader{
	ReadBufferSize:  4096,
	WriteBufferSize: bufferSize,
	// Browsers never reach the daemon directly: the caller has already presented
	// the daemon's bearer secret, which a cross-site page can't have.
	CheckOrigin: func(*http.Request) bool { return true },
}

// Bridge upgrades the request to a WebSocket and copies bytes between it and vnc
// until either side closes. It always closes vnc.
func Bridge(w http.ResponseWriter, r *http.Request, vnc net.Conn) error {
	defer vnc.Close()
	ws, err := upgrader.Upgrade(w, r, nil)
	if err != nil {
		return err // Upgrade has already answered the request
	}
	defer ws.Close()

	done := make(chan struct{})
	var pings sync.WaitGroup
	pings.Add(1)
	go func() {
		defer pings.Done()
		ticker := time.NewTicker(pingInterval)
		defer ticker.Stop()
		for {
			select {
			case <-done:
				return
			case <-ticker.C:
				// WriteControl may be used alongside the writer below
				if ws.WriteControl(websocket.PingMessage, nil, time.Now().Add(writeWait)) != nil {
					return
				}
			}
		}
	}()

	// VNC server to browser
	go func() {
		// closing ws ends the read loop below
		defer ws.Close()
		buf := make([]byte, bufferSize)
		for {
			n, err := vnc.Read(buf)
			if n > 0 {
				ws.SetWriteDeadline(time.Now().Add(writeWait))
				if ws.WriteMessage(websocket.BinaryMessage, buf[:n]) != nil {
					return
				}
			}
			if err != nil {
				message := websocket.FormatCloseMessage(websocket.CloseNormalClosure, "the VM's display closed")
				ws.WriteControl(websocket.CloseMessage, message, time.Now().Add(time.Second))
				return
			}
		}
	}()

	// browser to VNC server
	ws.SetReadLimit(maxClientMessage)
	alive := func(string) error { return ws.SetReadDeadline(time.Now().Add(pongWait)) }
	alive("")
	ws.SetPongHandler(alive)
	for {
		kind, message, err := ws.NextReader()
		if err != nil {
			break
		}
		if kind != websocket.BinaryMessage {
			continue
		}
		if _, err := io.Copy(vnc, message); err != nil {
			break
		}
	}
	close(done)
	pings.Wait()
	return nil
}
