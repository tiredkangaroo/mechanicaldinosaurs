// Package netlog records which hosts this machine's services, containers and other
// processes exchange traffic with. The kernel counts it (program.go); this package finds out
// who and what the addresses are, and keeps the result until the automation engine has
// collected it. It only watches: traffic doesn't pass through the daemon.
package netlog

import (
	"errors"
	"log/slog"
	"maps"
	"net"
	"net/netip"
	"os"
	"slices"
	"sync"
	"time"

	"github.com/tiredkangaroo/mechanicaldinosaurs/server"
)

const (
	cgroupRoot     = "/sys/fs/cgroup"
	kubeletPodLogs = "/var/log/pods"

	drainEvery       = 5 * time.Second
	findTunnelsEvery = 30 * time.Second

	// connections that did nothing for this long are no longer kept track of. TCP ones
	// can be idle for long before they are closed; the others are never closed.
	idleAfter    = 3 * time.Minute
	idleAfterTCP = 6 * time.Hour

	// a connection's traffic counts towards the minute it was opened in for this long.
	// After that it is recorded as ongoing, once an hour.
	openFor = time.Hour

	refusalSize = 80 // bytes, at most, of the one packet that answers a refused connection

	maxBuffered   = 50000 // records kept for the engine; the oldest go first
	maxPerRequest = 5000
	maxRequests   = 50000 // HTTP requests waiting for the next drain
)

// capture is where the traffic comes from.
type capture interface {
	flows(yield func(flowKey, flowValue)) error
	forget(flowKey)
	// readPacket waits for the next DNS reply, TLS ClientHello or HTTP request from a tunnel
	readPacket() (packetEvent, []byte, error)
	// watchTunnels says which control groups' HTTP requests are wanted
	watchTunnels(cgroups map[uint64]bool) error
	startedAt(flowValue) time.Time
	Close() error
}

// flow is what is known about a connection that is being kept track of.
type flow struct {
	last      flowValue // what was already recorded
	changedAt time.Time
	seenAgain bool
	recorded  bool
	opened    time.Time            // zero if it was already open when the daemon started
	record    server.NetworkRecord // without times and counts
}

type batch struct {
	seq     uint64
	records []server.NetworkRecord
}

// Recorder turns the traffic into records for the network log.
type Recorder struct {
	boot string // changes when the daemon restarts, as numbering starts over

	mu      sync.Mutex
	problem string
	batches []batch
	seq     uint64
	size    int // records in batches
	dropped uint64

	capture     capture
	workloads   *workloads
	ownIPs      func() map[netip.Addr]bool
	namesMu     sync.Mutex // also for workloads
	names       nameCache
	serverNames map[flowKey]knownName
	requests    map[flowKey][]request // that the next drain has to record, oldest first
	requestsLen int
	tunnels     map[uint64]bool // control groups with a cloudflared
	tracked     map[flowKey]*flow
	drained     bool // whether there was a first drain
}

func newRecorder(c capture, w *workloads, now time.Time) *Recorder {
	return &Recorder{
		boot: now.UTC().Format(time.RFC3339Nano), capture: c, workloads: w, ownIPs: interfaceIPs,
		names: nameCache{}, serverNames: map[flowKey]knownName{}, requests: map[flowKey][]request{}, tracked: map[flowKey]*flow{},
	}
}

// Start begins recording in the background. If this machine can't, the recorder says why
// and the rest of the daemon works as usual.
func Start() *Recorder {
	c, err := openCapture()
	r := newRecorder(c, newWorkloads(cgroupRoot, kubeletPodLogs), time.Now())
	if err != nil {
		slog.Warn("the network log is not available", "error", err)
		r.problem = err.Error()
		return r
	}
	go r.readNames()
	r.findTunnels()
	go func() {
		for range time.Tick(findTunnelsEvery) {
			r.findTunnels()
		}
	}()
	go func() {
		for now := range time.Tick(drainEvery) {
			if err := r.drain(now); err != nil {
				slog.Warn("could not read network traffic, will try again", "error", err)
			}
		}
	}()
	return r
}

func (r *Recorder) readNames() {
	for {
		event, packet, err := r.capture.readPacket()
		if errors.Is(err, os.ErrClosed) {
			return
		}
		if err != nil {
			slog.Warn("could not read a packet for the network log", "error", err)
			time.Sleep(time.Second)
			continue
		}
		r.addPacket(event, packet, time.Now())
	}
}

func (r *Recorder) addPacket(event packetEvent, packet []byte, now time.Time) {
	key := event.Key
	payload := transportPayload(packet)
	r.namesMu.Lock()
	defer r.namesMu.Unlock()
	r.workloads.refresh(key.Cgroup) // before the process that connects is gone
	if key.Protocol == protocolUDP {
		if name, ips := parseDNSReply(payload); name != "" {
			r.names.add(key.Cgroup, name, ips, now)
		}
	} else if name := parseServerName(payload); name != "" {
		r.serverNames[key] = knownName{name, now}
	} else if req, ok := parseRequest(payload); ok && r.requestsLen < maxRequests {
		req.at, req.before = now, event.Value
		r.requests[key] = append(r.requests[key], req)
		r.requestsLen++
	}
}

// drain records what happened since the last time.
func (r *Recorder) drain(now time.Time) error {
	counted := map[flowKey]flowValue{}
	if err := r.capture.flows(func(k flowKey, v flowValue) { counted[k] = v }); err != nil {
		return err
	}
	cgroups := map[uint64]bool{}
	for key := range counted {
		cgroups[key.Cgroup] = true
	}
	own := r.ownIPs()

	r.namesMu.Lock()
	defer r.namesMu.Unlock()
	r.workloads.refresh(slices.Collect(maps.Keys(cgroups))...)
	owners := connectionOwners(counted, len(r.tunnels) > 0 || len(r.requests) > 0)
	totals := map[server.NetworkRecord]*server.NetworkRecord{}
	for key, value := range counted {
		f := r.tracked[key]
		if f == nil {
			f = &flow{changedAt: now}
			if value.Flags&(flagOpenedHere|flagOpenedThere) != 0 || (r.drained && key.Protocol != protocolTCP) {
				f.opened = r.capture.startedAt(value)
			}
			r.tracked[key] = f
		} else {
			f.seenAgain = true
		}
		if value.Sent < f.last.Sent || value.Received < f.last.Received {
			f.last = flowValue{} // the kernel made room for others, then started counting it again
		}
		closed := value.Flags&flagClosed != 0
		requests := r.requests[key]
		if len(requests) == 0 && value.Sent == f.last.Sent && value.Received == f.last.Received {
			idle := idleAfter
			if key.Protocol == protocolTCP {
				idle = idleAfterTCP
			}
			if closed || now.Sub(f.changedAt) > idle {
				r.capture.forget(key)
				delete(r.tracked, key)
			}
			continue
		}
		// give a new connection a moment to say which server it wants
		if !f.seenAgain {
			continue
		}
		// the last packets of a connection that was already recorded and forgotten
		if closed && !f.recorded && len(requests) == 0 && key.Protocol == protocolTCP && f.opened.IsZero() {
			f.last = value
			continue
		}
		if !f.recorded {
			f.record = r.describe(key, value, own)
			if f.record.Tunnel {
				f.record.Listener = r.listener(key, owners)
			}
		}
		f.changedAt = now
		// cloudflared uses a connection for one visitor after the other, so what was
		// transferred is divided up where requests start
		for i, req := range requests {
			before := value
			before.Sent = min(max(req.before.Sent, f.last.Sent), value.Sent)
			before.Received = min(max(req.before.Received, f.last.Received), value.Received)
			if i > 0 || (f.recorded && before != f.last) {
				addTo(totals, f, before, now)
				f.last = before
			}
			f.record, f.opened, f.recorded = r.describeRequest(key, req, owners), req.at, false
		}
		r.dropRequests(key)
		addTo(totals, f, value, now)
		f.recorded, f.last = true, value
	}
	for key := range r.tracked { // the kernel made room for others
		if _, ok := counted[key]; !ok {
			delete(r.tracked, key)
		}
	}
	for key, known := range r.serverNames {
		// one that just came in can be for a connection that is too new to be in counted
		if _, ok := counted[key]; !ok && now.Sub(known.seen) > time.Minute {
			delete(r.serverNames, key)
		}
	}
	for key, requests := range r.requests {
		if _, ok := counted[key]; !ok && now.Sub(requests[len(requests)-1].at) > time.Minute {
			r.dropRequests(key)
		}
	}
	r.names.expire(now)
	r.drained = true

	records := make([]server.NetworkRecord, 0, len(totals))
	for _, record := range totals {
		records = append(records, *record)
	}
	r.keep(records)
	return nil
}

// addTo adds what's new about a flow to the record it belongs in: the one for the minute
// it was opened in, or for a connection that has been open for long, the one for this hour.
func addTo(totals map[server.NetworkRecord]*server.NetworkRecord, f *flow, value flowValue, now time.Time) {
	record := f.record
	record.Ongoing = f.opened.IsZero() || now.Sub(f.opened) > openFor
	from := f.opened
	if record.Ongoing {
		from = now
		record.Bucket = now.Truncate(time.Hour).Unix()
	} else {
		record.Bucket = f.opened.Truncate(time.Minute).Unix()
	}
	total := totals[record]
	if total == nil {
		started := record
		started.FirstSeen, started.LastSeen = from.UnixMilli(), now.UnixMilli()
		total = &started
		totals[record] = total
	}
	total.FirstSeen = min(total.FirstSeen, from.UnixMilli())
	if !f.recorded && !record.Ongoing {
		total.Connections++
	}
	sent, received := value.Sent-f.last.Sent, value.Received-f.last.Received
	if record.Tunnel && record.Direction == server.NetworkIn {
		sent, received = received, sent // seen from cloudflared, but recorded for what it connects to
	}
	total.Sent += sent
	total.Received += received
}

var protocolNames = map[uint8]string{
	protocolTCP: "tcp", protocolUDP: "udp", protocolICMP: "icmp", protocolICMPv6: "icmp",
	2: "igmp", 47: "gre", 50: "esp", 132: "sctp",
}

func (r *Recorder) describe(key flowKey, value flowValue, own map[netip.Addr]bool) server.NetworkRecord {
	remote := netip.AddrFrom16(key.Remote).Unmap()
	local := netip.AddrFrom16(key.Local).Unmap()
	record := server.NetworkRecord{
		Workload:  r.workloads.lookup(key.Cgroup),
		Direction: server.NetworkOut,
		Protocol:  protocolNames[key.Protocol],
		RemoteIP:  remote.String(),
		Port:      key.remotePort(),
		Local: remote.IsLoopback() || remote == local || own[remote] ||
			remote.IsMulticast() || remote.IsUnspecified() || remote == netip.AddrFrom4([4]byte{255, 255, 255, 255}),
	}
	if record.Protocol == "" {
		record.Protocol = "other"
	}
	if incoming(key, value) {
		record.Direction = server.NetworkIn
		record.Port = key.localPort() // the other side's port is random
	} else if record.RemoteHost = r.serverNames[key].name; record.RemoteHost == "" {
		record.RemoteHost = r.names.lookup(key.Cgroup, remote)
	}
	// a route to localhost is often tried over IPv6 first, and refused: nobody was served by that
	record.Tunnel = r.tunnels[key.Cgroup] && record.Direction == server.NetworkOut &&
		key.Protocol == protocolTCP && value.Received > refusalSize
	return record
}

// incoming tells whether the other side opened the connection. If its start wasn't seen,
// the side with a port from the range that clients get theirs from is the client.
func incoming(key flowKey, value flowValue) bool {
	switch {
	case value.Flags&flagOpenedHere != 0:
		return false
	case value.Flags&flagOpenedThere != 0:
		return true
	}
	const firstClientPort = 32768
	localClient, remoteClient := key.localPort() >= firstClientPort, key.remotePort() >= firstClientPort
	if localClient != remoteClient {
		return remoteClient
	}
	if key.Protocol == protocolTCP {
		return key.localPort() < key.remotePort()
	}
	return value.Flags&flagReceivedFirst != 0
}

func interfaceIPs() map[netip.Addr]bool {
	ips := map[netip.Addr]bool{}
	addresses, err := net.InterfaceAddrs()
	if err != nil {
		slog.Warn("could not read this machine's addresses", "error", err)
	}
	for _, address := range addresses {
		if prefix, err := netip.ParsePrefix(address.String()); err == nil {
			ips[prefix.Addr().Unmap()] = true
		}
	}
	return ips
}

// keep holds on to records until the engine has them.
func (r *Recorder) keep(records []server.NetworkRecord) {
	r.mu.Lock()
	defer r.mu.Unlock()
	for len(records) > 0 {
		n := min(len(records), maxPerRequest)
		r.seq++
		r.batches = append(r.batches, batch{r.seq, records[:n]})
		r.size += n
		records = records[n:]
	}
	for r.size > maxBuffered {
		n := len(r.batches[0].records)
		r.dropped += uint64(n)
		r.size -= n
		r.batches = r.batches[1:]
	}
}

// Read returns the records after the ones that the engine already has, and forgets those.
// Asking again with the same position returns the same records.
func (r *Recorder) Read(req server.NetworkLogReq) *server.NetworkLog {
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.problem != "" {
		return &server.NetworkLog{Problem: r.problem, Records: []server.NetworkRecord{}}
	}
	after := req.After
	if req.Boot != r.boot {
		after = 0
	}
	for len(r.batches) > 0 && r.batches[0].seq <= after {
		r.size -= len(r.batches[0].records)
		r.batches = r.batches[1:]
	}
	log := &server.NetworkLog{Boot: r.boot, Next: after, Dropped: r.dropped, Records: []server.NetworkRecord{}}
	for _, b := range r.batches {
		if len(log.Records) > 0 && len(log.Records)+len(b.records) > maxPerRequest {
			log.More = true
			break
		}
		log.Records = append(log.Records, b.records...)
		log.Next = b.seq
	}
	return log
}
