package netlog

import (
	"crypto/tls"
	"encoding/binary"
	"io"
	"net"
	"net/netip"
	"os"
	"path/filepath"
	"testing"
	"time"

	"github.com/cilium/ebpf/asm"
	"github.com/tiredkangaroo/mechanicaldinosaurs/server"
	"golang.org/x/net/dns/dnsmessage"
)

func TestLayoutMatchesPrograms(t *testing.T) {
	if n := binary.Size(flowKey{}); n != flowKeySize {
		t.Errorf("flowKey has %d bytes, want %d", n, flowKeySize)
	}
	if n := binary.Size(flowValue{}); n != flowValueSize {
		t.Errorf("flowValue has %d bytes, want %d", n, flowValueSize)
	}
}

func TestProgramsHaveValidInstructions(t *testing.T) {
	for _, egress := range []bool{false, true} {
		for i, instruction := range watchProgram(egress, 1, 2, 3) {
			if instruction.OpCode == asm.InvalidOpCode { // the assembler doesn't say so by itself
				t.Errorf("egress %v: instruction %d does not exist", egress, i)
			}
		}
	}
}

func clientHello(t *testing.T, name string) []byte {
	t.Helper()
	client, other := net.Pipe()
	go tls.Client(client, &tls.Config{ServerName: name, InsecureSkipVerify: name == ""}).Handshake()
	defer client.Close()
	header := make([]byte, 5)
	if _, err := io.ReadFull(other, header); err != nil {
		t.Fatal(err)
	}
	body := make([]byte, binary.BigEndian.Uint16(header[3:]))
	if _, err := io.ReadFull(other, body); err != nil {
		t.Fatal(err)
	}
	return append(header, body...)
}

func TestServerName(t *testing.T) {
	hello := clientHello(t, "API.example.com")
	if got := parseServerName(hello); got != "api.example.com" {
		t.Errorf("got %q", got)
	}
	if got := parseServerName(clientHello(t, "")); got != "" {
		t.Errorf("without a name: got %q", got)
	}
	for n := range hello { // cut off anywhere, it must not crash or return part of the name
		if got := parseServerName(hello[:n]); got != "" && got != "api.example.com" {
			t.Fatalf("cut off after %d bytes: got %q", n, got)
		}
	}
}

func dnsReply(t *testing.T, name string, ips ...string) []byte {
	t.Helper()
	question := dnsmessage.MustNewName(name)
	target := dnsmessage.MustNewName("edge.cdn.example.")
	message := dnsmessage.Message{
		Header:    dnsmessage.Header{Response: true},
		Questions: []dnsmessage.Question{{Name: question, Type: dnsmessage.TypeA, Class: dnsmessage.ClassINET}},
		Answers: []dnsmessage.Resource{{
			Header: dnsmessage.ResourceHeader{Name: question, Class: dnsmessage.ClassINET},
			Body:   &dnsmessage.CNAMEResource{CNAME: target},
		}},
	}
	for _, ip := range ips {
		header := dnsmessage.ResourceHeader{Name: target, Class: dnsmessage.ClassINET}
		if ip := netip.MustParseAddr(ip); ip.Is4() {
			message.Answers = append(message.Answers, dnsmessage.Resource{Header: header, Body: &dnsmessage.AResource{A: ip.As4()}})
		} else {
			message.Answers = append(message.Answers, dnsmessage.Resource{Header: header, Body: &dnsmessage.AAAAResource{AAAA: ip.As16()}})
		}
	}
	data, err := message.Pack()
	if err != nil {
		t.Fatal(err)
	}
	return data
}

func TestDNSReply(t *testing.T) {
	reply := dnsReply(t, "Example.COM.", "192.0.2.1", "2001:db8::1")
	name, ips := parseDNSReply(reply)
	if name != "example.com" || len(ips) != 2 || ips[0].String() != "192.0.2.1" || ips[1].String() != "2001:db8::1" {
		t.Errorf("got %q %v, want the name that was asked for with both addresses", name, ips)
	}
	for n := range reply {
		parseDNSReply(reply[:n]) // must not crash
	}
	if name, _ := parseDNSReply(dnsReply(t, "<script>.example.", "192.0.2.1")); name != "" {
		t.Errorf("accepted %q", name)
	}
}

func TestTransportPayload(t *testing.T) {
	udp := append(make([]byte, 28), "data"...)
	udp[0], udp[9] = 0x45, protocolUDP
	tcp := append(make([]byte, 40+32), "data"...)
	tcp[0], tcp[6], tcp[40+12] = 0x60, protocolTCP, 8<<4
	for name, packet := range map[string][]byte{"ipv4 udp": udp, "ipv6 tcp with options": tcp} {
		if got := transportPayload(packet); string(got) != "data" {
			t.Errorf("%s: got %q", name, got)
		}
		for n := range packet {
			transportPayload(packet[:n]) // must not crash
		}
	}
}

func TestDescribeCgroup(t *testing.T) {
	const uid = "531e30db-0fe6-4265-a57a-e389856a82a2"
	pod := server.NetworkWorkload{Kind: "pod", Namespace: "default", Name: "web-1", PodUID: uid}
	pods := map[string]server.NetworkWorkload{uid: pod}
	for path, want := range map[string]server.NetworkWorkload{
		"kubepods.slice/kubepods-burstable.slice/kubepods-burstable-pod531e30db_0fe6_4265_a57a_e389856a82a2.slice/cri-containerd-71.scope": pod,
		"kubepods/besteffort/pod" + uid + "/71":                                 pod,
		"kubepods.slice/kubepods-pod00000000_0fe6_4265_a57a_e389856a82a2.slice": {Kind: "pod", PodUID: "00000000-0fe6-4265-a57a-e389856a82a2"},
		"system.slice/cloudflared.service":                                      {Kind: "service", Name: "cloudflared.service"},
		"system.slice/docker.service/init":                                      {Kind: "service", Name: "docker.service"},
		"user.slice/user-1000.slice/user@1000.service/app.slice/sync.service":   {Kind: "service", Name: "sync.service"},
		"user.slice/user-1000.slice/session-5.scope":                            {Detail: "session-5.scope"},
		".": {Detail: "kernel"},
	} {
		if got := describeCgroup(path, pods); got != want {
			t.Errorf("%s: got %+v, want %+v", path, got, want)
		}
	}
}

func TestPodsFromLogFolders(t *testing.T) {
	root := t.TempDir()
	os.Mkdir(filepath.Join(root, "kube-system_coredns-7f-x2_abc"), 0o755)
	os.Mkdir(filepath.Join(root, "something-else"), 0o755)
	pods := newWorkloads("", root).pods()
	if len(pods) != 1 || pods["abc"].Namespace != "kube-system" || pods["abc"].Name != "coredns-7f-x2" {
		t.Errorf("got %+v", pods)
	}
}

// fakeCapture is a kernel whose table the test fills in.
type fakeCapture struct {
	table  map[flowKey]flowValue
	opened time.Time
}

func (f *fakeCapture) flows(yield func(flowKey, flowValue)) error {
	for k, v := range f.table {
		yield(k, v)
	}
	return nil
}
func (f *fakeCapture) forget(k flowKey) { delete(f.table, k) }
func (f *fakeCapture) readPacket() (packetEvent, []byte, error) {
	return packetEvent{}, nil, os.ErrClosed
}
func (f *fakeCapture) watchTunnels(map[uint64]bool) error { return nil }
func (f *fakeCapture) startedAt(flowValue) time.Time      { return f.opened }
func (f *fakeCapture) Close() error                       { return nil }

func key(protocol uint8, localPort, remotePort uint16, remote string) flowKey {
	k := flowKey{Cgroup: 7, Protocol: protocol, Local: netip.MustParseAddr("192.0.2.10").As16(), Remote: netip.MustParseAddr(remote).As16()}
	binary.BigEndian.PutUint16(k.LocalPort[:], localPort)
	binary.BigEndian.PutUint16(k.RemotePort[:], remotePort)
	return k
}

func testRecorder(now time.Time) (*Recorder, *fakeCapture) {
	c := &fakeCapture{table: map[flowKey]flowValue{}, opened: now}
	w := newWorkloads("/nonexistent", "/nonexistent")
	w.known[7] = server.NetworkWorkload{Kind: "service", Name: "app.service"}
	r := newRecorder(c, w, now)
	r.ownIPs = func() map[netip.Addr]bool { return map[netip.Addr]bool{netip.MustParseAddr("192.0.2.10"): true} }
	return r, c
}

func drain(t *testing.T, r *Recorder, now time.Time) []server.NetworkRecord {
	t.Helper()
	if err := r.drain(now); err != nil {
		t.Fatal(err)
	}
	log := r.Read(server.NetworkLogReq{Boot: r.boot, After: r.seq - uint64(min(len(r.batches), 1))})
	r.Read(server.NetworkLogReq{Boot: r.boot, After: log.Next})
	return log.Records
}

func TestConnectionsAreAddedUp(t *testing.T) {
	start := time.Date(2026, 12, 27, 14, 5, 2, 0, time.UTC)
	r, c := testRecorder(start)
	r.names.add(7, "example.com", []netip.Addr{netip.MustParseAddr("198.51.100.1")}, start)
	a, b := key(protocolTCP, 40000, 443, "198.51.100.1"), key(protocolTCP, 40001, 443, "198.51.100.1")
	c.table[a] = flowValue{Sent: 100, Received: 1000, Flags: flagOpenedHere}
	c.table[b] = flowValue{Sent: 10, Received: 0, Flags: flagOpenedHere}

	if got := drain(t, r, start.Add(5*time.Second)); len(got) != 0 {
		t.Fatalf("recorded %+v before the server name could have come in", got)
	}
	got := drain(t, r, start.Add(10*time.Second))
	want := server.NetworkRecord{
		Bucket: start.Truncate(time.Minute).Unix(), Workload: server.NetworkWorkload{Kind: "service", Name: "app.service"},
		Direction: "out", Protocol: "tcp", RemoteHost: "example.com", RemoteIP: "198.51.100.1", Port: 443,
		Connections: 2, Sent: 110, Received: 1000, FirstSeen: start.UnixMilli(), LastSeen: start.Add(10 * time.Second).UnixMilli(),
	}
	if len(got) != 1 || got[0] != want {
		t.Fatalf("got  %+v\nwant %+v", got, want)
	}

	// minutes later, only what's new, in the minute the connection was opened in
	c.table[a] = flowValue{Sent: 150, Received: 1500, Flags: flagOpenedHere | flagClosed}
	got = drain(t, r, start.Add(4*time.Minute))
	if len(got) != 1 || got[0].Bucket != want.Bucket || got[0].Connections != 0 || got[0].Sent != 50 || got[0].Received != 500 {
		t.Fatalf("got %+v", got)
	}

	// closed connections are forgotten, and their last packets are not a new connection
	drain(t, r, start.Add(5*time.Minute))
	if _, ok := c.table[a]; ok {
		t.Fatal("a closed connection is still kept track of")
	}
	c.table[a] = flowValue{Sent: 40, Flags: flagClosed}
	for i := range 3 {
		if got := drain(t, r, start.Add(time.Duration(6+i)*time.Minute)); len(got) != 0 {
			t.Fatalf("recorded the last packets: %+v", got)
		}
	}

	// after an hour it's ongoing
	c.table[b] = flowValue{Sent: 30, Received: 5, Flags: flagOpenedHere}
	got = drain(t, r, start.Add(2*time.Hour))
	if len(got) != 1 || !got[0].Ongoing || got[0].Connections != 0 || got[0].Sent != 20 ||
		got[0].Bucket != start.Add(2*time.Hour).Truncate(time.Hour).Unix() || got[0].FirstSeen != start.Add(2*time.Hour).UnixMilli() {
		t.Fatalf("got %+v", got)
	}
}

func TestConnectionsFromBeforeTheDaemonAreOngoing(t *testing.T) {
	now := time.Date(2026, 12, 27, 14, 5, 2, 0, time.UTC)
	r, c := testRecorder(now)
	c.table[key(protocolUDP, 50000, 7844, "198.51.100.7")] = flowValue{Sent: 5, Received: 5, Flags: flagReceivedFirst}
	drain(t, r, now)
	got := drain(t, r, now.Add(5*time.Second))
	if len(got) != 1 || !got[0].Ongoing || got[0].Connections != 0 || got[0].Direction != "out" {
		t.Fatalf("got %+v", got)
	}
}

func TestServerNameComesFirst(t *testing.T) {
	now := time.Now()
	r, c := testRecorder(now)
	ip := netip.MustParseAddr("198.51.100.1")
	r.names.add(7, "other.example.com", []netip.Addr{ip}, now)
	k := key(protocolTCP, 40000, 443, ip.String())
	hello := clientHello(t, "api.example.com")
	packet := make([]byte, 40)
	packet[0], packet[9], packet[32] = 0x45, protocolTCP, 5<<4
	r.addPacket(packetEvent{Key: k}, append(packet, hello...), now)
	c.table[k] = flowValue{Sent: 1, Flags: flagOpenedHere}
	drain(t, r, now)
	if got := drain(t, r, now); len(got) != 1 || got[0].RemoteHost != "api.example.com" {
		t.Fatalf("got %+v", got)
	}
}

func TestDirectionPortAndLocal(t *testing.T) {
	r, _ := testRecorder(time.Now())
	for name, test := range map[string]struct {
		key       flowKey
		flags     uint32
		direction string
		port      uint16
		local     bool
	}{
		"opened here":           {key(protocolTCP, 40000, 443, "198.51.100.1"), flagOpenedHere, "out", 443, false},
		"opened there":          {key(protocolTCP, 22, 51000, "198.51.100.1"), flagOpenedThere, "in", 22, false},
		"odd ports":             {key(protocolTCP, 50000, 50001, "198.51.100.1"), flagOpenedThere, "in", 50000, false},
		"older, to a server":    {key(protocolTCP, 40000, 443, "198.51.100.1"), 0, "out", 443, false},
		"older, to a node port": {key(protocolTCP, 30080, 40000, "198.51.100.1"), 0, "in", 30080, false},
		"dns":                   {key(protocolUDP, 40000, 53, "198.51.100.1"), 0, "out", 53, false},
		"wireguard":             {key(protocolUDP, 51820, 51820, "198.51.100.1"), flagReceivedFirst, "in", 51820, false},
		"loopback":              {key(protocolTCP, 40000, 5432, "127.0.0.1"), flagOpenedHere, "out", 5432, true},
		"own address":           {key(protocolTCP, 40000, 80, "192.0.2.10"), flagOpenedHere, "out", 80, true},
		"mdns":                  {key(protocolUDP, 5353, 5353, "224.0.0.251"), 0, "out", 5353, true},
	} {
		got := r.describe(test.key, flowValue{Flags: test.flags}, r.ownIPs())
		if got.Direction != test.direction || got.Port != test.port || got.Local != test.local {
			t.Errorf("%s: got %s port %d local %v", name, got.Direction, got.Port, got.Local)
		}
	}
}

func TestReadKeepsUntilCollected(t *testing.T) {
	r, _ := testRecorder(time.Now())
	many := func(n int) []server.NetworkRecord { return make([]server.NetworkRecord, n) }
	r.keep(many(maxPerRequest + 10))
	first := r.Read(server.NetworkLogReq{})
	if len(first.Records) != maxPerRequest || !first.More {
		t.Fatalf("got %d records, more = %v", len(first.Records), first.More)
	}
	if again := r.Read(server.NetworkLogReq{}); len(again.Records) != len(first.Records) || again.Next != first.Next {
		t.Fatal("asking again gave something else")
	}
	second := r.Read(server.NetworkLogReq{Boot: first.Boot, After: first.Next})
	if len(second.Records) != 10 || second.More || r.size != 10 {
		t.Fatalf("got %d records, more = %v, %d kept", len(second.Records), second.More, r.size)
	}
	// a position from before a restart means nothing
	if other := r.Read(server.NetworkLogReq{Boot: "another", After: 99}); len(other.Records) != 10 {
		t.Fatalf("got %d records", len(other.Records))
	}
	r.keep(many(maxBuffered))
	if got := r.Read(server.NetworkLogReq{}); got.Dropped != 10 || r.size != maxBuffered {
		t.Fatalf("dropped %d, kept %d", got.Dropped, r.size)
	}
}
