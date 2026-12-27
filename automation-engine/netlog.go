package main

import (
	"context"
	"crypto/md5"
	"encoding/json"
	"log/slog"
	"net/http"
	"strings"
	"sync"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/tiredkangaroo/mechanicaldinosaurs/server"
)

// The daemons record which hosts their machine talks to. The engine collects that for the
// console's network log, and adds what only Kubernetes knows: which deployment a pod or an
// address belongs to. The tables are NetworkLogEntry and NetworkLogCollector in
// console/models.py.

const (
	networkPollInterval = 10 * time.Second
	networkRetention    = 7 * 24 * time.Hour
	networkPruneEvery   = 10 * time.Minute
	workloadsMaxAge     = time.Minute
	maxNetworkRequests  = 20 // per machine at a time, to catch up after the engine was down

	kindDeployment = "deployment"
)

type podOwner struct {
	UID       string `json:"uid"`
	Kind      string `json:"kind"` // "deployment", or "pod" if it doesn't belong to one
	Namespace string `json:"namespace"`
	Name      string `json:"name"`
	IP        string `json:"ip"`
}

type clusterService struct {
	Namespace  string   `json:"namespace"`
	Name       string   `json:"name"`
	IP         string   `json:"ip"`
	HostPorts  []uint16 `json:"host_ports"` // where it is reachable on the machines' own addresses
	Deployment string   `json:"deployment"` // empty if it's for something else
}

type clusterWorkloads struct {
	Pods     []podOwner       `json:"pods"`
	Services []clusterService `json:"services"`
}

var fetchNetworkWorkloads = func() (*clusterWorkloads, error) {
	var w clusterWorkloads
	if err := consoleRequest(http.MethodGet, "/internal/network/workloads/", nil, &w); err != nil {
		return nil, err
	}
	return &w, nil
}

var callNetworkLog = func(m Machine, req server.NetworkLogReq) (*server.NetworkLog, error) {
	return server.Call(server.GetNetworkLogRequest, m.Hostport, req, m.Secret)
}

// clusterNames finds deployments by pod and by address.
type clusterNames struct {
	mu        sync.Mutex
	fetchedAt time.Time
	pods      map[string]podOwner // by UID; those that are gone stay for the records still to come
	hosts     map[string]string   // names of the pods and services there are now, by address
	owners    map[string]podOwner // what those belong to, by address
	hostPorts map[uint16]podOwner

	routesFetchedAt time.Time
	routes          []tunnelRoute
}

// refresh asks the console again if the answer is old, or a record has a pod that isn't
// in it, but not more than once in a poll.
func (c *clusterNames) refresh(now time.Time, records []server.NetworkRecord) {
	c.mu.Lock()
	defer c.mu.Unlock()
	age := now.Sub(c.fetchedAt)
	stale := age > workloadsMaxAge
	for _, r := range records {
		if _, ok := c.pods[r.Workload.PodUID]; r.Workload.PodUID != "" && !ok {
			stale = stale || age >= networkPollInterval/2
		}
	}
	if !stale {
		return
	}
	c.fetchedAt = now
	current, err := fetchNetworkWorkloads()
	if err != nil {
		slog.Warn("could not read pods for the network log", "error", err)
		return
	}
	if c.pods == nil || len(c.pods) > 10000 {
		c.pods = map[string]podOwner{}
	}
	c.hosts, c.owners, c.hostPorts = map[string]string{}, map[string]podOwner{}, map[uint16]podOwner{}
	for _, pod := range current.Pods {
		c.pods[pod.UID] = pod
		if pod.IP != "" {
			c.hosts[pod.IP] = pod.Name + "." + pod.Namespace
			c.owners[pod.IP] = pod
		}
	}
	for _, service := range current.Services {
		c.hosts[service.IP] = service.Name + "." + service.Namespace
		if service.Deployment != "" {
			owner := podOwner{Kind: kindDeployment, Namespace: service.Namespace, Name: service.Deployment}
			c.owners[service.IP] = owner
			for _, port := range service.HostPorts {
				c.hostPorts[port] = owner
			}
		}
	}
}

// networkEntry is a record as it goes in the database.
type networkEntry struct {
	server.NetworkRecord
	kind, namespace, name string
}

func (c *clusterNames) entry(machine string, r server.NetworkRecord) networkEntry {
	c.mu.Lock()
	defer c.mu.Unlock()
	if r.Tunnel {
		if e, ok := c.tunnelEntry(machine, r); ok {
			return e
		}
		r.Tunnel = false // e.g. cloudflared's connections to Cloudflare
	}
	e := networkEntry{NetworkRecord: r, kind: r.Workload.Kind, namespace: r.Workload.Namespace, name: r.Workload.Name}
	if owner, ok := c.pods[r.Workload.PodUID]; ok && r.Workload.PodUID != "" {
		e.kind, e.namespace, e.name = owner.Kind, owner.Namespace, owner.Name
	}
	if host, ok := c.hosts[r.RemoteIP]; ok {
		e.Local, e.RemoteHost = true, host
	} else if strings.HasSuffix(r.RemoteHost, ".cluster.local") {
		e.Local = true
	}
	return e
}

// key is the same for records that belong in the same row.
func (e networkEntry) key(machine string) [16]byte {
	data, _ := json.Marshal([]any{
		machine, e.Bucket, e.Ongoing, e.kind, e.namespace, e.name, e.Workload.Detail,
		e.Direction, e.Protocol, e.RemoteHost, e.RemoteIP, e.Port, e.Local, e.Tunnel, e.PublicHost,
	})
	return md5.Sum(data)
}

const insertNetworkEntry = `
INSERT INTO console_networklogentry AS e (
	key, machine, kind, namespace, name, detail, incoming, protocol, remote_host, remote_ip, port,
	local, ongoing, connections, bytes_sent, bytes_received, first_seen, last_seen, tunnel, public_host
) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, nullif($10::text, '')::inet, $11, $12, $13, $14, $15, $16, $17, $18, $19, $20)
ON CONFLICT (key) DO UPDATE SET
	connections = e.connections + excluded.connections,
	bytes_sent = e.bytes_sent + excluded.bytes_sent,
	bytes_received = e.bytes_received + excluded.bytes_received,
	first_seen = least(e.first_seen, excluded.first_seen),
	last_seen = greatest(e.last_seen, excluded.last_seen)`

const saveNetworkPosition = `
INSERT INTO console_networklogcollector AS c (machine, status, error, checked_at, boot, position, dropped, dropped_at)
VALUES ($1, 'recording', '', $2, $3, $4, $5::bigint, CASE WHEN $5::bigint > 0 THEN $2::timestamptz END)
ON CONFLICT (machine) DO UPDATE SET
	status = excluded.status, error = excluded.error, checked_at = excluded.checked_at,
	boot = excluded.boot, position = excluded.position, dropped = excluded.dropped,
	dropped_at = CASE WHEN excluded.dropped > (CASE WHEN c.boot = excluded.boot THEN c.dropped ELSE 0 END)
		THEN excluded.checked_at ELSE c.dropped_at END`

const saveNetworkProblem = `
INSERT INTO console_networklogcollector (machine, status, error, checked_at, boot, position, dropped)
VALUES ($1, $2, $3, $4, '', 0, 0)
ON CONFLICT (machine) DO UPDATE SET
	status = excluded.status, error = excluded.error, checked_at = excluded.checked_at`

// networkCollector copies the daemons' records to the database.
type networkCollector struct {
	names     clusterNames
	lastPrune time.Time
}

func (n *networkCollector) run(ctx context.Context) {
	loop(ctx, networkPollInterval, func() {
		machines, err := getMachines()
		if err != nil {
			slog.Warn("could not read machines for the network log", "error", err)
			return
		}
		var wg sync.WaitGroup
		for _, m := range machines {
			wg.Go(func() {
				if err := n.collect(ctx, m); err != nil {
					slog.Warn("could not save the network log, will try again", "machine", m.Name, "error", err)
				}
			})
		}
		wg.Wait()
		if now := time.Now(); now.Sub(n.lastPrune) > networkPruneEvery {
			if _, err := pool.Exec(ctx, "DELETE FROM console_networklogentry WHERE first_seen < $1", now.Add(-networkRetention)); err != nil {
				slog.Warn("could not delete old network log entries, will try again", "error", err)
				return
			}
			n.lastPrune = now
		}
	})
}

// collect saves what a machine recorded since the last time. The position is saved
// together with the entries, so none are lost or counted twice if something fails.
func (n *networkCollector) collect(ctx context.Context, m Machine) error {
	var req server.NetworkLogReq
	var position int64
	err := pool.QueryRow(ctx, "SELECT boot, position FROM console_networklogcollector WHERE machine = $1", m.Name).Scan(&req.Boot, &position)
	if err != nil && err != pgx.ErrNoRows {
		return err
	}
	req.After = uint64(position)

	for range maxNetworkRequests {
		log, err := callNetworkLog(m, req)
		now := time.Now()
		if err != nil {
			status := "offline"
			if strings.Contains(err.Error(), "status 404") {
				status = "outdated"
			}
			_, err = pool.Exec(ctx, saveNetworkProblem, m.Name, status, err.Error(), now)
			return err
		}
		if log.Problem != "" {
			_, err = pool.Exec(ctx, saveNetworkProblem, m.Name, "unsupported", log.Problem, now)
			return err
		}
		if len(log.Records) > 0 {
			n.names.refresh(now, log.Records)
			n.names.refreshRoutes(now, log.Records)
		}
		batch := &pgx.Batch{}
		for _, r := range log.Records {
			e := n.names.entry(m.Name, r)
			batch.Queue(insertNetworkEntry,
				e.key(m.Name), m.Name, e.kind, e.namespace, e.name, e.Workload.Detail, e.Direction == server.NetworkIn,
				e.Protocol, e.RemoteHost, e.RemoteIP, int32(e.Port), e.Local, e.Ongoing,
				int64(e.Connections), int64(e.Sent), int64(e.Received), time.UnixMilli(e.FirstSeen), time.UnixMilli(e.LastSeen),
				e.Tunnel, e.PublicHost)
		}
		batch.Queue(saveNetworkPosition, m.Name, now, log.Boot, int64(log.Next), int64(log.Dropped))
		if err := inUsageTx(ctx, func(ctx context.Context, tx pgx.Tx) error {
			return tx.SendBatch(ctx, batch).Close()
		}); err != nil {
			return err
		}
		if !log.More {
			return nil
		}
		req.Boot, req.After = log.Boot, log.Next
	}
	return nil
}
