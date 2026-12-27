package main

import (
	"errors"
	"strings"
	"testing"
	"time"

	"github.com/tiredkangaroo/mechanicaldinosaurs/server"
)

func tunnelNames() *clusterNames {
	web := podOwner{Kind: kindDeployment, Namespace: "prod", Name: "web"}
	return &clusterNames{
		hosts:     map[string]string{"10.43.0.9": "web-svc.prod", "10.43.0.10": "db.prod"},
		owners:    map[string]podOwner{"10.43.0.9": web},
		hostPorts: map[uint16]podOwner{30080: web, 3432: web},
		routes: []tunnelRoute{
			{Hostname: "a.example.com", Service: "http://10.43.0.9:80"},
			{Hostname: "b.example.com", Service: "http://10.43.0.9"},
			{Machines: []string{"box"}, Hostname: "Secure.example.com", Service: "https://localhost:8443"},
			{Machines: []string{"other"}, Hostname: "other.example.com", Service: "https://127.0.0.1:8443"},
			{Hostname: "*.wild.example.com", Service: "http://localhost:30080"},
			{Hostname: "ssh.example.com", Service: "ssh://db.prod.svc.cluster.local"},
			{Service: "http_status:404"},
		},
	}
}

func TestTunnelRequests(t *testing.T) {
	c := tunnelNames()
	for name, test := range map[string]struct {
		target     string
		port       uint16
		host       string
		workload   server.NetworkWorkload
		wantName   string
		wantHost   string
		wantDetail string
	}{
		"cluster address":      {"10.43.0.9", 80, "b.example.com", server.NetworkWorkload{}, "web", "b.example.com", ""},
		"node port":            {"127.0.0.1", 30080, "x.wild.example.com", server.NetworkWorkload{}, "web", "x.wild.example.com", ""},
		"load balancer":        {"127.0.0.1", 3432, "llms.example.com", server.NetworkWorkload{}, "web", "llms.example.com", ""},
		"local service":        {"127.0.0.1", 8443, "secure.example.com", server.NetworkWorkload{Kind: "service", Name: "web.service"}, "web.service", "secure.example.com", ""},
		"hostname was changed": {"127.0.0.1", 8443, "localhost", server.NetworkWorkload{}, "", "secure.example.com", "127.0.0.1:8443"},
		"unknown hostname":     {"10.43.0.9", 80, "", server.NetworkWorkload{}, "web", "a.example.com, b.example.com", ""},
		"not a deployment":     {"10.43.0.10", 30080, "x", server.NetworkWorkload{}, "", "x", "db.prod"},
		"no route":             {"2001:db8::1", 99, "x.example", server.NetworkWorkload{}, "", "x.example", "[2001:db8::1]:99"},
	} {
		e := c.entry("box", server.NetworkRecord{
			Tunnel: true, Direction: "in", RemoteIP: "198.51.100.1", Target: test.target, Port: test.port, PublicHost: test.host, Workload: test.workload, Sent: 5,
		})
		if e.name != test.wantName || e.PublicHost != test.wantHost || e.Workload.Detail != test.wantDetail || e.Local || !e.Tunnel || e.RemoteIP != "198.51.100.1" || e.Sent != 5 {
			t.Errorf("%s: got %+v", name, e)
		}
	}
}

func TestTunnelConnections(t *testing.T) {
	c := tunnelNames()
	record := server.NetworkRecord{
		Tunnel: true, Direction: "out", Workload: server.NetworkWorkload{Kind: "service", Name: "cloudflared.service"},
		RemoteIP: "::1", Port: 8443, Local: true, Sent: 1, Received: 2,
	}
	e := c.entry("box", record)
	if e.PublicHost != "secure.example.com" || e.Direction != "in" || e.RemoteIP != "" || e.Local || e.Sent != 2 || e.Received != 1 || e.name != "" {
		t.Errorf("got %+v", e)
	}
	record.RemoteIP, record.RemoteHost, record.Port = "10.43.0.10", "db.prod.svc.cluster.local", 22
	if e := c.entry("box", record); e.PublicHost != "ssh.example.com" || e.Workload.Detail != "db.prod" {
		t.Errorf("by name: got %+v", e)
	}
	record.RemoteIP, record.RemoteHost, record.Port = "127.0.0.1", "", 8443
	record.Listener = server.NetworkWorkload{Kind: "service", Name: "web.service"}
	if e := c.entry("box", record); e.kind != "service" || e.name != "web.service" || !e.Tunnel {
		t.Errorf("to a local service: got %+v", e)
	}
	// to Cloudflare itself
	record.RemoteIP, record.RemoteHost, record.Port, record.Local = "198.51.100.7", "", 7844, false
	if e := c.entry("box", record); e.Tunnel || e.Direction != "out" || e.name != "cloudflared.service" || e.Sent != 1 {
		t.Errorf("got %+v", e)
	}
}

func TestPublicHostFits(t *testing.T) {
	var routes []tunnelRoute
	for _, c := range "abcdefgh" {
		routes = append(routes, tunnelRoute{Hostname: strings.Repeat(string(c), 60) + ".example"})
	}
	if got := publicHost("", routes); len(got) > maxPublicHost || !strings.HasPrefix(got, "aaa") || !strings.HasSuffix(got, ".example") {
		t.Errorf("got %q", got)
	}
}

func TestRefreshRoutes(t *testing.T) {
	previous := fetchTunnelRoutes
	t.Cleanup(func() { fetchTunnelRoutes = previous })
	calls := 0
	var fail error
	fetchTunnelRoutes = func() ([]tunnelRoute, error) {
		calls++
		return []tunnelRoute{{Hostname: "a.example.com"}}, fail
	}
	var c clusterNames
	now := time.Now()
	tunnel := []server.NetworkRecord{{Tunnel: true}}
	for i, step := range []struct {
		after   time.Duration
		records []server.NetworkRecord
		fail    error
		calls   int
	}{
		{0, []server.NetworkRecord{{}}, nil, 0},
		{0, tunnel, nil, 1},
		{time.Minute, tunnel, nil, 1},
		{6 * time.Minute, tunnel, errors.New("down"), 2},
		{6*time.Minute + 30*time.Second, tunnel, nil, 2},
		{8 * time.Minute, tunnel, nil, 3},
	} {
		fail = step.fail
		c.refreshRoutes(now.Add(step.after), step.records)
		if calls != step.calls || (calls > 0 && len(c.routes) != 1) {
			t.Errorf("step %d: %d calls, routes %v", i, calls, c.routes)
		}
	}
}
