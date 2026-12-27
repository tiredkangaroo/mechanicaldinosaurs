package main

import (
	"log/slog"
	"net"
	"net/http"
	"net/netip"
	"net/url"
	"slices"
	"strconv"
	"strings"
	"time"

	"github.com/tiredkangaroo/mechanicaldinosaurs/server"
)

// What comes in through a Cloudflare tunnel is recorded by the daemon as going to an address
// on the machine or in the cluster. This finds the deployment there, and if the daemon
// couldn't read which hostname was requested, the hostnames whose routes go to that address.

const (
	routesMaxAge     = 5 * time.Minute
	routesRetryAfter = time.Minute
	maxPublicHost    = 256 // the column's size
)

// tunnelRoute is a public hostname and where a tunnel passes its requests on to.
type tunnelRoute struct {
	Machines []string `json:"machines"` // that run the tunnel; empty if unknown
	Hostname string   `json:"hostname"` // can start with "*."; empty for every hostname
	Service  string   `json:"service"`  // e.g. http://localhost:8000
}

var fetchTunnelRoutes = func() ([]tunnelRoute, error) {
	var answer struct {
		Routes []tunnelRoute `json:"routes"`
	}
	err := consoleRequest(http.MethodGet, "/internal/network/routes/", nil, &answer)
	return answer.Routes, err
}

// refreshRoutes asks for the routes again if they are old and one of records needs them.
// If that fails, the old ones stay.
func (c *clusterNames) refreshRoutes(now time.Time, records []server.NetworkRecord) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if now.Sub(c.routesFetchedAt) < routesMaxAge || !slices.ContainsFunc(records, func(r server.NetworkRecord) bool { return r.Tunnel }) {
		return
	}
	routes, err := fetchTunnelRoutes()
	if err != nil {
		slog.Warn("could not read tunnel routes for the network log", "error", err)
		c.routesFetchedAt = now.Add(routesRetryAfter - routesMaxAge)
		return
	}
	c.routes, c.routesFetchedAt = routes, now
}

var schemePorts = map[string]string{"http": "80", "https": "443", "ssh": "22", "rdp": "3389", "smb": "445"}

func isLoopback(host string) bool {
	ip, err := netip.ParseAddr(host)
	return host == "localhost" || (err == nil && ip.IsLoopback())
}

// goesTo tells whether the route is for an address, which may also have a name.
func (t tunnelRoute) goesTo(machine, ip, name string, port uint16) bool {
	service, err := url.Parse(t.Service)
	if err != nil || (len(t.Machines) > 0 && !slices.Contains(t.Machines, machine)) {
		return false
	}
	servicePort := service.Port()
	if servicePort == "" {
		servicePort = schemePorts[service.Scheme]
	}
	host := strings.ToLower(service.Hostname())
	return host != "" && servicePort == strconv.Itoa(int(port)) &&
		(host == ip || host == name || (isLoopback(host) && isLoopback(ip)))
}

func (t tunnelRoute) serves(host string) bool {
	hostname := strings.ToLower(t.Hostname)
	if suffix, ok := strings.CutPrefix(hostname, "*"); ok {
		return strings.HasSuffix(host, suffix)
	}
	return hostname == "" || hostname == host
}

// publicHost says which hostname was requested, given what the daemon read.
func publicHost(host string, routes []tunnelRoute) string {
	var names []string
	for _, route := range routes {
		if host != "" && route.serves(host) {
			return host
		}
		if name := strings.ToLower(route.Hostname); name != "" && !slices.Contains(names, name) {
			names = append(names, name)
		}
	}
	// a route can give the service another hostname than the one that was requested
	if host != "" && (len(names) != 1 || strings.HasPrefix(names[0], "*")) {
		return host
	}
	slices.Sort(names)
	for len(strings.Join(names, ", ")) > maxPublicHost {
		names = names[:len(names)-1]
	}
	return strings.Join(names, ", ")
}

// tunnelEntry returns the entry for the deployment or service that got what a tunnel
// passed on. It returns false for other connections that cloudflared makes.
func (c *clusterNames) tunnelEntry(machine string, r server.NetworkRecord) (networkEntry, bool) {
	ip, name := r.Target, ""
	if r.Direction == server.NetworkOut {
		ip, name = r.RemoteIP, r.RemoteHost
	}
	var routes []tunnelRoute
	for _, route := range c.routes {
		if route.goesTo(machine, ip, name, r.Port) {
			routes = append(routes, route)
		}
	}
	if r.Direction == server.NetworkOut {
		if len(routes) == 0 {
			return networkEntry{}, false
		}
		r.Workload = server.NetworkWorkload{} // so far, cloudflared itself
		r.Direction, r.RemoteHost, r.RemoteIP, r.Local = server.NetworkIn, "", "", false
		r.Sent, r.Received = r.Received, r.Sent
	}
	r.PublicHost = publicHost(r.PublicHost, routes)

	e := networkEntry{NetworkRecord: r, kind: r.Workload.Kind, namespace: r.Workload.Namespace, name: r.Workload.Name}
	if e.kind != "" {
		if owner, ok := c.pods[r.Workload.PodUID]; ok && r.Workload.PodUID != "" {
			e.kind, e.namespace, e.name = owner.Kind, owner.Namespace, owner.Name
		}
		return e, true
	}
	owner, ok := c.owners[ip]
	if _, known := c.hosts[ip]; !ok && !known {
		owner, ok = c.nodePorts[r.Port] // on the machine's own address
	}
	if ok {
		e.kind, e.namespace, e.name, e.Workload.Detail = owner.Kind, owner.Namespace, owner.Name, ""
	} else if e.Workload.Detail == "" {
		if e.Workload.Detail = c.hosts[ip]; e.Workload.Detail == "" {
			e.Workload.Detail = net.JoinHostPort(ip, strconv.Itoa(int(r.Port)))
		}
	}
	return e, true
}
