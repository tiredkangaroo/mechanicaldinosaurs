package netlog

import (
	"bytes"
	"log/slog"
	"net"
	"net/netip"
	"os"
	"path/filepath"
	"strings"
	"time"

	"github.com/tiredkangaroo/mechanicaldinosaurs/server"
)

// Visitors of a Cloudflare tunnel only connect to Cloudflare; what reaches this machine is
// cloudflared connecting to a service here. Who visits which hostname is in the requests that
// it passes on, which are readable unless the tunnel's route uses HTTPS.

const tunnelProcess = "cloudflared"

// request is what is kept of an HTTP request.
type request struct {
	at      time.Time
	before  flowValue // what its connection had transferred before it
	host    string
	visitor netip.Addr
}

// parseRequest reads the Host and Cf-Connecting-Ip headers of an HTTP request and nothing
// else of it. Its end may be missing. The data can also be from the middle of an upload.
func parseRequest(data []byte) (request, bool) {
	var req request
	known := false
	for _, method := range httpMethods {
		known = known || bytes.HasPrefix(data, []byte(method))
	}
	if !known {
		return req, false
	}
	first, rest, complete := bytes.Cut(data, []byte("\r\n"))
	if !complete {
		return req, true // a very long address
	}
	if !bytes.HasSuffix(first, []byte(" HTTP/1.1")) && !bytes.HasSuffix(first, []byte(" HTTP/1.0")) {
		return req, false
	}
	for {
		line, after, complete := bytes.Cut(rest, []byte("\r\n"))
		if !complete || len(line) == 0 {
			return req, true
		}
		rest = after
		name, value, _ := bytes.Cut(line, []byte(":"))
		switch strings.ToLower(string(name)) {
		case "host":
			host := string(bytes.TrimSpace(value))
			if name, _, err := net.SplitHostPort(host); err == nil {
				host = name
			}
			req.host = cleanName(host)
		case "cf-connecting-ip":
			if ip, err := netip.ParseAddr(string(bytes.TrimSpace(value))); err == nil {
				req.visitor = ip.Unmap().WithZone("")
			}
		}
	}
}

func (r *Recorder) dropRequests(key flowKey) {
	r.requestsLen -= len(r.requests[key])
	delete(r.requests, key)
}

// connectionOwners returns the control group at each end of the connections, by the
// connection as that end sees it (without a control group).
func connectionOwners(counted map[flowKey]flowValue, needed bool) map[flowKey]uint64 {
	owners := map[flowKey]uint64{}
	if needed {
		for key := range counted {
			cgroup := key.Cgroup
			key.Cgroup = 0
			owners[key] = cgroup
		}
	}
	return owners
}

// describeRequest is like describe, for what cloudflared passes on over a connection. It is
// recorded for the service that gets it. Kubernetes services aren't at the other end of the
// connection, but only the automation engine knows those, by their address.
func (r *Recorder) describeRequest(key flowKey, req request, owners map[flowKey]uint64) server.NetworkRecord {
	record := server.NetworkRecord{
		Direction: server.NetworkIn, Protocol: protocolNames[key.Protocol], Port: key.remotePort(),
		Tunnel: true, PublicHost: req.host, Target: netip.AddrFrom16(key.Remote).Unmap().String(),
	}
	if req.visitor.IsValid() {
		record.RemoteIP = req.visitor.String()
	}
	record.Workload = r.listener(key, owners)
	return record
}

// listener returns what is at the other end of a connection, if that's on this machine.
func (r *Recorder) listener(key flowKey, owners map[flowKey]uint64) server.NetworkWorkload {
	other := key
	other.Cgroup = 0
	other.Local, other.Remote = key.Remote, key.Local
	other.LocalPort, other.RemotePort = key.RemotePort, key.LocalPort
	if cgroup, ok := owners[other]; ok {
		return r.workloads.lookup(cgroup)
	}
	return server.NetworkWorkload{}
}

// findTunnels tells the kernel which control groups have a cloudflared in them.
func (r *Recorder) findTunnels() {
	tunnels := map[uint64]bool{}
	for _, path := range cgroupsOf("/proc", tunnelProcess) {
		if id, ok := cgroupID(filepath.Join(cgroupRoot, path)); ok && len(tunnels) < maxTunnels {
			tunnels[id] = true
		}
	}
	if err := r.capture.watchTunnels(tunnels); err != nil {
		slog.Warn("could not watch Cloudflare tunnels for the network log", "error", err)
	}
	r.namesMu.Lock()
	defer r.namesMu.Unlock()
	r.tunnels = tunnels
}

// cgroupsOf returns the control groups of the processes with this name.
func cgroupsOf(proc, name string) []string {
	var paths []string
	names, _ := filepath.Glob(filepath.Join(proc, "[0-9]*", "comm"))
	for _, file := range names {
		if comm, err := os.ReadFile(file); err != nil || strings.TrimSpace(string(comm)) != name {
			continue
		}
		cgroups, _ := os.ReadFile(filepath.Join(filepath.Dir(file), "cgroup"))
		for line := range strings.Lines(string(cgroups)) {
			if path, ok := strings.CutPrefix(strings.TrimSpace(line), "0::"); ok {
				paths = append(paths, path)
			}
		}
	}
	return paths
}
