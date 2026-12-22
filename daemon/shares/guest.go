package shares

import (
	"context"
	"fmt"
	"io"
	"log/slog"
	"net"
	"net/http"
	"strings"
	"sync"
	"time"

	"github.com/tiredkangaroo/mechanicaldinosaurs/server"
	"golang.org/x/net/webdav"
)

// GuestServer serves the folders to VMs, as WebDAV network drives. It listens on
// the host's address on the VMs' own network, not on the daemon's API port.
type GuestServer struct {
	store *Store
	// address finds the host:port to listen on. It can fail while libvirt or the
	// VMs' network is still starting, so Run keeps trying.
	address func() (string, error)
	// Launches takes what launched VMs report about themselves, under /launch/.
	Launches http.Handler

	mu   sync.Mutex
	addr string
	err  error
}

func NewGuestServer(store *Store, address func() (string, error)) *GuestServer {
	return &GuestServer{store: store, address: address, err: fmt.Errorf("the file server is still starting")}
}

const (
	retryInterval     = 10 * time.Second
	readHeaderTimeout = 15 * time.Second
	idleTimeout       = 5 * time.Minute
)

// Run listens and serves until ctx is done, trying again whenever it fails.
func (g *GuestServer) Run(ctx context.Context) {
	for ctx.Err() == nil {
		err := g.serve(ctx)
		if ctx.Err() != nil {
			return
		}
		slog.Error("shared folders are not reachable from VMs; trying again", "error", err)
		g.setState("", err)
		select {
		case <-ctx.Done():
		case <-time.After(retryInterval):
		}
	}
}

func (g *GuestServer) serve(ctx context.Context) error {
	addr, err := g.address()
	if err != nil {
		return err
	}
	listener, err := net.Listen("tcp", addr)
	if err != nil {
		return err
	}
	g.setState(listener.Addr().String(), nil)
	slog.Info("serving shared folders to VMs", "address", listener.Addr())
	srv := &http.Server{Handler: g, ReadHeaderTimeout: readHeaderTimeout, IdleTimeout: idleTimeout}
	stop := context.AfterFunc(ctx, func() { srv.Close() })
	defer stop()
	return srv.Serve(listener)
}

func (g *GuestServer) setState(addr string, err error) {
	g.mu.Lock()
	defer g.mu.Unlock()
	g.addr, g.err = addr, err
}

// BaseURL is where VMs reach this server.
func (g *GuestServer) BaseURL() (string, error) {
	g.mu.Lock()
	defer g.mu.Unlock()
	if g.err != nil {
		return "", g.err
	}
	return "http://" + g.addr, nil
}

// Mount says how a VM connects to its folder.
func (g *GuestServer) Mount(f *Folder) server.SharedFolderMount {
	g.mu.Lock()
	defer g.mu.Unlock()
	if g.err != nil {
		return server.SharedFolderMount{Error: g.err.Error()}
	}
	base, token := "http://"+g.addr, f.settings.Token
	script := base + "/setup/" + token
	return server.SharedFolderMount{
		URL:            base + "/" + token + "/",
		LinuxCommand:   fmt.Sprintf("(wget -qO- %s.sh || curl -fsS %s.sh) | sudo sh", script, script),
		WindowsCommand: fmt.Sprintf("irm %s.ps1 | iex", script),
	}
}

// emptyRoot answers what lies above the folders. Windows asks about the server's
// root before it connects; it learns only that this is a WebDAV server.
var emptyRoot = &webdav.Handler{FileSystem: webdav.NewMemFS(), LockSystem: webdav.NewMemLS()}

func (g *GuestServer) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("X-Content-Type-Options", "nosniff")
	first, rest, _ := strings.Cut(strings.TrimPrefix(r.URL.Path, "/"), "/")
	switch {
	case first == "" && rest == "" && (r.Method == http.MethodOptions || r.Method == "PROPFIND"):
		emptyRoot.ServeHTTP(w, r)
		return
	case first == "launch" && g.Launches != nil:
		g.Launches.ServeHTTP(w, r)
		return
	case first == "setup" && r.Method == http.MethodGet:
		g.serveSetup(w, r, rest)
		return
	}
	folder, ok := g.store.byToken(first)
	if !ok {
		http.NotFound(w, r)
		return
	}
	if r.Method == http.MethodPut {
		// refuse a file that can't fit before the old one is replaced
		if used, limit := folder.Usage(); r.ContentLength > limit-used+folder.sizeAt(rest) {
			http.Error(w, ErrFull.Error(), http.StatusInsufficientStorage)
			return
		}
	}
	folder.dav.ServeHTTP(w, r)
}

func (f *Folder) sizeAt(name string) int64 {
	if p, err := resolveEntry(name); err == nil {
		if info, err := f.root.Lstat(p); err == nil && info.Mode().IsRegular() {
			return info.Size()
		}
	}
	return 0
}

func (g *GuestServer) serveSetup(w http.ResponseWriter, r *http.Request, file string) {
	token, kind, _ := strings.Cut(file, ".")
	script, known := map[string]string{"sh": linuxSetup, "ps1": windowsSetup}[kind]
	folder, ok := g.store.byToken(token)
	if !ok || !known {
		http.NotFound(w, r)
		return
	}
	// both parts of the URL come from the daemon: an address and a base32 token
	w.Header().Set("Content-Type", "text/plain; charset=utf-8")
	io.WriteString(w, strings.ReplaceAll(script, "@URL@", g.Mount(folder).URL))
}
