package main

import (
	"context"
	"crypto/md5"
	"encoding/json"
	"log/slog"
	"maps"
	"net/http"
	"net/netip"
	"slices"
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
	// The daemons keep their records until the engine has them, so asking rarely loses
	// nothing and spares the disk that the database is on.
	networkPollInterval = time.Minute
	networkRetention    = 7 * 24 * time.Hour
	networkPruneEvery   = 10 * time.Minute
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
	current   map[string]bool     // UIDs of the pods there are now
	hosts     map[string]string   // names of the pods and services there are now, by address
	owners    map[string]podOwner // what those belong to, by address
	hostPorts map[uint16]podOwner

	routesFetchedAt time.Time
	routes          []tunnelRoute
}

// refresh asks the console again, once in a poll of all machines.
func (c *clusterNames) refresh(now time.Time) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if now.Sub(c.fetchedAt) < networkPollInterval/2 {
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
	c.current = map[string]bool{}
	c.hosts, c.owners, c.hostPorts = map[string]string{}, map[string]podOwner{}, map[uint16]podOwner{}
	for _, pod := range current.Pods {
		c.pods[pod.UID], c.current[pod.UID] = pod, true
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

// running returns what a pod belongs to, and whether it is still there.
func (c *clusterNames) running(uid string) (podOwner, bool) {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.pods[uid], c.current[uid]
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

// mergeEntries adds up the entries that belong in the same row, so that each row is written
// once. The daemon makes new records for a connection every few seconds.
func mergeEntries(machine string, entries []networkEntry) map[[16]byte]networkEntry {
	rows := make(map[[16]byte]networkEntry, len(entries))
	for _, e := range entries {
		key := e.key(machine)
		if row, ok := rows[key]; ok {
			e.Connections += row.Connections
			e.Sent += row.Sent
			e.Received += row.Received
			e.FirstSeen = min(e.FirstSeen, row.FirstSeen)
			e.LastSeen = max(e.LastSeen, row.LastSeen)
		}
		rows[key] = e
	}
	return rows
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

// A minute row is the traffic of all machines the deployment has pods on.
const addDeploymentNetwork = `
INSERT INTO console_deploymentnetworkusage AS u (
	namespace, deployment, resolution, sampled_at, samples,
	bytes_received, bytes_received_max, bytes_sent, bytes_sent_max
) VALUES ($1, $2, $3, $4, 1, $5::bigint, $5::bigint, $6::bigint, $6::bigint)
ON CONFLICT (namespace, deployment, resolution, sampled_at) DO UPDATE SET
	bytes_received = u.bytes_received + excluded.bytes_received,
	bytes_received_max = u.bytes_received + excluded.bytes_received,
	bytes_sent = u.bytes_sent + excluded.bytes_sent,
	bytes_sent_max = u.bytes_sent + excluded.bytes_sent`

type traffic struct{ received, sent int64 }

// trafficMinutes adds up the traffic of deployments per minute.
type trafficMinutes map[deploymentMinute]traffic

// add counts a record. A visitor's requests through a tunnel are left out: the same bytes
// are also in cloudflared's connections to the pod. So is what a pod says to itself.
func (t trafficMinutes) add(e networkEntry, now time.Time) {
	if e.kind != kindDeployment || e.Workload.PodUID == "" || e.Tunnel && e.Direction == server.NetworkIn {
		return
	}
	if ip, err := netip.ParseAddr(e.RemoteIP); err == nil && ip.Unmap().IsLoopback() {
		return
	}
	// the counts are of the seconds before LastSeen, whenever the connection was opened
	at := time.UnixMilli(e.LastSeen)
	if at.After(now) {
		at = now // the machine's clock is ahead
	}
	key := deploymentMinute{e.namespace, e.name, at.UTC().Truncate(time.Minute)}
	sum := t[key]
	t[key] = traffic{sum.received + int64(e.Received), sum.sent + int64(e.Sent)}
}

// networkCollector copies the daemons' records to the database.
type networkCollector struct {
	names     clusterNames
	lastPrune time.Time

	mu   sync.Mutex
	seen map[string]*machinePods // by machine
}

// machinePods are the pods a machine had traffic of. While they are there but silent, their
// deployments' traffic is recorded as 0, so that it isn't taken for missing.
type machinePods struct {
	uids   map[string]bool
	idleAt time.Time // the last minute that was recorded for all of them
}

// addIdle adds nothing to the current minute of every deployment with a pod on the machine,
// which makes a row for it. Minutes that fell between two polls get one too, unless the last
// poll was long ago. It reports the current minute, or zero if that was already done.
func (n *networkCollector) addIdle(machine string, minutes trafficMinutes, now time.Time) time.Time {
	minute := now.UTC().Truncate(time.Minute)
	n.mu.Lock()
	defer n.mu.Unlock()
	pods := n.seen[machine]
	if pods == nil || !pods.idleAt.Before(minute) {
		return time.Time{}
	}
	from := minute
	if minute.Sub(pods.idleAt) <= 3*networkPollInterval {
		from = pods.idleAt.Add(time.Minute)
	}
	for uid := range pods.uids {
		owner, running := n.names.running(uid)
		if !running {
			delete(pods.uids, uid)
			continue
		}
		if owner.Kind == kindDeployment {
			for at := from; !at.After(minute); at = at.Add(time.Minute) {
				key := deploymentMinute{owner.Namespace, owner.Name, at}
				minutes[key] = minutes[key]
			}
		}
	}
	return minute
}

func (n *networkCollector) sawPods(machine string, records []server.NetworkRecord) {
	n.mu.Lock()
	defer n.mu.Unlock()
	if n.seen == nil {
		n.seen = map[string]*machinePods{}
	}
	if n.seen[machine] == nil {
		n.seen[machine] = &machinePods{uids: map[string]bool{}}
	}
	for _, r := range records {
		if r.Workload.PodUID != "" {
			n.seen[machine].uids[r.Workload.PodUID] = true
		}
	}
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
		n.names.refresh(now)
		if len(log.Records) > 0 {
			n.names.refreshRoutes(now, log.Records)
		}
		n.sawPods(m.Name, log.Records)
		minutes := trafficMinutes{}
		entries := make([]networkEntry, len(log.Records))
		for i, r := range log.Records {
			entries[i] = n.names.entry(m.Name, r)
			minutes.add(entries[i], now)
		}
		batch := &pgx.Batch{}
		for key, e := range mergeEntries(m.Name, entries) {
			batch.Queue(insertNetworkEntry,
				key, m.Name, e.kind, e.namespace, e.name, e.Workload.Detail, e.Direction == server.NetworkIn,
				e.Protocol, e.RemoteHost, e.RemoteIP, int32(e.Port), e.Local, e.Ongoing,
				int64(e.Connections), int64(e.Sent), int64(e.Received), time.UnixMilli(e.FirstSeen), time.UnixMilli(e.LastSeen),
				e.Tunnel, e.PublicHost)
		}
		var idleAt time.Time
		if !log.More {
			idleAt = n.addIdle(m.Name, minutes, now)
		}
		// in the same order everywhere, so that two machines' transactions can't deadlock
		for _, key := range slices.SortedFunc(maps.Keys(minutes), deploymentMinute.compare) {
			sum := minutes[key]
			batch.Queue(addDeploymentNetwork, key.namespace, key.deployment, minuteResolution, key.at, sum.received, sum.sent)
		}
		batch.Queue(saveNetworkPosition, m.Name, now, log.Boot, int64(log.Next), int64(log.Dropped))
		if err := inUsageTx(ctx, func(ctx context.Context, tx pgx.Tx) error {
			return tx.SendBatch(ctx, batch).Close()
		}); err != nil {
			return err
		}
		if !idleAt.IsZero() {
			n.mu.Lock()
			n.seen[m.Name].idleAt = idleAt
			n.mu.Unlock()
		}
		if !log.More {
			return nil
		}
		req.Boot, req.After = log.Boot, log.Next
	}
	return nil
}
